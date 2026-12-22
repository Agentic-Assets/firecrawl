"""Render one cloud result. Only exact, settled readback may contribute counts."""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

COLLECTOR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(COLLECTOR))

import cre_notification_summary as proof
import cre_stop_guarded_tier as safe
from cre_source_policy import load_source_policy
from linux.cre_run_chart import ChartError, build_chart_rows, render_png
from linux.cre_run_metrics import metric_lines
from linux.cre_run_notes import broker_note, failure_reason, fill_only_unchanged, performance_lines
from reporting.fleet_watch import FEED_KEY, Feed

AUDIT_NAME = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-f0-9]{32}\.json")
LOOKBACK = 128
STRUCTURAL_HOLD_MIN = 50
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


def audit_for_invocation(invocation_id):
    proof.require(re.fullmatch("[0-9a-f]{32}", invocation_id))
    directory = COLLECTOR / "out/linux-launcher"
    matches = []
    for path in _candidates(directory, AUDIT_NAME):
        try:
            item = _read(directory, path.name, 65536)
        except (OSError, ValueError, safe.StopRefused):
            continue
        if isinstance(item, dict) and item.get("systemdInvocationId") == invocation_id:
            matches.append(item)
    (audit,) = matches
    return _checked_audit(audit)


def _checked_audit(audit):
    proof.require(
        audit["schemaVersion"] == 1 and audit["launcher"] == "linux_checkpoint_series"
    )
    return audit


def find_audit(unit, filename):
    if filename:
        proof.require(AUDIT_NAME.fullmatch(filename))
        return _checked_audit(_read(COLLECTOR / "out/linux-launcher", filename, 65536))
    proof.require(os.environ.get("MONITOR_UNIT") == unit)
    return audit_for_invocation(os.environ.get("MONITOR_INVOCATION_ID", ""))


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
        result = proof.verified_pipeline_summary(
            path, sources, audit["expectedSha"], None, **binding
        )
        result["metrics"] = metric_lines(path, result)
        result["failed_reasons"] = _failed_reasons(path, result.get("failed_source_keys", ()))
        partial = [r["source_key"] for r in result.get("per_source_summaries", ()) if _partial(r)]
        result["partial_reasons"] = _failed_reasons(path, partial, error_only=True)
        return result
    (source,) = sources
    row = proof.verified_summary(path, source, audit["expectedSha"], None, **binding)
    return {
        "series_id": row["series_id"],
        "run_id": row["run_id"],
        "metrics": metric_lines(path, row),
        "per_source_summaries": [dict(row, source_key=source)],
        "complete": not row.get("partial"),
        "pending_source_keys": [],
        "failed_source_keys": [],
    }


def _failed_reasons(series_path, keys, *, error_only=False):
    """Map each feed to its collector state and last attempt error, if readable.

    With ``error_only`` the state is left out: a feed that was ingested as a
    partial subset keeps the error that made its whole-source artifact fail.
    """
    reasons = {}
    try:
        runs = sorted(p.name for p in (series_path / "runs").iterdir())
        manifest = _read(series_path / "runs" / runs[-1], "manifest.json", 4194304)
        for key in keys:
            checkpoint = manifest["sources"][key]
            attempts = checkpoint.get("attempts") or [{}]
            reason = failure_reason(None if error_only else checkpoint.get("state"), attempts[-1].get("error"))
            if reason:
                reasons[key] = reason
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, safe.StopRefused):
        pass
    return reasons


def _label(key):
    proof.require(FEED_KEY.fullmatch(key))
    return Feed(key, "", None, None, "").name


def _types(row):
    """The verifier's sale and lease counts each include dual listings."""
    total = row["verified_listings"]
    proof.require(type(total) is int and total >= 0)
    data = row.get("transaction_breakdown")
    status = row.get("transaction_breakdown_status")
    if (
        isinstance(data, dict)
        and isinstance(status, dict)
        and status.get("status") == "verified"
    ):
        sale, lease, both = (data.get(k) for k in ("sale", "lease", "both"))
        if all(type(n) is int and 0 <= n <= total for n in (sale, lease, both)):
            unknown = total - sale - lease + both
            if both <= min(sale, lease) and unknown >= 0:
                return sale - both, lease - both, both, unknown
    return 0, 0, 0, total


