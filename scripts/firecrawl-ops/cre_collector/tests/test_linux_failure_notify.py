"""Offline tests for linux/cre_failure_notify.py.

Every request goes through the notifier's real urllib opener (redirect refusal
included) with a recording https handler in front of the network handlers, so
nothing leaves the process.
"""

from __future__ import annotations

import io
import json
import sys
import urllib.error
import urllib.request
import urllib.response
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path

import pytest

COLLECTOR_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(COLLECTOR_DIR / "linux"))

import cre_failure_notify as notify

WEBHOOK = "https://hooks.slack.com/services/T000/B000/sEcReTtOkEn"
UNIT = "cre-series-daily.service"


class RecordingHttps(urllib.request.BaseHandler):
    """Answers every https request in place of the network."""

    handler_order = 0  # ahead of ProxyHandler and HTTPSHandler

    def __init__(self, status=200, headers=None, error=None):
        self.status, self.headers, self.error = status, headers or {}, error
        self.requests = []

    def https_open(self, request):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        headers = Message()
        for key, value in self.headers.items():
            headers[key] = value
        response = urllib.response.addinfourl(io.BytesIO(b"ok"), headers, request.full_url, code=self.status)
        response.msg = "fake"  # HTTPErrorProcessor reads the reason phrase
        return response


@pytest.fixture
def wire(monkeypatch):
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("MONITOR_INVOCATION_ID", raising=False)
    real_build = notify._build_opener

    def install(**kwargs):
        handler = RecordingHttps(**kwargs)

        def build():
            opener = real_build()
            opener.add_handler(handler)
            return opener

        monkeypatch.setattr(notify, "_build_opener", build)
        return handler

    return install


def _run(monkeypatch, capsys, argv, webhook=WEBHOOK):
    if webhook is None:
        monkeypatch.delenv(notify.WEBHOOK_ENV, raising=False)
    else:
        monkeypatch.setenv(notify.WEBHOOK_ENV, webhook)
    code = notify.main(argv)
    captured = capsys.readouterr()
    if webhook:
        assert webhook not in captured.out + captured.err
        assert "sEcReT" not in captured.out + captured.err
    return code, captured


def test_success_posts_one_json_alert(monkeypatch, capsys, wire):
    handler = wire(status=200)
    code, captured = _run(monkeypatch, capsys, ["--unit", UNIT])
    assert code == 0 and UNIT in captured.out
    [request] = handler.requests
    assert request.get_method() == "POST" and request.full_url == WEBHOOK
    assert request.timeout == notify.REQUEST_TIMEOUT_SECONDS
    assert request.get_header("Content-type") == "application/json"
    data = json.loads(request.data)
    assert "Unverified" in data["text"] and UNIT in data["text"]
    assert [b["type"] for b in data["blocks"]] == ["header", "section", "context"]


@pytest.mark.parametrize("status", [404, 500])
def test_non_2xx_reply_fails(monkeypatch, capsys, wire, status):
    handler = wire(status=status)
    code, captured = _run(monkeypatch, capsys, ["--unit", UNIT])
    assert code == 1 and f"HTTP {status}" in captured.err and len(handler.requests) == 1


def test_redirect_is_refused_not_followed(monkeypatch, capsys, wire):
    handler = wire(status=302, headers={"Location": "https://evil.test/collect"})
    code, captured = _run(monkeypatch, capsys, ["--unit", UNIT])
    assert code == 1 and "HTTP 302" in captured.err
    assert [request.full_url for request in handler.requests] == [WEBHOOK]


def test_transport_error_never_echoes_the_url(monkeypatch, capsys, wire):
    handler = wire(error=urllib.error.URLError(f"cannot reach {WEBHOOK}"))
    code, captured = _run(monkeypatch, capsys, ["--unit", UNIT])
    assert code == 1 and "URLError" in captured.err and len(handler.requests) == 1


@pytest.mark.parametrize(
    "webhook",
    [
        None,
        "",
        "http://hooks.slack.com/services/T000/B000/sEcReT",
        "https://hooks.slack.com.evil.test/services/T000/B000/sEcReT",
        "https://evil.test/services/T000/B000/sEcReT",
        "https://hooks.slack.com@evil.test/services/T000/B000/sEcReT",
        "https://hooks.slack.com:8443/services/T000/B000/sEcReT",
        "https://hooks.slack.com/api/T000/B000/sEcReT",
        "https://hooks.slack.com/services/",
        "https://hooks.slack.com/services/T000/B000/sEcReT?next=https://evil.test",
        "https://hooks.slack.com/services/T000/B000/sEcReT\n",
    ],
)
def test_missing_or_invalid_webhook_sends_nothing(monkeypatch, capsys, wire, webhook):
    handler = wire()
    code, captured = _run(monkeypatch, capsys, ["--unit", UNIT], webhook=webhook)
    assert code == 1 and notify.WEBHOOK_ENV in captured.err and handler.requests == []


@pytest.mark.parametrize(
    "unit",
    [
        "",
        "cre-series-daily",                 # no unit type
        "-cre.service",
        "../../etc/passwd.service",
        "cre series.service",
        "cre\\x2dseries.service",           # escape sequences are refused
        "cre.service; rm -rf /",
        "cre.service\n<!channel>",
    ],
)
def test_unit_name_must_be_a_plain_systemd_name(monkeypatch, capsys, wire, unit):
    handler = wire()
    code, captured = _run(monkeypatch, capsys, [f"--unit={unit}"])  # reaches the validator, not argparse
    assert code == 2 and captured.out == "" and handler.requests == []


