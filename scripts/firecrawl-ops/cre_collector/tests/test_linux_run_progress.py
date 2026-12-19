"""Exercise the cloud start observer without a service manager or Slack."""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "linux"))
import cre_failure_notify as notify
import cre_progress_evidence as evidence
import cre_run_progress as progress

UNIT = "cre-series-daily.service"
KEY = "a" * 32
TS = "1797200000.000001"
ARGS = ["--unit", UNIT, "--starting", "--follow"]


def test_same_start_edits_on_changes_and_checkin_then_exits(monkeypatch):
    events = []
    clock = 0
    values = {
        1: evidence.Progress(48, 0, 0, 0),
        2: evidence.Progress(48, 11, 2, 1, active=(("cbre", "Collecting"),)),
        4: None,
        5: None,
    }

    class Poll:
        def register(self, fd, event):
            assert fd == 99

        def poll(self, wait):
            nonlocal clock
            if wait:
                clock += 1
            return clock == 22

    def read(key):
        assert key == KEY
        return values.get(clock, values[2])

    def edit(token, parent, card):
        assert token == "fake" and parent == TS
        events.append((clock, card["text"]))
        if clock == 1:
            raise progress.EditLimited(120)

    post = Mock(return_value=TS)
    closed = Mock()
    monkeypatch.setattr(notify, "send_thread", post)
    monkeypatch.setattr(progress, "bind", lambda _: (KEY, 99))
    monkeypatch.setattr(
        notify, "os", SimpleNamespace(environ={"SLACK_BOT_TOKEN": "fake"}, close=closed)
    )
    monkeypatch.setattr(progress, "select", SimpleNamespace(poll=Poll, POLLIN=1))
    monkeypatch.setattr(progress, "time", SimpleNamespace(monotonic=lambda: clock * 60))
    monkeypatch.setattr(evidence, "snapshot", read)
    monkeypatch.setattr(progress, "update_start", edit)
    assert notify.main(ARGS) == 0
    post.assert_called_once()
    closed.assert_called_once_with(99)
    assert [minute for minute, _ in events] == [1, 3, 4, 6, 21, 22]
    assert "CBRE" in events[1][1] and "CBRE" in events[3][1]
    assert "unavailable" in events[2][1] and "CBRE" not in events[2][1]
    assert "14 of 48" in events[1][1]
    assert "11 complete  ·  2 partial  ·  1 failed" in events[1][1]
    assert "Run ended" in events[-1][1] and "success" not in events[-1][1]


def test_bind_rejects_replacement_and_strips_private_environment(monkeypatch):
    units = iter([KEY, "b" * 32])
    closed = Mock()

    def show(cmd, **kwargs):
        assert cmd[-1] == UNIT and kwargs["env"] == {"LC_ALL": "C"}
        return SimpleNamespace(
            stdout=f"ActiveState=activating\nMainPID=42\nInvocationID={next(units)}\n"
        )

    monkeypatch.setattr(progress.subprocess, "run", show)
    monkeypatch.setattr(
        progress, "os", SimpleNamespace(pidfd_open=lambda _: 99, close=closed)
    )
    assert progress.bind(UNIT) is None
    closed.assert_called_once_with(99)


@pytest.mark.parametrize("count", [1, 52, 72])
def test_accessible_totals_are_independent_of_bar_width(count):
    card = progress.card(evidence.Progress(count, count - 1, 1, 0), 1800)
    assert f"{count} of {count}" in card["text"] and "█" not in card["text"]
    assert card["blocks"][1]["text"]["text"].startswith("█" * 24 + "   100%\n")
    assert "100%" in card["text"] and "🔄" not in card["text"]
    assert "Final checks" in card["text"] and "30 min" in card["text"]
    assert "unavailable" in progress.card(None, 900)["text"]


def test_preview_and_webhooks_never_start_an_observer(monkeypatch, capsys):
    monkeypatch.setattr(progress, "bind", lambda _: pytest.fail("bound a launcher"))
    monkeypatch.setenv("SLACK_BOT_TOKEN", "fake")
    assert notify.main(ARGS + ["--dry-run"]) == 0
    assert "Starting" in capsys.readouterr().out
    assert notify.main(["--unit", UNIT, "--follow"]) == 2
    monkeypatch.delenv("SLACK_BOT_TOKEN")
    monkeypatch.setenv(notify.WEBHOOK_ENV, "https://hooks.slack.com/services/synthetic")
    monkeypatch.setattr(notify, "send", lambda *_: 200)
    assert notify.main(ARGS) == 0


def test_wait_for_invocation_on_cold_start(monkeypatch):
    pending = SimpleNamespace(stdout="ActiveState=inactive\n")
    live = SimpleNamespace(
        stdout=f"ActiveState=activating\nMainPID=42\nInvocationID={KEY}\n"
    )
    monkeypatch.setattr(
        progress.subprocess, "run", Mock(side_effect=[pending, live, live])
    )
    monkeypatch.setattr(progress, "os", SimpleNamespace(pidfd_open=lambda pid: 99))
    monkeypatch.setattr(progress.time, "sleep", lambda _: None)
    assert progress.bind(UNIT) == (KEY, 99)


def test_missed_short_run_cannot_post_a_late_start(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "fake")
    monkeypatch.setattr(progress, "bind", lambda _: None)
    monkeypatch.setattr(notify, "send_thread", lambda *_: pytest.fail("late start"))
    assert notify.main(ARGS) == 0


def test_activity_lines_are_bounded_accessible_and_clear_on_exit():
    snapshot = evidence.Progress(
        52,
        18,
        1,
        1,
        ("svn", True),
        (
            ("cushman-wakefield", "Collecting"),
            ("lee-associates", "Checking"),
            ("cbre", "Saving"),
        ),
    )
    card = progress.card(snapshot, 120)
    assert card["blocks"][0]["text"]["text"] == "☁️ CRE listings | Running 🔄"
    assert card["blocks"][1]["text"]["text"].startswith("█" * 9 + "░" * 15 + "   38%\n")
    assert "38%\n20 of 52" in card["text"] and "░" not in card["text"]
    for body in (card["text"], card["blocks"][1]["text"]["text"]):
        assert (
            "Last verified  ·  SVN (partial)\nCollecting  ·  Cushman & Wakefield\nChecking  ·  Lee & Associates\n+1 more active"
            in body
        )
        assert "CBRE" not in body
    assert "SVN" not in progress.card(snapshot, 130, ended=True)["text"]


def test_batch_progress_reports_brokerage_checks_as_awaiting_full_audit():
    snapshot = evidence.Progress(3, 0, 0, 1, awaiting_audit=2)
    card = progress.card(snapshot, 120)

    assert card["blocks"][0]["text"]["text"] == "☁️ CRE listings | Final checks"
    for body in (card["text"], card["blocks"][1]["text"]["text"]):
        assert "3 of 3 selected feeds processed" in body
        assert "2 checked, awaiting full audit  ·  1 failed" in body
        assert "Last verified" not in body and "complete" not in body
