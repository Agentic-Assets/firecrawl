"""Render one cloud result. Only exact, settled readback may contribute counts."""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

COLLECTOR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(COLLECTOR))

import cre_notification_summary as proof
import cre_stop_guarded_tier as safe
from reporting.fleet_watch import FEED_KEY, Feed

AUDIT_NAME = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]{32}\.json")
LOOKBACK = 128
REFUSALS = {
    "env_file_refused_no_dispatch": "Check the database credential file and its permissions.",
    "local_api_not_ready_no_dispatch": "Firecrawl did not become ready. Check the local API.",
    "startup_admission_deadline_no_dispatch": "Startup checks timed out. Check server load.",
    "admission_refused": "Available memory was low. Check memory pressure.",
    "telemetry_invalid_no_dispatch": "The server health check failed. Check host telemetry.",
    "overlap_refused_no_dispatch": "Another launcher was active. Check the existing run.",
    "interrupted_no_dispatch": "Startup was interrupted. Check the service journal.",
}
EXITS = {
    73: "The collector was busy.",
    75: "The resource guard stopped the run.",
    124: "The work deadline expired.",
    130: "Collection was interrupted.",
}


def _read(directory, name, limit):
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        safe._safe_stat(fd, directory=True)
        return json.loads(safe._read_at(fd, name, limit)[0])
    finally:
        os.close(fd)


def _candidates(directory, pattern):
    return sorted(
        (p for p in directory.iterdir() if pattern.fullmatch(p.name)), reverse=True
    )[:LOOKBACK]


def find_audit(unit, filename):
    directory = COLLECTOR / "out/linux-launcher"
    if filename:
        proof.require(AUDIT_NAME.fullmatch(filename))
        audit = _read(directory, filename, 65536)
    else:
        key = os.environ.get("MONITOR_INVOCATION_ID", "")
        proof.require(
            re.fullmatch("[0-9a-f]{32}", key) and os.environ.get("MONITOR_UNIT") == unit
        )
        matches = []
        for path in _candidates(directory, AUDIT_NAME):
            try:
                item = _read(directory, path.name, 65536)
            except (OSError, ValueError, safe.StopRefused):
                continue
            if isinstance(item, dict) and item.get("systemdInvocationId") == key:
                matches.append(item)
        (audit,) = matches
    proof.require(
        audit["schemaVersion"] == 1 and audit["launcher"] == "linux_checkpoint_series"
    )
    return audit


def verify(audit):
    """Locate by process birth identity. The shared verifier re-reads the chain."""
    owner = audit["runnerOwner"]
    start = audit["dispatchUnixMs"]
    sources = audit["sources"]
    proof.require(
        type(start) is int and start > 0 and isinstance(owner, dict) and owner
    )
    proof.require(
        isinstance(sources, list)
        and sources
        and all(FEED_KEY.fullmatch(k) for k in sources)
    )
    matches = []
    for path in _candidates(COLLECTOR / "out/checkpoint-series", proof.SERIES_ID):
        try:
            manifest = _read(path, "manifest.json", 1048576)
            invocation = manifest["latest_invocation_control"]["invocation_id"]
            proof.require(proof.HEX_ID.fullmatch(invocation))
            receipt = _read(path / ".series-control", invocation + ".json", 16384)
            if all(receipt["stop_owner"][key] == value for key, value in owner.items()):
                matches.append(path)
        except (OSError, KeyError, TypeError, ValueError, safe.StopRefused):
            continue
    (path,) = matches
    binding = {"linux_owner": owner, "linux_dispatch_ms": start}
    if audit["pipeline"] is True:
        return proof.verified_pipeline_summary(
            path, sources, audit["expectedSha"], None, **binding
        )
    (source,) = sources
    row = proof.verified_summary(path, source, audit["expectedSha"], None, **binding)
    return {
        "per_source_summaries": [dict(row, source_key=source)],
        "complete": not row.get("partial"),
        "pending_source_keys": [],
        "failed_source_keys": [],
    }


def _label(key):
    proof.require(FEED_KEY.fullmatch(key))
    return Feed(key, "", None, None, "").name


def listing_line(key, count, *, partial=False):
    noun = "listing" if count == 1 else "listings"
    suffix = " (partial inventory)" if partial else ""
    return f"• {_label(key)}  ·  {count:,} {noun}{suffix}"


def _sections(lines):
    # Keep each feed on its own line even across Slack's 3,000-character boundary.
    body = ""
    for line in lines:
        if len(body) + len(line) + 1 > 3000:
            yield {"type": "section", "text": {"type": "plain_text", "text": body}}
            body = ""
        body = f"{body}\n{line}" if body else line
    yield {"type": "section", "text": {"type": "plain_text", "text": body}}


