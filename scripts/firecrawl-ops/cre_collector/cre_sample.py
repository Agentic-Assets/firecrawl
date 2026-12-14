"""Run short, read-only local feed checks and publish progress for fleet_watch."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from reporting.fleet_watch import CANDIDATE_BOARD, DEFAULT_BOARD, Feed, read_summary

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
SOURCES = json.loads((DATA / "cre-source-policy.json").read_text())
CANDIDATES = frozenset(
    json.loads((DATA / "cre-public-sample-candidates.json").read_text())
)
BUILDOUT = {
    row[0]
    for filename in ("cre-buildout-sources.json", "cre-buildout-core-feeds.json")
    for row in json.loads((DATA / filename).read_text())
}
FIRST_PAGE = (
    BUILDOUT
    | {
        "daum-commercial",
        "pyramid-brokerage",
        "jll-investor",
        "lyon-stahl",
    }
    | CANDIDATES
)
BERGER = "berger-commercial"
INVENTORY = {BERGER, "franklin-street", "daum-commercial", "newmark"}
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
} | CANDIDATES
PROVIDER = {"jll-investor": "jll", "colliers-main": "colliers", "cbre-dealflow": "cbre"}
WORKERS_PER_POOL = 2
TIMEOUT_SECONDS = 210
BUILDOUT_PAUSE = 3
BUILDOUT_DELAY = "Buildout retry window exceeded"


def command(key: str, folder: Path, cap: int | None) -> tuple[list[str], Path]:
    node = ["node", "--import", "tsx"]
    if cap is None:
        output = folder / "inventory.json"
        # Newmark paginates all rows even with a cap. Keep its full local projection.
        script = "collect.ts" if key == "newmark" else "sources/inventory-sample.ts"
        return [
            *node,
            script,
            f"--source={key}",
            "--max-items=0",
            f"--out={output}",
        ], output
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
    if data["runMeta"].get("evidencePurpose") == "inventory_sample":
        observations = sources[0]["retainedObservations"]
        if key == "daum-commercial":
            passes = observations[0]["passes"]
            page = passes[0]
            count = observations[0]["distinctUrls"]
            if len(passes) > 1:
                return (
                    "Review",
                    count,
                    f"Across {len(passes)} passes, inventory unstable",
                )
            if not count:
                return "Check", 0, "No inventory cards"
            note = (
                f"{page['repeated']} repeats" if page["repeated"] else "pass incomplete"
            )
            if not page.get("failure") and not code:
                return "Sample", count, "One reconciled pass, details unchecked"
            return "Review", count, f"{count}/{page['reportedTotal']} unique, {note}"
        count = sum(len(o.get("records", [])) for o in observations)
        if not count:
            return "Check", 0, "No usable inventory"
        if code or any(
            o.get("held") or o.get("failure") or not o.get("records")
            for o in observations
        ):
            return "Review", count, "Partial inventory, see evidence"
        if key == BERGER:
            checks = observations[0].get("detailChecks", [])
            matched = sum("reason" not in check for check in checks)
            note = (
                f"{matched}/{len(checks)} IDs matched, legacy open"
                if checks
                else "IntellCRE IDs, legacy match open"
            )
            return "Review", count, note
        if key != "franklin-street" or len(observations) != 2:
            return "Review", count, "Missing inventory pass"
        return "Sample", count, "Sale + lease index, metadata only"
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
        if key == "lyon-stahl":
            passes = {p["transaction"]: p for p in page["passes"]}
            sale = passes.get("sale", {}).get("sampleCount", 0)
            lease = passes.get("lease", {}).get("sampleCount", 0)
            cards = sum(
                len(p.get("filterEvidence", {}).get("cardEvidence", []))
                for p in passes.values()
            )
            observed = {
                row["lyonStahlPostId"]
                for p in passes.values()
                for row in p.get("filterEvidence", {}).get("detailObservations", [])
            }
            observed.update(
                row["lyonStahlPostId"]
                for row in page["samples"]
                if row.get("lyonStahlPostId")
            )
            if observed and (not sale or not lease or page["heldOccurrences"] or code):
                return (
                    "Review",
                    len(observed),
                    f"{count} verified offers, partial sample",
                )
            if not count and not cards:
                return "Check", 0, "No qualifying details or cards"
            if not count:
                return "Review", 0, f"{cards} cards, no verified details"
            note = f"{sale} sale / {lease} lease details"
            if not sale or not lease or page["heldOccurrences"] or code:
                return "Review", count, note + ", partial"
            return "Sample", count, note
        if page["heldOccurrences"] or code:
            return "Review", count, "Page evidence held"
        if not count:
            return "Check", 0, "No page matches"
        if key == "franklin-street":
            return "Review", count, "Site cards, old feed retired"
        if key == "daum-commercial":
            return "Review", count, "First page, full inventory unchecked"
        if key in CANDIDATES:
            return "Sample", count, "Broker cards, candidate evidence only"
        return (
            "Sample",
            count,
            "Buildout first page" if key in BUILDOUT else "First page + details",
        )
    count = len(data["listings"])
    if key == "newmark":
        holds = [
            item
            for source in sources
            for item in source.get("retainedObservations", [])
            if item.get("schema") == "newmark-nim-held-identity-v1"
        ]
        if holds:
            total = sum(item["heldCount"] for item in holds)
            label = "staging links"
            if any(
                item.get("reason", "staging_website_url") != "staging_website_url"
                for item in holds
            ):
                label = "website identities"
            return "Review", count, f"{total} {label} held"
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


@dataclass(frozen=True)
class SampleResult(Feed):
    started_utc: str = ""
    exit_code: int | None = None
    stage: str | None = None
    http_status: int | None = None
    retries: int | None = None


def sample_revision() -> str | None:
    """Identify the checkout without requiring Git on a packaged host."""
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT,
            stderr=subprocess.DEVNULL,
            timeout=3,
            text=True,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return sha if re.fullmatch(r"[a-f0-9]{40}", sha) else None


def sample_diagnostics(log: Path, key: str, state: str, note: str):
    # Extract only fixed stage names and bounded numbers. No URLs or response text.
    try:
        with log.open(errors="replace") as stream:
            text = stream.read(65536)
    except OSError:
        text = ""
    stage = None
    retries = None
    status = None
    if key in SHARED_ENDPOINT:
        if "Buildout connection timed out, retrying once" in text:
            retries = 1
            if state == "Sample":
                stage = "inventory"
                note += ", recovered after connection timeout"
        if note == "No output, see local log" and "UND_ERR_CONNECT_TIMEOUT" in text:
            stage = "inventory"
            note = "Buildout connection timed out"
        elif note == "No output, see local log" and retries:
            stage = "inventory"
            note = "Buildout retry did not recover"
    if key == "colliers-main":
        for line in text.splitlines():
            if not line.startswith('{"event":"colliers_sitemap_') or len(line) > 256:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("event") == "colliers_sitemap_recovered":
                if state == "Sample" and retries:
                    label = "retry" if retries == 1 else "retries"
                    cause = f" HTTP {status}" if status else ""
                    note = f"{note}, {stage}{cause} recovered after {retries} {label}"
                else:
                    # A later failure in details must not be blamed on discovery.
                    stage = status = None
                continue
            if event["event"] != "colliers_sitemap_request_failed" or event.get(
                "stage"
            ) not in ("index", "properties"):
                continue
            stage = "sitemap " + event["stage"]
            code = event.get("status")
            status = code if type(code) is int and 400 <= code <= 599 else None
            if type(event.get("retry_ms")) is int:
                retries = (retries or 0) + 1
            elif event.get("access_wall") is True:
                note = f"{stage} access wall" + (f" HTTP {status}" if status else "")
            elif event.get("settlement_unknown") is True:
                note = f"{stage} cleanup unknown"
            else:
                note = f"{stage} HTTP {status}" if status else f"{stage} failed"
    if stage is None and state != "Sample":
        if "JLL GraphQL" in text:
            stage = "search"
        elif "inventory HTTP" in text:
            stage = "inventory"
        elif note == "Listing details failed":
            stage = "details"
        match = re.fullmatch(r"HTTP ([45][0-9]{2})", note)
        if match:
            status = int(match[1])
            if stage:
                note = f"{stage} {note}"
    return stage, status, retries, note


def run_feed(key: str, folder: Path, cap: int | None) -> Feed:
    start = time.monotonic()
    started = datetime.now(timezone.utc).isoformat()
    code = None
    log = folder / "log"
    try:
        folder.mkdir(mode=0o700)
        cmd, output = command(key, folder, cap)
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
                timeout=240 if key == "lyon-stahl" else TIMEOUT_SECONDS,
                stdout=stream,
                stderr=subprocess.STDOUT,
                check=False,
            )
        code = result.returncode
        state, rows, note = classify(key, output, code, log)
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
    stage, status, retries, note = sample_diagnostics(log, key, state, note)
    return SampleResult(
        key,
        state,
        rows,
        round(time.monotonic() - start, 1),
        note,
        started_utc=started,
        exit_code=code,
        stage=stage,
        http_status=status,
        retries=retries,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("keys", nargs="*", help="brokerage keys")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--all", action="store_true", help="check every registered feed"
    )
    selection.add_argument(
        "--candidates",
        action="store_true",
        help="check named unregistered candidates: " + ", ".join(sorted(CANDIDATES)),
    )
    parser.add_argument(
        "--out", type=Path, help="new private run directory (default timestamped)"
    )
    parser.add_argument(
        "--board",
        type=Path,
        help="folder for the rolling dashboard",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--max-items", type=int, choices=range(1, 11), default=6)
    mode.add_argument(
        "--inventory",
        action="store_true",
        help="retain inventory for Berger, Franklin Street, DAUM or Newmark",
    )
    args = parser.parse_args(argv)
    allowed_keys = CANDIDATES if args.candidates else SOURCES.keys()
    if args.all == bool(args.keys) or set(args.keys) - allowed_keys:
        parser.error(
            "choose --all or name feed keys (use --candidates for unregistered keys)"
        )
    if args.inventory and (args.all or args.candidates or set(args.keys) - INVENTORY):
        parser.error("--inventory supports only " + ", ".join(sorted(INVENTORY)))
    default_board = CANDIDATE_BOARD if args.candidates else DEFAULT_BOARD
    board = (args.board or default_board).resolve()
    board.mkdir(mode=0o700, parents=True, exist_ok=True)
    previous = read_summary(board)
    if any((row.key in CANDIDATES) != args.candidates for row in previous or []):
        parser.error("use separate boards for registered feeds and candidates")
    if previous is None and (board / "summary.json").exists():
        parser.error("board already contains an unreadable summary")
    started = datetime.now(timezone.utc)
    stamp = started.strftime("%Y%m%d-%H%M%S-%f")
    out = args.out.resolve() if args.out else board / stamp
    if out.exists():
        parser.error("choose a fresh directory")
    out.mkdir(parents=True, mode=0o700)
    run = {
        "started_utc": started.isoformat(),
        "revision": sample_revision(),
        "platform": sys.platform,
        "mode": "inventory" if args.inventory else "sample",
        "max_items": None if args.inventory else args.max_items,
    }
    feeds = {
        k: Feed(k, "Waiting", None, None, "")
        for k in (SOURCES if args.all else args.keys)
    }
    earlier = [
        replace(row, earlier=True)
        for row in previous or []
        if row.key in allowed_keys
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
                    {**run, "feeds": [asdict(row) for row in (*feeds.values(), *extra)]}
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
            result = run_feed(
                key, out / key, None if args.inventory else args.max_items
            )
            publish(result)
            # The adapter has already exhausted its bounded provider retry window.
            if key in SHARED_ENDPOINT and result.note == BUILDOUT_DELAY:
                paused = True

    snapshot()
    print(f"Local results in {out}", flush=True)
    # A sample may run in a disposable clone. Keep the viewer relative to
    # the user's checkout and only pin the shared board to its absolute path.
    watch = (
        subprocess.list2cmdline(
            [
                "python",
                "scripts/firecrawl-ops/cre_collector/reporting/fleet_watch.py",
                str(board),
            ]
        )
        if os.name == "nt"
        else shlex.join(["./scripts/firecrawl-ops/cre-watch.command", str(board)])
    )
    print(f"Watch with (from repository root): {watch}", flush=True)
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
    # External --out may be disposable. Keep only its safe summary on the board.
    if out.parent != board:
        history = board / stamp
        try:
            history.mkdir(mode=0o700)
            pending = history / ".pending"
            pending.write_bytes((out / "summary.json").read_bytes())
            pending.replace(history / "summary.json")
        except OSError:
            print(
                "History copy unavailable. Original run summary retained.",
                file=sys.stderr,
            )
    if stop.is_set():
        return 130
    return int(any(feed.state != "Sample" for feed in feeds.values()))


if __name__ == "__main__":
    raise SystemExit(main())
