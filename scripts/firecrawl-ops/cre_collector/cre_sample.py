"""Run short, read-only local feed checks and publish progress for fleet_watch."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path

from reporting.fleet_watch import DEFAULT_BOARD, Feed, read_summary

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
SOURCES = json.loads((DATA / "cre-source-policy.json").read_text())
BUILDOUT = {
    row[0]
    for filename in ("cre-buildout-sources.json", "cre-buildout-core-feeds.json")
    for row in json.loads((DATA / filename).read_text())
}
FIRST_PAGE = BUILDOUT | {
    "daum-commercial",
    "pyramid-brokerage",
    "jll-investor",
    "lyon-stahl",
}
BERGER = "berger-commercial"
SHARED_ENDPOINT = BUILDOUT - {BERGER, "franklin-street"}
# Keep known direct samples off the browser pool. New adapters default to the
# shared Firecrawl pool until their dependencies have been checked.
DIRECT = {
    BERGER,
    "cbre-dealflow",
    "colliers",
    "daum-commercial",
    "essex-realty",
    "foundry-commercial",
    "franklin-street",
    "interra-realty",
    "lyon-stahl",
    "marcus-millichap",
    "newmark",
    "pyramid-brokerage",
    "srs",
}
PROVIDER = {"jll-investor": "jll", "colliers-main": "colliers", "cbre-dealflow": "cbre"}
WORKERS_PER_POOL = 2
TIMEOUT_SECONDS = 210
BUILDOUT_PAUSE = 3
BUILDOUT_DELAY = "Buildout retry window exceeded"


def command(key: str, folder: Path, cap: int) -> tuple[list[str], Path]:
    node = ["node", "--import", "tsx"]
    if key == BERGER:
        request = folder / "request.json"
        item = {
            "sourceKey": key,
            "url": "https://bergercommercial.com/property-search/",
        }
        request.write_text(json.dumps({"items": [item]}))
        dest = folder / "observations"
        return [
            *node,
            "collect.ts",
            f"--observe-input={request}",
            f"--out={dest}",
        ], dest / "part-0001.json"
    output = folder / "sample.json"
    flags = [f"--source={key}", f"--max-items={cap}", f"--out={output}"]
    if key in FIRST_PAGE:
        return [*node, "sources/first-page-sample.ts", *flags], output
    return [*node, "collect.ts", *flags, "--page-cap=1", "--concurrency=1"], output


def classify(key: str, path: Path, code: int, log: Path) -> tuple[str, int, str]:
    if not path.exists():
        # Never relay arbitrary response bodies, headers or URLs to the dashboard.
        with log.open(errors="replace") as stream:
            reason = stream.read(8192)
            if key in SHARED_ENDPOINT and (
                "Buildout requested a retry delay" in reason
                or "Buildout provider retry delay" in reason
            ):
                return "Check", 0, BUILDOUT_DELAY
            status = re.search(
                r"(?:HTTP |direct GET |status[=: ]+)([45][0-9]{2})\b", reason
            )
        return "Check", 0, f"HTTP {status[1]}" if status else "No output, see local log"
    data = json.loads(path.read_bytes())
    sources = data["sources"]
    if (
        not sources
        or any(s["sourceKey"] != key for s in sources)
        or data["runMeta"].get("evidenceOnly") is not True
    ):
        return "Check", 0, "Unexpected sample format"
    if key == BERGER:
        cards = sources[0]["retainedObservations"][0]["evidence"]["sourceObservation"][
            "renderedCards"
        ]
        return (
            ("Review" if cards else "Check"),
            len(cards),
            "Site cards, IDs unverified",
        )
    if key in FIRST_PAGE:
        page = sources[0]["retainedObservations"][0]
        count = len(page["samples"])
        if page["heldOccurrences"] or code:
            return "Review", count, "Page evidence held"
        if not count:
            return "Check", 0, "No page matches"
        if key == "franklin-street":
            return "Review", count, "Site cards, old feed retired"
        if key == "lyon-stahl":
            return "Review", count, "Sale sample, lease unchecked"
        if key == "daum-commercial":
            return "Review", count, "First page, full inventory unchecked"
        return (
            "Sample",
            count,
            "Buildout first page" if key in BUILDOUT else "First page + details",
        )
    count = len(data["listings"])
    if key == "newmark":
        staging = sum(
            item["heldCount"]
            for source in sources
            for item in source.get("retainedObservations", [])
            if item.get("schema") == "newmark-nim-held-identity-v1"
        )
        if staging:
            return "Review", count, f"{staging} staging links held"
    held = any(
        s.get("retainedObservations") or s.get("jllInvestorHeldObservations")
        for s in sources
    )
    if any(row.get("detailError") for row in data["listings"]):
        return "Review", count, "Listing details failed"
    if count and any(
        s.get("method") == "Complete current lease acquisition not implemented"
        for s in sources
    ):
        return "Review", count, "Sale only, lease unavailable"
    if not count and not held:
        return "Check", 0, "No qualifying rows"
    if (
        code
        or held
        or any(s.get("error") for s in sources)
        or data["runMeta"].get("evidencePurpose") != "local_feed_sample"
    ):
        return "Review", count, "Partial evidence, see local log"
    sold = sum(row.get("statusBadge") == "Sold" for row in data["listings"])
    if sold:
        return "Sample", count, f"{sold} marked sold"
    return "Sample", count, "Local collector sample"


def run_feed(key: str, folder: Path, cap: int) -> Feed:
    start = time.monotonic()
    try:
        folder.mkdir(mode=0o700)
        cmd, output = command(key, folder, cap)
        log = folder / "log"
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(folder),
            "TMPDIR": str(folder),
            "FIRECRAWL_API_URL": "http://localhost:3002",
            "CRE_LOCAL_SAMPLE": "1",
            "JLL_DETAIL_CACHE_DIR": str(folder / "jll"),
            "COLLIERS_MAIN_DETAIL_CACHE_PATH": str(folder / "colliers.jsonl"),
            "BUILDOUT_CACHE_DIR": str(folder / "buildout"),
        }
        with log.open("x") as stream:
            result = subprocess.run(
                cmd,
                cwd=ROOT,
                env=env,
                timeout=TIMEOUT_SECONDS,
                stdout=stream,
                stderr=subprocess.STDOUT,
                check=False,
            )
        state, rows, note = classify(key, output, result.returncode, log)
    except subprocess.TimeoutExpired:
        state, rows, note = "Check", 0, "Time limit reached"
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        RecursionError,
    ):
        state, rows, note = "Check", 0, "Could not run or read sample"
    return Feed(key, state, rows, round(time.monotonic() - start, 1), note)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("keys", nargs="*", help="registered brokerage keys")
    parser.add_argument(
        "--all", action="store_true", help="check every registered feed"
    )
    parser.add_argument(
        "--out", type=Path, help="new private run directory (default timestamped)"
    )
    parser.add_argument(
        "--board",
        type=Path,
        default=DEFAULT_BOARD,
        help="folder for the rolling dashboard",
    )
    parser.add_argument("--max-items", type=int, choices=range(1, 11), default=2)
    args = parser.parse_args(argv)
    if args.all == bool(args.keys) or set(args.keys) - SOURCES.keys():
        parser.error("choose --all or one or more registered feed keys")
    board = args.board.resolve()
    board.mkdir(mode=0o700, parents=True, exist_ok=True)
    previous = read_summary(board)
    if previous is None and (board / "summary.json").exists():
        parser.error("board already contains an unreadable summary")
    out = (
        args.out.resolve()
        if args.out
        else board / datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    )
    if out.exists():
        parser.error("choose a fresh directory")
    out.mkdir(parents=True, mode=0o700)
    feeds = {
        k: Feed(k, "Waiting", None, None, "")
        for k in (SOURCES if args.all else args.keys)
    }
    earlier = [
        replace(row, earlier=True)
        for row in previous or []
        if row.key in SOURCES
        and row.key not in feeds
        and row.state not in ("Running", "Waiting")
    ]
    lock = threading.Lock()
    stop = threading.Event()

    def snapshot() -> None:
        for folder, extra in ((out, []), (board, earlier)):
            pending = folder / f".summary-{os.getpid()}.pending"
            pending.write_text(
                json.dumps(
                    {"feeds": [asdict(row) for row in (*feeds.values(), *extra)]}
                )
            )
            pending.replace(folder / "summary.json")

    def publish(feed: Feed) -> None:
        with lock:
            feeds[feed.key] = feed
            snapshot()
            if feed.state != "Running":
                rows = "-" if feed.rows is None else str(feed.rows)
                elapsed = "-" if feed.seconds is None else f"{feed.seconds:.1f}s"
                print(
                    f"{feed.state:8} {feed.name:25} {rows:>4} rows  {elapsed:>7}  {feed.note}",
                    flush=True,
                )

    # Separate worker for the shared Buildout service. Never burst across its tenants.
    def lane(keys: list[str], pause: int) -> None:
        paused = False
        for index, key in enumerate(keys):
            if paused:
                publish(
                    Feed(key, "Check", None, None, "Deferred by Buildout rate limit")
                )
                continue
            if stop.wait(pause if index else 0):
                return
            publish(Feed(key, "Running", None, None, "Fetching sample"))
            result = run_feed(key, out / key, args.max_items)
            publish(result)
            # The adapter has already exhausted its bounded provider retry window.
            if key in SHARED_ENDPOINT and result.note == BUILDOUT_DELAY:
                paused = True

    snapshot()
    print(f"Local results in {out}", flush=True)
    print(f"Watch with python3 -m reporting.fleet_watch {board}", flush=True)
    # Group sister feeds before scheduling so a busy site never ties up
    # another worker waiting on a provider lock. Buildout owns one paced lane.
    groups: dict[str, list[str]] = {}
    for key in feeds:
        if key not in SHARED_ENDPOINT:
            groups.setdefault(PROVIDER.get(key, key), []).append(key)
    with (
        ThreadPoolExecutor(max_workers=1) as buildout,
        ThreadPoolExecutor(max_workers=WORKERS_PER_POOL) as direct,
        ThreadPoolExecutor(max_workers=WORKERS_PER_POOL) as browser,
    ):
        jobs = [
            buildout.submit(
                lane, [k for k in feeds if k in SHARED_ENDPOINT], BUILDOUT_PAUSE
            )
        ]
        for keys in groups.values():
            pool = direct if all(key in DIRECT for key in keys) else browser
            jobs.append(pool.submit(lane, keys, 0))
        try:
            for job in jobs:
                job.result()
        except KeyboardInterrupt:
            stop.set()
    if stop.is_set():
        for key, row in feeds.items():
            if row.state in ("Running", "Waiting"):
                feeds[key] = Feed(key, "Check", None, None, "Interrupted")
        snapshot()
        return 130
    return int(any(feed.state != "Sample" for feed in feeds.values()))


if __name__ == "__main__":
    raise SystemExit(main())