def payload(title, lines, context):
    """Use the same facts in the accessible fallback and the visible blocks."""
    if context.startswith("Manual review"):
        title = "Manual review | " + title
        lines = [*lines, "This review does not confirm a production update."]
    return {
        "text": "\n".join([title, *lines, context]),
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": title}},
            *_sections(lines),
            {"type": "context", "elements": [{"type": "plain_text", "text": context}]},
        ],
    }


def _result(audit, result, failed, context):
    rows = result["per_source_summaries"]
    full, partial = [], []
    for row in rows:
        limited = (
            row.get("partial")
            or row.get("whole_source_coverage") is False
            or row.get("baseline_hold_retained")
        )
        item = listing_line(
            row["source_key"], row["verified_listings"], partial=limited
        )
        (partial if limited else full).append(item)
    missing = [_label(k) for k in result["failed_source_keys"]]
    pending = [_label(k) for k in result["pending_source_keys"]]
    done = (
        result["complete"]
        and len(full) == len(audit["sources"])
        and not (partial or missing or pending or failed)
    )
    title = "✅ CRE listings | Complete" if done else "⚠️ CRE listings | Needs attention"
    lines = [
        f"{len(rows)} of {len(audit['sources'])} feeds with verified database results"
    ]
    if failed:
        lines.append(
            EXITS.get(audit["wrapperExitCode"], "The run ended with an error.")
        )
    lines.extend(f"• {name}  ·  Unverified" for name in missing)
    lines.extend(f"• {name}  ·  Pending" for name in pending)
    lines.extend(partial)
    lines.extend(full)
    if not done:
        lines.append(
            "Review the series report before retrying. Counts cover verified rows only."
        )
    return payload(title, lines, context)


def message(unit, filename=None, now=None):
    stamp = (
        (now or datetime.now(timezone.utc))
        .astimezone(timezone.utc)
        .strftime("%b %d %H:%M UTC")
    )
    mode = "Manual review" if filename else "Cloud"
    if filename:
        unit = "audit " + filename[17:25]
    context = f"{mode}  ·  {stamp}  ·  {unit}"
    if not filename and unit.startswith("cre-data-age-"):
        return payload(
            "⚠️ CRE listings | Freshness check failed",
            [
                "A feed may be overdue or the check could not run.",
                "Check the age report and the last database update.",
            ],
            context,
        )
    lines = ["No matching run evidence. Database results are unknown."]
    try:
        audit = find_audit(unit, filename)
        if filename:
            stamp = datetime.strptime(filename[:16], "%Y%m%dT%H%M%S%z").strftime(
                "%b %d %H:%M UTC"
            )
            context = f"Manual review  ·  {stamp}  ·  {unit}"
        if (
            audit["dispatch"] == "not_attempted"
            or audit["status"] == "launcher_failed_no_dispatch"
        ):
            reason = REFUSALS.get(
                audit["status"], "Startup checks failed. Check the launcher audit."
            )
            return payload("⚠️ CRE listings | Did not start", [reason], context)
        proof.require(
            audit["dispatch"] == "returned" and type(audit["wrapperExitCode"]) is int
        )
        code = audit["wrapperExitCode"]
        failed = code != 0 or (
            not filename and os.environ.get("MONITOR_SERVICE_RESULT") != "success"
        )
        seconds = (
            datetime.fromisoformat(
                audit["returnedAt"].replace("Z", "+00:00")
            ).timestamp()
            - audit["dispatchUnixMs"] / 1000
        )
        proof.require(seconds >= 0)
        minutes, seconds = divmod(round(seconds), 60)
        context = f"{mode}  ·  {minutes}m {seconds}s  ·  {stamp}  ·  {unit}"
        reason = EXITS.get(
            code, "Run ended with an error." if failed else "Run finished."
        )
        lines = [f"{reason} Database results could not be verified."]
        if audit["pipeline"] is False and len(audit["sources"]) > 1:
            lines = [
                f"{reason} Serial runs with multiple feeds require individual readback."
            ]
            raise proof.SummaryUnavailable()
        return _result(audit, verify(audit), failed, context)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        RuntimeError,
        OverflowError,
    ):
        # An evidence parser failure must still produce an alert. Never forward its text.
        return payload(
            "⚠️ CRE listings | Unverified",
            [
                *lines,
                "Check the service journal and reconcile the run before retrying.",
            ],
            context,
        )
