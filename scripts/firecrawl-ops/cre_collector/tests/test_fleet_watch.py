from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from reporting.fleet_watch import main, read_summary, render


def _publish(run_dir: Path, feeds: list[dict], **metadata) -> None:
    temporary = run_dir / "summary.pending"
    temporary.write_text(json.dumps({"feeds": feeds, **metadata}), encoding="utf-8")
    temporary.replace(run_dir / "summary.json")


def _feed(key: str, state: str, **fields) -> dict:
    return {"key": key, "state": state, **fields}


@pytest.mark.parametrize("flag", [[], ["--once"]])
def test_plain_cli_reports_fleet_states_and_only_the_summary(tmp_path, flag):
    _publish(
        tmp_path,
        [
            _feed("svn", "Sample", rows=2, seconds=2.5, note="Sale sample"),
            _feed("jll", "Check", note="Search refused (HTTP 400)"),
            _feed("nai-global", "Waiting"),
        ],
    )
    (tmp_path / "raw.log").write_text("Private raw body", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-m", "reporting.fleet_watch", str(tmp_path), *flag],
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )

    assert "2/3 checked" in result.stdout
    assert (
        "SVN" in result.stdout
        and "2.5s" in result.stdout
        and "Sale sample" in result.stdout
    )
    assert (
        result.stdout.index("JLL Main")
        < result.stdout.index("SVN")
        < result.stdout.index("NAI Global")
    )
    assert "Private raw body" not in result.stdout
    assert "\x1b" not in result.stdout
    assert not result.stderr


def test_render_ignores_raw_fields_and_rejects_malformed_display_values(tmp_path):
    _publish(
        tmp_path,
        [
            _feed("bad\x1b[2J", "Check"),
            _feed("cbre", {"private": "opaque"}),
            _feed(
                "cbre",
                "Review",
                rows=True,
                seconds=float("inf"),
                note="Line\nPrivate",
                error="Raw error",
                contact="person@example.test",
            ),
            _feed("svn", "Check", note="Open https://example.test"),
            _feed("jll", "Check", note="Private person@example.test"),
        ],
    )

    lines, _, _ = render(read_summary(tmp_path), 112)
    rendered = "\n".join(line for line, _ in lines)
    assert "Review   CBRE" in rendered
    assert "3/3 checked" in rendered
    for forbidden in (
        "\x1b",
        "Private",
        "opaque",
        "Raw error",
        "example.test",
        "True",
        "inf",
    ):
        assert forbidden not in rendered


def test_narrow_terminal_pagination_remains_bounded(tmp_path):
    _publish(
        tmp_path,
        [
            _feed(f"brokerage-{i}", "Sample", note="Commercial property sample")
            for i in range(6)
        ],
    )

    first, page, pages = render(read_summary(tmp_path), width=25, height=9)
    last, last_page, last_count = render(
        read_summary(tmp_path), width=25, height=9, page=10
    )

    assert (page, pages, last_page, last_count) == (0, 3, 2, 3)
    assert len(first) == len(last) == 9
    assert all(len(line) <= 25 for line, _ in first + last)
    assert first != last
    assert any("n/p page" in line and "q quit" in line for line, _ in first)


def test_summary_can_appear_and_be_replaced(tmp_path):
    assert read_summary(tmp_path) is None
    (tmp_path / "summary.json").write_text("{", encoding="utf-8")
    assert read_summary(tmp_path) is None
    assert any("Waiting" in line for line, _ in render(None, 50)[0])
    _publish(tmp_path, [_feed("svn", "Running")])
    assert read_summary(tmp_path)[0].state == "Running"
    _publish(tmp_path, [_feed("svn", "Sample", rows=3)])
    assert read_summary(tmp_path)[0].rows == 3


def test_board_counts_only_this_run_and_distinguishes_rows_from_flags(tmp_path):
    _publish(
        tmp_path,
        [
            *[_feed(f"source-{i}", "Sample", rows=2) for i in range(44)],
            *[_feed(f"held-{i}", "Review", rows=1) for i in range(5)],
            _feed("marcus-millichap", "Check", rows=0),
            _feed("jll", "Check", earlier=True),
            _feed("kidder-mathews", "Check", earlier=True),
        ],
    )
    lines = [text for text, _ in render(read_summary(tmp_path), 90, 24)[0]]
    assert "52 feeds" in lines[0]
    assert "50/50 checked   49 returned rows" in lines[1]
    assert lines[2] == "44 unflagged   5 review   1 issue"
    assert "2 earlier" in lines[3] and "JLL Main, Kidder Mathews" in lines[3]


def test_review_without_rows_does_not_count_as_returned(tmp_path):
    _publish(
        tmp_path,
        [
            _feed("a", "Review", rows=0),
            _feed("b", "Running"),
            _feed("c", "Sample", rows=3, earlier=True),
        ],
    )
    lines = [text for text, _ in render(read_summary(tmp_path), 80)[0]]
    assert "1/2 checked   0 returned rows" in lines[1]
    assert "1 review" in lines[2] and "1 running" in lines[2]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell launcher")
