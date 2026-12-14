"""Synthetic Slack transport. No real credentials or network calls."""

import http.client
import json
from unittest.mock import Mock

import pytest

from linux import cre_slack_bot as bot

TOKEN = "xoxb-" + "synthetic" * 3
CARDS = [{"text": text, "blocks": []} for text in ("Summary", "Issues", "Details")]
AUTH = {"ok": True, "team_id": bot.TEAM_ID}
POST = {"ok": True, "channel": bot.CHANNEL_ID, "ts": "1700000001.123456"}


@pytest.fixture
def wire(monkeypatch):
    requests = []
    sleeps = []
    responses = []

    def connect(host, timeout):
        assert host == "slack.com" and 0 < timeout <= bot.REQUEST_SECONDS
        connection = Mock()
        requests.append(connection)
        value = responses.pop(0)
        if isinstance(value, Exception):
            connection.getresponse.side_effect = value
        else:
            response = connection.getresponse.return_value
            response.status = value if isinstance(value, int) else 200
            response.getheader.return_value = "3"
            response.read.return_value = (
                value if isinstance(value, bytes) else json.dumps(value).encode()
            )
        return connection

    monkeypatch.setattr(bot.http.client, "HTTPSConnection", connect)
    monkeypatch.setattr(bot.time, "sleep", sleeps.append)
    return requests, sleeps, responses


def test_replies_use_original_parent_and_fixed_channel(wire):
    requests, sleeps, responses = wire
    responses.extend([AUTH, POST, dict(POST, ts="2.000000"), dict(POST, ts="3.000000")])
    cards = [
        dict(card, channel="wrong", thread_ts="wrong", reply_broadcast=True)
        for card in CARDS
    ]
    assert bot.send_thread(TOKEN, cards) == POST["ts"]
    assert sleeps == [1, 1]
    for i, connection in enumerate(requests):
        method, path, data, headers = connection.request.call_args.args
        assert method == "POST"
        assert path == ("/api/chat.postMessage" if i else "/api/auth.test")
        assert headers["Authorization"] == "Bearer " + TOKEN
        connection.close.assert_called_once()
        if not i:
            continue
        body = json.loads(data)
        assert body["channel"] == bot.CHANNEL_ID
        assert body["text"] == CARDS[i - 1]["text"]
        if i == 1:
            assert "thread_ts" not in body
        else:
            assert body["thread_ts"] == POST["ts"] and body["reply_broadcast"] is False


@pytest.mark.parametrize("invalid", [None, "", "xoxp-wrong", TOKEN + "\r\nsecret"])
def test_invalid_token_never_sends(wire, invalid):
    with pytest.raises(bot.BotError):
        bot.send_thread(invalid, CARDS)
    assert not wire[0]


def test_wrong_workspace_stops_before_post(wire):
    requests, _, responses = wire
    responses.append(dict(AUTH, team_id="wrong"))
    with pytest.raises(bot.BotError, match="workspace"):
        bot.send_thread(TOKEN, CARDS)
    assert len(requests) == 1


@pytest.mark.parametrize(
    "failure",
    [
        302,
        500,
        b"bad",
        b"x" * (bot.MAX_RESPONSE_BYTES + 1),
        {"ok": False, "error": TOKEN},
        dict(POST, ts=None),
        dict(POST, channel="wrong"),
        TimeoutError(TOKEN),
        http.client.IncompleteRead(b"abc"),
    ],
    ids=[
        "redirect",
        "http",
        "malformed",
        "oversized",
        "api",
        "timestamp",
        "channel",
        "timeout",
        "incomplete",
    ],
)
def test_unknown_delivery_never_reposts_or_leaks(wire, failure):
    requests, _, responses = wire
    responses.extend([AUTH, failure])
    with pytest.raises(bot.BotError) as caught:
        bot.send_thread(TOKEN, CARDS)
    assert TOKEN not in str(caught.value) and len(requests) == 2


def test_rate_limit_repeats_only_affected_reply_once(wire):
    requests, sleeps, responses = wire
    responses.extend([AUTH, POST, 429, dict(POST, ts="2.000000")])
    assert bot.send_thread(TOKEN, CARDS[:2]) == POST["ts"]
    assert requests[2].request.call_args == requests[3].request.call_args
    assert sleeps == [1, 3]


def test_rate_limit_does_not_exceed_delivery_budget(wire, monkeypatch):
    requests, sleeps, responses = wire
    responses.extend([AUTH, POST, 429])
    monkeypatch.setattr(bot, "DELIVERY_SECONDS", 2)
    with pytest.raises(bot.BotError, match="budget"):
        bot.send_thread(TOKEN, CARDS)
    assert len(requests) == 3 and sleeps == [1]


def test_failed_reply_reports_failure_without_reposting_parent(wire):
    requests, _, responses = wire
    responses.extend([AUTH, POST, {"ok": False, "error": "not_in_channel"}])
    with pytest.raises(
        bot.BotError, match="Parent .* accepted, reply 1 unconfirmed.*not_in_channel"
    ):
        bot.send_thread(TOKEN, CARDS)
    assert len(requests) == 3