def _split(counts, *, summary=False):
    return "  ·  ".join(
        f"{number:,} {label}"
        for number, label in zip(
            counts, ("sale only", "lease only", "both", "unknown"), strict=True
        )
        if number or (summary and label != "unknown" and not counts[3])
    )


def _broker_line(row, counts, limited, why=""):
    fields = [_label(row["source_key"]), f"{row['verified_listings']:,} total"]
    fields.extend(
        [_split(counts), "partial inventory" if limited else "", broker_note(row),
         f"whole-source check refused: {why}" if limited and why else ""]
    )
    return "• " + "  ·  ".join(field for field in fields if field)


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


def _partial(row):
    return (
        row.get("partial")
        or row.get("whole_source_coverage") is False
        or row.get("baseline_hold_retained")
    )


def verified_chart_counts(result):
    """Return disjoint counts and partial keys from this already-verified result."""
    rows = result["per_source_summaries"]
    counts = {row["source_key"]: _types(row) for row in rows}
    if len(counts) != len(rows):
        raise ChartError("Duplicate verified chart source")
    return counts, {row["source_key"] for row in rows if _partial(row)}


def _chart_rows(audit, result):
    counts, partial = verified_chart_counts(result)
    failed = set(result["failed_source_keys"])
    pending = result["pending_source_keys"]
    selected = audit["sources"]
    unverified = set(result.get("unverifiable_source_keys", ()))
    if (
        set(selected) != set(counts).union(failed, pending)
        or len(selected) != len(set(selected))
        or not unverified <= failed
    ):
        raise ChartError("Chart rows do not match the verified run scope")
    return build_chart_rows(
        set(load_source_policy()).union(selected),
        counts,
        partial=partial,
        failed=failed - unverified,
        pending=pending,
        unverified=unverified,
    )


@dataclass(frozen=True)
class ChartNotification:
    cards: list[dict]
    png: bytes


def _result(audit, result, failed, context, *, threaded=False):
    rows = result["per_source_summaries"]
    full, partial = [], []
    totals = [0, 0, 0, 0]
    for row in rows:
        limited = _partial(row)
        counts = _types(row)
        for i, count in enumerate(counts):
            totals[i] += count
        # Only structural holds carry the reason. A feed holding a handful of
        # listings would repeat the same line 25 times every night.
        held = row.get("held_count")
        why = (result.get("partial_reasons") or {}).get(row["source_key"], "") if (
            type(held) is int and held >= STRUCTURAL_HOLD_MIN) else ""
        (partial if limited else full).append(_broker_line(row, counts, limited, why))

    missing = result["failed_source_keys"]
    pending = result["pending_source_keys"]
    scope = len(audit["sources"])
    done = (
        result["complete"]
        and len(full) == scope
        and not (partial or missing or pending or failed)
    )
    title = "✅ CRE listings | Complete" if done else "⚠️ CRE listings | Needs attention"
    partial_only = (
        bool(partial)
        and not (failed or missing or pending or result.get("unverifiable_source_keys"))
        and audit.get("wrapperExitCode") == 0
        and len(rows) == scope
        and {row["source_key"] for row in rows} == set(audit["sources"])
        and all(row["verified_listings"] > 0 or fill_only_unchanged(row) for row in rows)
    )
    if partial_only:
        title = "☁️ CRE listings | Finished with partial coverage"
    lines = [f"{len(rows)} of {scope} feeds with verified database results"]
    if rows:
        lines.insert(0, f"{sum(totals):,} verified brokerage listings")
        if sum(totals):
            lines.insert(1, _split(totals, summary=True))
    states = [
        (len(full), "complete"),
        (len(partial), "partial"),
        (len(missing), "unverified"),
        (len(pending), "pending"),
    ]
    if not done:
        lines.append("  ·  ".join(f"{n} {label}" for n, label in states if n))
    if failed:
        lines.append(
            EXITS.get(audit["wrapperExitCode"], "The run ended with an error.")
        )
    unverifiable = set(result.get("unverifiable_source_keys", ()))
    reasons = result.get("failed_reasons") or {}
    problems = [
        f"• {_label(k)}  ·  Unverified"
        + (" (incomplete evidence)" if k in unverifiable else "")
        + (f"  ·  {reasons[k]}" if k in reasons else "")
        for k in missing
    ]
    problems.extend(f"• {_label(k)}  ·  Pending" for k in pending)
    problems.extend(partial)
    if not (done or partial_only):
        problems.append(
            "Check the series report before retrying. Counts cover verified rows only."
        )
    if not threaded:
        return payload(title, [*lines, *problems, *full], context)

    cards = [payload(title, lines, context)]
    if problems:
        heading = "Partial coverage" if partial_only else "Needs attention"
        cards.append(payload(heading, problems, context))
    if full:
        cards.append(payload("Brokerage results", full, context))
    diagnostics = performance_lines(audit)
    if result.get("metrics"):
        diagnostics.extend(result["metrics"])
    if diagnostics:
        cards.append(payload("Run diagnostics", diagnostics, context))
    return cards