def test_tracked_launcher_works_from_another_directory(tmp_path):
    launcher = Path(__file__).resolve().parents[2] / "cre-watch.command"
    folder = tmp_path / "board with spaces"
    folder.mkdir()
    _publish(folder, [_feed("tok-commercial", "Sample", rows=9)])
    run = subprocess.run(
        [str(launcher), str(folder), "--once"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "TOK Commercial" in run.stdout
    assert "1/1 checked" in run.stdout


def test_candidate_board_is_separate_and_cannot_override_a_pinned_run(
    tmp_path, monkeypatch, capsys
):
    from reporting import fleet_watch

    monkeypatch.setattr(fleet_watch, "DEFAULT_BOARD", tmp_path / "empty")
    monkeypatch.setattr(fleet_watch, "CANDIDATE_BOARD", tmp_path)
    _publish(tmp_path, [_feed("bwe", "Sample", rows=9)])
    assert fleet_watch.main(["--once"]) == 0
    assert "Waiting" in capsys.readouterr().out
    assert fleet_watch.main(["--candidates", "--once"]) == 0
    assert "BWE" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        fleet_watch.main(["--candidates", str(tmp_path)])


def test_history_lists_new_and_legacy_runs_without_rolling_rows(tmp_path, capsys):
    _publish(tmp_path, [_feed("rolling-board", "Sample")])
    old = tmp_path / "20261212-202000-000001"
    old.mkdir()
    _publish(old, [_feed("svn", "Sample", rows=2, seconds=0.3, note="Sale sample")])
    new = tmp_path / "custom-run"
    new.mkdir()
    _publish(
        new,
        [
            _feed("svn", "Check", rows=0, seconds=2.5, note="Sample timeout"),
            _feed("jll", "Sample", rows=8),
            _feed("rolled-forward", "Review", earlier=True),
        ],
        started_utc="2026-12-14T09:30:00-05:00",
        revision="0123456789abcdef" * 2 + "01234567",
        platform="darwin",
        mode="sample",
        max_items=6,
    )
    (new / "raw.log").write_text("Private raw body", encoding="utf-8")

    assert main([str(tmp_path), "--history"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[1].split() == [
        "2026-12-14T14:30:00Z",
        "01234567",
        "darwin",
        "svn",
        "Check",
        "0",
        "2.5s",
        "sample/6",
        "Sample",
        "timeout",
    ]
    assert lines[2].split()[3:7] == ["jll", "Sample", "8", "-"]
    assert lines[3].split()[:7] == [
        "2026-12-12T20:20:00Z",
        "?",
        "?",
        "svn",
        "Sample",
        "2",
        "0.3s",
    ]
    assert len(lines) == 4


def test_history_feed_filter_is_applied_before_the_run_limit(tmp_path, capsys):
    for day in range(1, 13):
        run = tmp_path / f"202612{day:02}-202000-000001"
        run.mkdir()
        _publish(run, [_feed("svn", "Sample", rows=day), _feed("jll", "Check")])
    newest = tmp_path / "20261213-202000-000001"
    newest.mkdir()
    _publish(newest, [_feed("jll", "Sample"), _feed("svn", "Check", earlier=True)])

    assert main([str(tmp_path), "--history", "--feed", "svn"]) == 0
    lines = capsys.readouterr().out.splitlines()[1:]
    assert len(lines) == 10
    assert [line.split()[3:6] for line in lines] == [
        ["svn", "Sample", str(day)] for day in range(12, 2, -1)
    ]


def test_history_skips_bad_snapshots_and_sanitizes_metadata(tmp_path, capsys):
    broken = tmp_path / "20261212-202000-000001"
    broken.mkdir()
    (broken / "summary.json").write_text("{", encoding="utf-8")
    run = tmp_path / "20261214-202000-000001"
    run.mkdir()
    _publish(
        run,
        [_feed("svn", "Check", note="Private\nbody", seconds=True, rows=-1)],
        started_utc="Private date",
        revision="Private revision",
        platform=["Private platform"],
    )

    assert main([str(tmp_path), "--history"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert lines[1].split() == [
        "2026-12-14T20:20:00Z",
        "?",
        "?",
        "svn",
        "Check",
        "-",
        "-",
        "?",
    ]
    assert main([str(tmp_path), "--history", "--feed", "jll"]) == 0
    assert capsys.readouterr().out == "No matching feed-check runs.\n"


@pytest.mark.skipif(
    sys.platform == "win32", reason="symlink creation requires privileges"
)
def test_history_ignores_symlinked_run_directories_and_summaries(tmp_path, capsys):
    outside = tmp_path / "outside"
    outside.mkdir()
    _publish(outside, [_feed("svn", "Sample")])
    board = tmp_path / "board"
    board.mkdir()
    (board / "20261212-202000-000001").symlink_to(outside, target_is_directory=True)
    run = board / "20261213-202000-000001"
    run.mkdir()
    (run / "summary.json").symlink_to(outside / "summary.json")

    assert main([str(board), "--history"]) == 0
    assert capsys.readouterr().out == "No matching feed-check runs.\n"
