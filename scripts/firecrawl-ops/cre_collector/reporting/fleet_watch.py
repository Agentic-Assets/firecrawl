"""Read-only terminal dashboard and history for local CRE feed checks."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from heapq import nlargest
from pathlib import Path

try:
    import curses
except ImportError:  # Windows Python can always use the plain snapshot.
    curses = None

DEFAULT_BOARD = Path(__file__).resolve().parents[4] / ".scratch" / "cre-feed-watch"
CANDIDATE_BOARD = DEFAULT_BOARD.with_name("cre-candidate-watch")
STATUS_COLOR = {"Check": 1, "Review": 3, "Running": 6, "Sample": 2, "Waiting": 7}
MAX_SUMMARY_CHARS = 256 * 1024
HISTORY_LIMIT = 10
RUN_FOLDER = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{6}")
REVISION = re.compile(r"[0-9a-fA-F]{40}")
RUN_PLATFORMS = {"darwin", "linux", "win32"}
FEED_KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,79}")
NOTE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .,/&()+'%:!-]{0,99}")
DISPLAY_NAMES = {
    "33-realty": "33 Realty",
    "tok-commercial": "TOK Commercial",
    "bwe": "BWE",
    "cbre-dealflow": "CBRE Deal Flow",
    "colliers": "Colliers SalesTracker",
    "jll": "JLL Main",
    "cushman-wakefield": "Cushman & Wakefield",
    "lee-associates": "Lee & Associates",
    "marcus-millichap": "Marcus & Millichap",
    "pinnacle-rea": "Pinnacle REA",
}
ACRONYMS = {"cbre", "daum", "jll", "nai", "srs", "svn", "tri"}


@dataclass(frozen=True)
class Feed:
    key: str
    state: str
    rows: int | None
    seconds: int | float | None
    note: str
    earlier: bool = False

    @property
    def name(self) -> str:
        return DISPLAY_NAMES.get(self.key) or " ".join(
            part.upper() if part in ACRONYMS else part.title()
            for part in self.key.split("-")
        )


def _read_snapshot(run_dir: Path) -> dict | None:
    path = run_dir / "summary.json"
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        with path.open(encoding="utf-8") as source:
            raw = source.read(MAX_SUMMARY_CHARS + 1)
        if len(raw) > MAX_SUMMARY_CHARS:
            return None
        summary = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(summary, dict) or not isinstance(summary.get("feeds"), list):
        return None
    return summary


def read_summary(run_dir: Path) -> list[Feed] | None:
    """Read a single atomically published snapshot, ignoring unrelated fields."""
    summary = _read_snapshot(run_dir)
    return None if summary is None else _read_feeds(summary)


def _read_feeds(summary: dict) -> list[Feed]:
    order = {state: index for index, state in enumerate(STATUS_COLOR)}
    feeds = []
    for record in summary["feeds"]:
        if not isinstance(record, dict):
            continue
        key, state = record.get("key"), record.get("state")
        if (
            not isinstance(key, str)
            or not FEED_KEY.fullmatch(key)
            or not isinstance(state, str)
            or state not in order
        ):
            continue
        rows = record.get("rows")
        seconds = record.get("seconds")
        note = record.get("note")
        feeds.append(
            Feed(
                key,
                state,
                rows if type(rows) is int and 0 <= rows <= 999_999 else None,
                seconds
                if type(seconds) in (int, float) and 0 <= seconds < 24 * 60 * 60
                else None,
                note
                if isinstance(note, str) and NOTE.fullmatch(note) and "://" not in note
                else "",
                earlier=record.get("earlier") is True,
            )
        )
    return sorted(feeds, key=lambda feed: (feed.earlier, order[feed.state], feed.name))


def _run_timestamp(started_utc: object, folder: str) -> datetime | None:
    if isinstance(started_utc, str):
        if started_utc.endswith("Z"):
            started_utc = started_utc[:-1] + "+00:00"
        try:
            stamp = datetime.fromisoformat(started_utc)
            if stamp.tzinfo is not None:
                return stamp.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    if RUN_FOLDER.fullmatch(folder):
        try:
            return datetime.strptime(f"{folder}+0000", "%Y%m%d-%H%M%S-%f%z")
        except ValueError:
            pass
    return None


def _history_runs(
    board: Path, feed_key: str | None
) -> Iterator[tuple[datetime, str, str, str, list[Feed]]]:
    try:
        if board.is_symlink():
            return
        children = list(board.iterdir())
    except OSError:
        return
    for run_dir in children:
        try:
            if not stat.S_ISDIR(run_dir.lstat().st_mode):
                continue
        except OSError:
            continue
        summary = _read_snapshot(run_dir)
        if summary is None:
            continue
        stamp = _run_timestamp(summary.get("started_utc"), run_dir.name)
        if stamp is None:
            continue
        feeds = [
            feed
            for feed in _read_feeds(summary)
            if not feed.earlier and (feed_key is None or feed.key == feed_key)
        ]
        if feeds:
            revision = summary.get("revision")
            short_rev = (
                revision[:8].lower()
                if isinstance(revision, str) and REVISION.fullmatch(revision)
                else "?"
            )
            platform = summary.get("platform")
            host = (
                platform
                if isinstance(platform, str) and platform in RUN_PLATFORMS
                else "?"
            )
            cap = summary.get("max_items")
            mode = "inventory" if summary.get("mode") == "inventory" else "?"
            if summary.get("mode") == "sample" and type(cap) is int and 1 <= cap <= 10:
                mode = f"sample/{cap}"
            yield stamp, short_rev, host, mode, feeds


def _print_history(board: Path, feed_key: str | None) -> None:
    runs = nlargest(
        HISTORY_LIMIT, _history_runs(board, feed_key), key=lambda run: run[0]
    )
    if not runs:
        print("No matching feed-check runs.")
        return
    print(
        f"{'STARTED (UTC)':20} {'REVISION':8} {'PLATFORM':8} {'FEED':22} "
        f"{'STATE':8} {'ROWS':>6} {'TIME':>8}  {'MODE':9} NOTE"
    )
    for stamp, revision, platform, mode, feeds in runs:
        timestamp = stamp.isoformat(timespec="seconds").replace("+00:00", "Z")
        for feed in feeds:
            rows = "-" if feed.rows is None else str(feed.rows)
            elapsed = "-" if feed.seconds is None else f"{feed.seconds:.1f}s"
            line = (
                f"{timestamp} {revision:8} {platform:8} {feed.key:22} "
                f"{feed.state:8} {rows:>6} {elapsed:>8}  {mode:9} {feed.note}"
            )
            print(line.rstrip())


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, remainder = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{remainder:02}"
    hours, remainder = divmod(minutes, 60)
    return f"{hours}h{remainder:02}"


def render(
    feeds: list[Feed] | None,
    width: int,
    height: int | None = None,
    page: int = 0,
) -> tuple[list[tuple[str, str]], int, int]:
    """Return lines paired with visual roles and the adjusted page state."""
    if feeds is None:
        lines = [("CRE fleet check", "title"), ("Waiting for a readable summary", "")]
        if height is not None:
            lines.append(("q quit", ""))
        return [(text[:width], role) for text, role in lines], 0, 1

    current = [feed for feed in feeds if not feed.earlier]
    earlier = [feed for feed in feeds if feed.earlier]
    counts = Counter(feed.state for feed in current)
    with_rows = sum(bool(feed.rows) for feed in current)
    checked = sum(feed.state in ("Sample", "Review", "Check") for feed in current)
    limit = max(1, height - 7) if height is not None else max(1, len(feeds))
    pages = max(1, (len(feeds) + limit - 1) // limit)
    page = min(max(0, page), pages - 1)
    name_width = max(12, min(22, width - 53))
    header = f"{'STATUS':8} {'BROKERAGE':{name_width}} {'ROWS':>4} {'TIME':>6}   NOTE"
    counts_line = "   ".join(
        f"{counts[state]} {label}"
        for state, label in (
            ("Sample", "unflagged"),
            ("Review", "review"),
            ("Check", "issue" if counts["Check"] == 1 else "issues"),
            ("Running", "running"),
            ("Waiting", "waiting"),
        )
        if state not in ("Running", "Waiting") or counts[state]
    )
    progress = f"{checked}/{len(current)} checked"
    if width >= 55:
        progress = "Latest run " + progress
    if width >= len(progress) + 20:
        progress += f"   {with_rows} returned rows"
    size = max(0, min(width - len(progress) - 3, 45))
    filled = size * checked // max(1, len(current))
    bar = "=" * filled + "-" * (size - filled)
    heading = "CRE  /  LOCAL FEED CHECK"
    history = ""
    if earlier:
        heading += f"   {len(feeds)} feeds"
        history = f"* {len(earlier)} earlier, excluded from this run"
        names = ", ".join(row.name for row in earlier)
        if len(history) + len(names) + 5 <= width:
            history += "  /  " + names
    lines = [
        (heading, "title"),
        (f"{progress}   {bar}", "progress"),
        (counts_line, "title"),
        (history, ""),
        (header, "title"),
    ]
    for feed in feeds[page * limit : (page + 1) * limit]:
        name = ("* " if feed.earlier else "") + feed.name
        duration = _duration(feed.seconds)
        rows = "-" if feed.rows is None else str(feed.rows)
        lines.append(
            (
                f"{feed.state:8} {name[:name_width]:{name_width}} {rows:>4} {duration:>6}   {feed.note}",
                feed.state,
            )
        )
    footer = "Local samples only  /  No database writes"
    if height is not None:
        controls = "n/p page  q quit" if width < 35 else "n next   p back   q quit"
        footer = f"{page + 1}/{pages}   {controls}"
        if width >= 59:
            footer += "   |   Local samples only"
    lines.extend([("", ""), (footer, "")])
    return [(text[:width].rstrip(), role) for text, role in lines], page, pages


def watch_pages(screen, read_page, interval_ms: int) -> None:
    """Share the terminal palette, resize handling and paging across boards."""
    screen.timeout(interval_ms)
    attributes = {"title": curses.A_BOLD}
    if curses.has_colors() and "NO_COLOR" not in os.environ:
        curses.start_color()
        background = curses.COLOR_BLACK
        try:
            curses.use_default_colors()
            background = -1
        except curses.error:
            pass
        for pair, (state, foreground) in enumerate(STATUS_COLOR.items(), 1):
            curses.init_pair(pair, foreground, background)
            attributes[state] = curses.color_pair(pair)
        attributes["progress"] = attributes["Running"]
        attributes["Check"] |= curses.A_BOLD
    try:
        curses.curs_set(0)
    except curses.error:
        pass

    page = 0
    while True:
        screen.erase()
        height, width = screen.getmaxyx()
        lines, page, pages = read_page(max(0, min(width - 1, 112)), height, page)
        for y, (line, role) in enumerate(lines[:height]):
            if line:
                screen.addstr(y, 0, line, attributes.get(role, 0))
        screen.refresh()
        key = screen.getch()
        if key in (ord("q"), ord("Q"), 4):
            return
        if key in (ord("n"), ord("N"), curses.KEY_RIGHT):
            page = (page + 1) % pages
        if key in (ord("p"), ord("P"), curses.KEY_LEFT):
            page = (page - 1) % pages


def _watch(screen, run_dir: Path) -> None:
    previous = None

    def read_page(width, height, page):
        nonlocal previous
        feeds = read_summary(run_dir)
        selected = frozenset(row.key for row in feeds or [] if not row.earlier)
        if previous != selected:
            page = 0
        previous = selected
        lines, page, pages = render(feeds, width, height, page)
        if feeds:
            try:
                modified = (run_dir / "summary.json").stat().st_mtime
                stamp = time.strftime(
                    "Updated %b %d %H:%M:%S", time.localtime(modified)
                )
                if width > len(lines[0][0]) + len(stamp) + 3:
                    lines[0] = (lines[0][0] + "   " + stamp, "title")
            except OSError:
                pass
        return lines, page, pages

    watch_pages(screen, read_page, 1000)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    board = parser.add_mutually_exclusive_group()
    board.add_argument(
        "--candidates", action="store_true", help="follow the separate candidate board"
    )
    board.add_argument(
        "run_dir",
        type=Path,
        nargs="?",
        help="follow this folder, or read its saved runs with --history",
    )
    parser.add_argument("--once", action="store_true", help="print one plain snapshot")
    parser.add_argument(
        "--history",
        action="store_true",
        help=f"show the {HISTORY_LIMIT} most recent matching runs on the board",
    )
    parser.add_argument("--feed", metavar="KEY", help="show only this feed in history")
    args = parser.parse_args(argv)
    if args.feed is not None and (
        not args.history or not FEED_KEY.fullmatch(args.feed)
    ):
        parser.error("--feed requires --history and a valid feed key")
    run_dir = args.run_dir or (CANDIDATE_BOARD if args.candidates else DEFAULT_BOARD)
    if args.history:
        _print_history(run_dir, args.feed)
        return 0
    if (
        not args.once
        and curses is not None
        and os.environ.get("TERM") not in (None, "dumb")
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    ):
        try:
            curses.wrapper(_watch, run_dir)
            return 0
        except KeyboardInterrupt:
            return 0
        except curses.error:
            pass

    width = min(112, shutil.get_terminal_size((100, 30)).columns)
    lines, _, _ = render(read_summary(run_dir), width)
    print("\n".join(text for text, _ in lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