def start_message(unit):
    stamp = datetime.now(timezone.utc).strftime("%b %d %H:%M UTC")
    return payload(
        "☁️ CRE listings | Starting",
        ["Cloud startup checks are beginning."],
        f"{stamp}  ·  {unit}",
    )


def _age_alert(unit, context):
    """Describe a fresh cloud-wide snapshot, never infer a failed collection."""
    unknown = payload(
        "⚠️ CRE listings | Freshness unknown",
        [
            "Check the age service log. This alert does not confirm a collection failure."
        ],
        context,
    )
    if not (
        os.environ.get("MONITOR_UNIT") == unit
        and os.environ.get("MONITOR_SERVICE_RESULT") == "exit-code"
        and os.environ.get("MONITOR_EXIT_CODE") == "exited"
        and os.environ.get("MONITOR_EXIT_STATUS") == "1"
    ):
        return unknown
    try:
        import cre_data_age_check as age

        # Custom units can check a different roster or interval. State our
        # independent scope instead of attributing it to the original check.
        hours = age.DEFAULT_MAX_AGE_HOURS
        sources = age.cre_series_launcher.monitored_source_keys()
        report = age.evaluate(sources, max_age_hours=hours)
        gaps = []
        for row in report["sources"]:
            if row["state"] == "fresh":
                continue
            if row["state"] == "stale":
                note = f"{row['ageHours']}h since last result"
            else:
                note = {"missing": "No recent result", "future": "Future timestamp"}[
                    row["state"]
                ]
            gaps.append(f"• {_label(row['source'])}  ·  {note}")
        if not gaps:
            return unknown
        lines = [
            f"Cloud recheck  ·  {len(sources) - len(gaps)} of {len(sources)} feeds with a result in {hours}h",
            *gaps,
        ]
        if report["manifestsUnreadable"]:
            lines.append("Some run records could not be read.")
        lines.append("Includes partial results. Check database writes separately.")
        return payload("⚠️ CRE listings | Feed freshness gaps", lines, context)
    except (
        ImportError,
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        OverflowError,
    ):
        return unknown


def message(unit, filename=None, now=None, *, threaded=False, chart=False):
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
        return _age_alert(unit, context)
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
        result = verify(audit)
        cards = _result(audit, result, failed, context, threaded=threaded or chart)
        if chart and result["per_source_summaries"]:
            try:
                rows = _chart_rows(audit, result)
                png = render_png(rows, caption=context)
            except (OSError, ValueError):
                return cards
            outside = [f"• {row.name}" for row in rows if row.state == "Not selected"]
            if outside:
                cards.append(payload("Feeds outside this run", outside, context))
            return ChartNotification(cards, png)
        return cards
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