def test_dry_run_prints_the_alert_and_sends_nothing(monkeypatch, capsys, wire):
    handler = wire()
    code, captured = _run(monkeypatch, capsys, ["--unit", "cre-data-age-daily.service", "--dry-run"])
    assert code == 0 and handler.requests == []
    assert "Freshness unknown" in json.loads(captured.out)["text"]


def test_age_warning_reports_current_cloud_gaps_without_claiming_a_run_failure(monkeypatch):
    import cre_data_age_check as age

    unit = "cre-data-age-daily.service"
    for key, value in {"UNIT": unit, "SERVICE_RESULT": "exit-code", "EXIT_CODE": "exited", "EXIT_STATUS": "1"}.items():
        monkeypatch.setenv("MONITOR_" + key, value)
    monkeypatch.setattr(age.cre_series_launcher, "cloud_eligible_source_keys",
                        lambda: ("berger-commercial", "svn", "srs"))
    rows = [
        {"source": "berger-commercial", "state": "missing"},
        {"source": "svn", "state": "stale", "ageHours": 40.5},
        {"source": "srs", "state": "fresh"},
    ]
    monkeypatch.setattr(age, "evaluate", lambda *a, **kw: {"sources": rows, "manifestsUnreadable": 0})
    result = notify.message(unit)["text"]
    assert "1 of 3" in result and "36h" in result
    assert "• Berger Commercial  ·  No recent result" in result and "\n• SVN  ·  40.5h" in result
    assert "failed" not in result.lower() and "database" in result
    rows[0]["state"] = rows[1]["state"] = "fresh"
    assert "Freshness unknown" in notify.message(unit)["text"]
    monkeypatch.setattr(age, "evaluate", lambda *a, **kw: (_ for _ in ()).throw(OSError("private")))
    assert "private" not in notify.message(unit)["text"]
    monkeypatch.setenv("MONITOR_SERVICE_RESULT", "timeout")
    assert "Freshness unknown" in notify.message(unit)["text"]


def test_message_time_is_utc():
    moment = datetime(2026, 11, 28, 7, 30, 5, 123, tzinfo=timezone.utc)
    assert "Nov 28 07:30 UTC" in notify.message(UNIT, now=moment)["text"]


def test_bot_start_is_one_message_and_never_reads_audit(monkeypatch, capsys, wire):
    handler = wire()
    monkeypatch.setenv("SLACK_BOT_TOKEN", "synthetic")
    calls = []
    monkeypatch.setattr(notify, "send_thread", lambda token, cards: calls.append(cards))
    monkeypatch.setattr(notify, "message", lambda *args, **kwargs: pytest.fail("read evidence"))
    code, _ = _run(monkeypatch, capsys, ["--unit", UNIT, "--starting"])
    assert code == 0 and len(calls) == 1 and len(calls[0]) == 1
    assert "Starting" in calls[0][0]["text"] and not handler.requests


def test_no_fallback_after_bot_error(monkeypatch, capsys, wire):
    handler = wire()
    monkeypatch.setenv("SLACK_BOT_TOKEN", "synthetic")

    def fail(*args):
        raise notify.BotError("unconfirmed")

    monkeypatch.setattr(notify, "send_thread", fail)
    code, captured = _run(monkeypatch, capsys, ["--unit", UNIT])
    assert code == 1 and "unconfirmed" in captured.err and not handler.requests


def test_verified_chart_reaches_only_bot(monkeypatch, capsys, wire):
    handler = wire()
    monkeypatch.setenv("SLACK_BOT_TOKEN", "synthetic")
    cards = [{"text": "Warning and counts", "blocks": []}, {"text": "Details", "blocks": []}]
    png = b"synthetic"
    calls = []

    def report(*args, **kwargs):
        assert kwargs == {"threaded": True, "chart": True}
        return notify.ChartNotification(cards, png)

    monkeypatch.setattr(notify, "message", report)
    monkeypatch.setattr(notify, "send_thread", lambda *a, **kw: calls.append((a, kw)))
    code, _ = _run(monkeypatch, capsys, ["--unit", UNIT])
    assert code == 0 and not handler.requests
    assert calls == [(("synthetic", cards), {"chart_png": png})]


@pytest.mark.parametrize("flag", ["--dry-run", "--thread-preview"])
def test_bot_previews_never_render_or_send(monkeypatch, capsys, wire, flag):
    handler = wire()
    monkeypatch.setenv("SLACK_BOT_TOKEN", "synthetic")

    def report(*args, **kwargs):
        assert kwargs == {"threaded": True, "chart": False}
        return [{"text": "Preview", "blocks": []}]

    monkeypatch.setattr(notify, "message", report)
    monkeypatch.setattr(notify, "send_thread", lambda *a, **kw: pytest.fail("Sent preview"))
    code, captured = _run(monkeypatch, capsys, ["--unit", UNIT, flag])
    assert code == 0 and not handler.requests
    assert json.loads(captured.out)[0]["text"] == "Preview"
