"""Allowlisted Slack annotations for verified rows and launcher startup evidence."""

from __future__ import annotations

import re
import sys


def fill_only_unchanged(row: dict) -> bool:
    """A fields-fill feed that wrote nothing because its candidates were already current.

    Matthews only fills fields on existing parents, so zero updated rows with
    verified unchanged candidates is a healthy night, not lost coverage. A row
    that held every candidate (nothing unchanged) does not qualify.
    """
    if row.get("measurement") != "existing_parents_fields_filled":
        return False
    counts = [row.get(k) for k in ("candidate_count", "held_count", "verified_listings")]
    if not all(type(n) is int and n >= 0 for n in counts):
        return False
    candidates, held, updated = counts
    return candidates - held - updated > 0


_URL = re.compile(r"https?://\S+")
# Credential-shaped text: "Authorization: Bearer x", "api_key=x", "token: x", or a long mixed token.
_SECRET = re.compile(
    r"(?i)\bauthorization\W{1,3}(?:(?:bearer|basic)\s+)?\S+|\bbearer\s+\S+"
    r"|\b[\w-]*(?:key|token|secret|password)\W?\s?[:=]\s*\S+"
    r"|\b(?=[\w-]*\d)(?=[\w-]*[a-z])[\w-]{32,}")
_UNSAFE = re.compile(r"[^A-Za-z0-9 .,:;()'/_=+-]")


def failure_reason(state: object, error: object) -> str:
    """Short, allowlisted reason for a source that did not ingest.

    The state is the collector's own enum. The error is the collector's own
    validation message, but it can echo a fragment of provider content, so it is
    stripped of links and credential-shaped text, reduced to plain characters and capped.
    """
    label = state.replace("_", " ") if isinstance(state, str) and re.fullmatch(r"[a-z_]{1,40}", state) else ""
    detail = ""
    if isinstance(error, str):
        detail = " ".join(_UNSAFE.sub(" ", _SECRET.sub(" ", _URL.sub(" ", error))).split())[:140].strip()
    return ": ".join(part for part in (label, detail) if part)


def broker_note(row: dict) -> str:
    """Describe explicit holds and limitations without relaying provider text."""
    notes = []
    if row.get("measurement") == "existing_parents_fields_filled":
        candidates, held, updated = (row.get(k) for k in ("candidate_count", "held_count", "verified_listings"))
        if (row.get("source_key") == "matthews"
                and all(type(n) is int and n >= 0 for n in (candidates, held, updated))
                and candidates >= held + updated):
            notes.append(f"{updated:,} updated, {candidates - held - updated:,} unchanged")
        else:
            notes.append("existing listings updated only")
    if row.get("source_key") == "foundry-commercial":
        added, topped_up = row.get("added_count"), row.get("topped_up_count")
        if all(type(n) is int and 0 <= n <= sys.maxsize for n in (added, topped_up)):
            notes.append(f"{added:,} added, {topped_up:,} topped up")
    if row.get("baseline_hold_retained") is True:
        notes.append("baseline still on hold")
    if row.get("terminal_stop") == "worker_failed":
        notes.append("later batch failed")
    elif row.get("terminal_stop") == "source_stopped":
        notes.append("detail collection stopped")

    fields = [
        ("held_count", "held for review"),
        ("database_held_count", "held in database checks"),
        ("buildout_pending", "pending on Buildout"),
        ("verified_inventory_only", "indexed without detail refresh"),
        ("incomplete_count", "with missing fields"),
    ]
    if row.get("source_key") == "colliers-main":
        # These three reasons partition the holds. Do not add them again.
        fields[0:1] = [
            ("unavailable_count", "unavailable (HTTP 404)"),
            ("identity_conflict_count", "held for conflicting property paths"),
            ("unconfirmed_count", "awaiting confirmation"),
        ]
    elif row.get("source_key") == "daum-commercial":
        fields.append(("inventory_excluded_count", "unstable inventory URLs excluded"))
    elif row.get("source_key") == "matthews":
        fields.append(("source_held_count", "source observations held before staging"))
    elif row.get("source_key") == "avison-young":
        fields[0] = ("held_count", "source observations held")
    for field, description in fields:
        count = row.get(field)
        if type(count) is int and 0 < count <= sys.maxsize:
            included = (
                field == "database_held_count"
                and row.get("source_key") == "foundry-commercial"
            )
            prefix = "including " if included else ""
            notes.append(f"{prefix}{count:,} {description}")
    if row.get("whole_lease_coverage") == "unknown":
        notes.append("lease coverage unconfirmed")
    return ", ".join(notes)


def performance_lines(audit: dict) -> list[str]:
    """Startup diagnostics only. The launcher does not measure whole-run peaks."""
    lines = []
    startup = audit.get("startupAdmission")
    if isinstance(startup, dict):
        elapsed = startup.get("elapsedMilliseconds")
        if type(elapsed) is int and 0 <= elapsed <= sys.maxsize:
            lines.append(f"Startup checks  ·  {elapsed / 1000:.1f}s")
    host = audit.get("hostAdmission")
    if isinstance(host, dict) and host.get("scope") == "linux_host_start_time_only":
        memory = host.get("effectiveAvailableGiB")
        if type(memory) in (int, float) and 0 <= memory <= sys.maxsize:
            lines.append(f"Memory available at startup  ·  {memory:.2f} GiB")
        cpu = host.get("cpuPercentDiagnostic")
        if type(cpu) in (int, float) and 0 <= cpu <= 100:
            lines.append(f"Host CPU at startup  ·  {cpu:.1f}%")
    return lines
