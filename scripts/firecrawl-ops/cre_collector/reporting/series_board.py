"""Paged, read-only board for the current checkpoint series."""

from __future__ import annotations

import os
import sys
import time

import cre_series_status as status
from reporting.fleet_watch import FEED_KEY, Feed, curses, watch_pages

STAGES = {
    "failed": ("Check", "Check"),
    "committing": ("Saving", "Review"),
    "validating": ("Checking", "Review"),
    "fetching": ("Fetching", "Running"),
    "verified": ("Verified", "Sample"),
    "pending": ("Waiting", ""),
}


def render(snapshot, width, height, page):
    progress = snapshot.get("pipeline_progress")
    state = snapshot["status"]
    running = state == "running"
    series = status._safe_text(snapshot["series_id"])
    elapsed = status._duration(snapshot["elapsed_seconds"] or 0)
    header = f"CRE  /  {state.upper()}   {elapsed}   {series}   {time.strftime('%H:%M:%S', time.gmtime())} UTC"
    lines = [
        (
            header,
            "Check"
            if state
            in status.FAILURE_STATES | {"failed", "complete_with_source_failures"}
            else "title",
        )
    ]
    if snapshot.get("cleanup_unknown"):
        lines.append(
            ("Cleanup unconfirmed at exit. Check settlement before retry.", "Check")
        )
    if not progress:
        lines.append(
            (
                "No matching pipeline evidence yet. See series status for details.",
                "Review",
            )
        )
        return [(text[:width], role) for text, role in lines], 0, 1

    total, verified = snapshot["total"], progress["verified"]
    activity = progress.get("active_collection", {})
    active = {row["source"]: row for row in activity.get("fetching_sources", [])}
    samples = activity.get("host_resources", {})
    summary = f"{progress['fetching']} fetching   {progress['failed']} to check   {progress['source_workers']} slots"
    if cpu := samples.get("cpu_percent"):
        summary += f"   CPU {cpu['value']:.0f}%"
    if ram := samples.get("memory_available_bytes"):
        summary += f"   {ram['value'] / 1024**3:.1f} GiB available"
    bar = status._bar(verified, total, max(6, min(42, width - 28)))
    lines += [
        (f"{verified}/{total} verified   {bar}", "progress"),
        (summary, "title"),
        ("", ""),
        (f"{'STATUS':9} {'BROKERAGE':23} {'ROWS':>7}   PROGRESS", "title"),
    ]
    rows = progress["rows"]
    ordered = sorted(
        rows, key=lambda key: (list(STAGES).index(rows[key]["phase"]), key)
    )
    limit = max(1, height - len(lines) - 1)
    pages = max(1, (len(rows) + limit - 1) // limit)
    page = min(page, pages - 1)
    for key in ordered[page * limit : (page + 1) * limit]:
        row = rows[key]
        name = (
            Feed(key, "", None, None, "").name if FEED_KEY.fullmatch(key) else "Unknown"
        )
        label, role = STAGES[row["phase"]]
        count = f"{row['count']:,}" if "count" in row else "-"
        note = ""
        if row.get("rolled_back"):
            note = "Rolled back, no write"
        elif row.get("partial"):
            label, role, note = "Partial", "Review", "Verified subset"
            if excluded := row.get("inventory_excluded_count"):
                note = f"{excluded:,} unstable URLs excluded"
        elif not running and row["phase"] not in {"verified", "failed"}:
            label, role = "Held", "Review"
        elif key in active:
            passes = active[key].get("detail_passes", {})
            note = (
                "   ".join(
                    f"{kind} {item['completed']:,}/{item['total']:,}"
                    for kind, item in passes.items()
                )
                or f"Attempt {active[key]['attempt']}"
            )
        lines.append((f"{label:9} {name[:23]:23} {count:>7}   {note}", role))
    lines.append(
        (
            f"{page + 1}/{pages}   n next   p back   q quit   |   Details may include cached or failed items",
            "",
        )
    )
    return [(text[:width].rstrip(), role) for text, role in lines], page, pages


def show(series, interval, root=status.DEFAULT_SERIES_ROOT):
    previous = None
    interactive = False

    def read_page(width, height, page):
        nonlocal previous
        try:
            path = status.resolve_series_path(series, root)
            with status.open_series_directory(path.parent) as fd:
                manifest = status.load_manifest(path, series_fd=fd)
                snapshot = status.build_snapshot(manifest, path, series_fd=fd)
            if previous != path:
                previous, page = path, 0
            return render(snapshot, width, height, page)
        except (OSError, TypeError, ValueError, RecursionError, KeyError):
            if not interactive:
                raise
            return (
                [("CRE  /  Status unavailable. Retrying...   q quit"[:width], "Check")],
                0,
                1,
            )

    if (
        curses
        and sys.stdin.isatty()
        and sys.stdout.isatty()
        and os.getenv("TERM") not in (None, "dumb")
    ):
        try:
            interactive = True
            curses.wrapper(watch_pages, read_page, int(interval * 1000))
            return 0
        except KeyboardInterrupt:
            return 0
        except curses.error:
            interactive = False
    try:
        lines, _, _ = read_page(110, sys.maxsize, 0)
    except (OSError, TypeError, ValueError, RecursionError, KeyError):
        print("CRE status unavailable", file=sys.stderr)
        return 2
    print("\n".join(text for text, _ in lines))
    return 0
