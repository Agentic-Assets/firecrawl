"""Synthetic Slack transport. No real credentials or network calls."""

import http.client
import json
from unittest.mock import Mock
from urllib.parse import parse_qs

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
        assert (
            host in {"slack.com", "files.slack.com"}
            and 0 < timeout <= bot.REQUEST_SECONDS
        )
        connection = Mock()
        connection.hostname = host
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


IMAGE = bot.PNG_SIGNATURE + b"synthetic"
FILE_ID = "FTEST1234"
TICKET = {
    "ok": True,
    "file_id": FILE_ID,
    "upload_url": "https://files.slack.com/upload/v1/token-example?part=xyz",
}
COMPLETE = {"ok": True, "files": [{"id": FILE_ID}]}


def test_chart_is_completed_privately_then_attached_to_regular_parent(wire):
    requests, _, responses = wire
    responses.extend([AUTH, TICKET, 200, COMPLETE, POST, dict(POST, ts="2.000000")])
    assert bot.send_thread(TOKEN, CARDS[:2], chart_png=IMAGE) == POST["ts"]
    assert [item.hostname for item in requests] == [
        "slack.com",
        "slack.com",
        "files.slack.com",
        "slack.com",
        "slack.com",
        "slack.com",
    ]
    assert [item.request.call_args.args[1] for item in requests] == [
        "/api/auth.test",
        "/api/files.getUploadURLExternal",
        "/upload/v1/token-example?part=xyz",
        "/api/files.completeUploadExternal",
        "/api/chat.postMessage",
        "/api/chat.postMessage",
    ]
    _, _, form, ticket_headers = requests[1].request.call_args.args
    assert parse_qs(form.decode()) == {
        "filename": ["cre-listing-counts.png"],
        "length": [str(len(IMAGE))],
    }
    assert ticket_headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert requests[2].request.call_args.args[2:] == (
        IMAGE,
        {"Content-Type": "application/octet-stream"},
    )
    complete = json.loads(requests[3].request.call_args.args[2])
    assert complete == {"files": [{"id": FILE_ID, "title": bot.CHART_TITLE}]}
    parent, reply = (
        json.loads(request.request.call_args.args[2]) for request in requests[-2:]
    )
    [image] = parent["blocks"]
    assert image["type"] == "image" and image["slack_file"] == {"id": FILE_ID}
    assert image["alt_text"] and parent["text"] == CARDS[0]["text"]
    assert reply["thread_ts"] == POST["ts"]
    assert not CARDS[0]["blocks"]


@pytest.mark.parametrize(
    "url",
    [
        "http://files.slack.com/upload",
        "https://files.slack.com:443/upload",
        "https://files.slack.com.evil.test/upload",
        "https://other.test@files.slack.com/upload",
        "https://files.slack.com//other.test/upload",
        "https://files.slack.com/upload#fragment",
        "https://files.slack.com/upload\n",
    ],
)
def test_untrusted_upload_location_falls_back_without_transmitting_image(wire, url):
    requests, _, responses = wire
    responses.extend([AUTH, dict(TICKET, upload_url=url), POST])
    assert bot.send_thread(TOKEN, CARDS[:1], chart_png=IMAGE) == POST["ts"]
    assert all(item.hostname == "slack.com" for item in requests)
    assert json.loads(requests[-1].request.call_args.args[2])["blocks"] == []


@pytest.mark.parametrize(
    "upload_responses",
    [
        [302],
        [TimeoutError("private upload URL")],
        [200, {"ok": True, "files": [{"id": "FWRONG"}]}],
    ],
)
def test_upload_refusal_or_ambiguity_only_sends_one_text_parent(wire, upload_responses):
    requests, _, responses = wire
    responses.extend([AUTH, TICKET, *upload_responses, POST])
    assert bot.send_thread(TOKEN, CARDS[:1], chart_png=IMAGE) == POST["ts"]
    assert [r.hostname for r in requests].count("files.slack.com") == 1
    messages = [
        r for r in requests if r.request.call_args.args[1] == "/api/chat.postMessage"
    ]
    assert [json.loads(r.request.call_args.args[2])["blocks"] for r in messages] == [[]]


INVALID_BLOCKS = {"ok": False, "error": "invalid_blocks"}


@pytest.mark.parametrize("definite_rejections", [1, 2])
def test_chart_parent_reuses_upload_after_indexing_delay_and_posts_reply(
    wire, definite_rejections
):
    requests, sleeps, responses = wire
    responses.extend(
        [
            AUTH,
            TICKET,
            200,
            COMPLETE,
            *[INVALID_BLOCKS] * definite_rejections,
            POST,
            dict(POST, ts="2.000000"),
        ]
    )
    assert bot.send_thread(TOKEN, CARDS[:2], chart_png=IMAGE) == POST["ts"]
    assert sleeps == [*[2, 4][:definite_rejections], 1]
    assert len(requests) == 6 + definite_rejections
    assert all(
        request.request.call_args == requests[4].request.call_args
        for request in requests[5:-1]
    )
    parent = json.loads(requests[-2].request.call_args.args[2])
    assert parent["blocks"][0]["slack_file"] == {"id": FILE_ID}
    assert json.loads(requests[-1].request.call_args.args[2])["thread_ts"] == POST["ts"]


def test_persistent_invalid_image_block_sends_one_text_parent(wire):
    requests, sleeps, responses = wire
    responses.extend([AUTH, TICKET, 200, COMPLETE, *[INVALID_BLOCKS] * 3, POST])
    assert bot.send_thread(TOKEN, CARDS[:1], chart_png=IMAGE) == POST["ts"]
    assert sleeps == [2, 4]
    assert len(requests) == 8
    assert requests[4].request.call_args == requests[5].request.call_args
    assert requests[4].request.call_args == requests[6].request.call_args
    blocked, fallback = (json.loads(r.request.call_args.args[2]) for r in requests[-2:])
    assert blocked["blocks"][0]["slack_file"] == {"id": FILE_ID}
    assert fallback["blocks"] == CARDS[0]["blocks"]
    assert blocked["channel"] == fallback["channel"] == bot.CHANNEL_ID


def test_indexing_retry_preserves_time_for_text_parent(wire, monkeypatch):
    requests, sleeps, responses = wire
    responses.extend([AUTH, TICKET, 200, COMPLETE, INVALID_BLOCKS, POST])
    monkeypatch.setattr(bot, "DELIVERY_SECONDS", 17)
    assert bot.send_thread(TOKEN, CARDS[:1], chart_png=IMAGE) == POST["ts"]
    assert not sleeps and len(requests) == 6
    assert json.loads(requests[-1].request.call_args.args[2])["blocks"] == []


@pytest.mark.parametrize(
    "result",
    [
        TimeoutError("private"),
        {"ok": False, "error": "internal_error"},
        {"error": "invalid_blocks"},
    ],
)
@pytest.mark.parametrize("definite_rejections", [0, 1])
def test_ambiguous_image_parent_has_no_text_repost(wire, result, definite_rejections):
    requests, sleeps, responses = wire
    responses.extend(
        [AUTH, TICKET, 200, COMPLETE, *[INVALID_BLOCKS] * definite_rejections, result]
    )
    with pytest.raises(bot.BotError):
        bot.send_thread(TOKEN, CARDS, chart_png=IMAGE)
    assert sleeps == [2] * definite_rejections
    assert len(requests) == 5 + definite_rejections
    assert requests[-1].request.call_args.args[1] == "/api/chat.postMessage"


@pytest.mark.parametrize(
    "reply",
    [POST, dict(POST, ts="2.000000"), dict(POST, channel="wrong"), TimeoutError(TOKEN)],
)
def test_update_can_only_edit_acknowledged_start(wire, reply):
    requests, _, responses = wire
    responses.append(reply)
    card = dict(CARDS[0], channel="wrong", ts="wrong")
    if reply == POST:
        bot.update_start(TOKEN, POST["ts"], card)
    else:
        with pytest.raises(bot.BotError) as caught:
            bot.update_start(TOKEN, POST["ts"], card)
        assert TOKEN not in str(caught.value)
    [request] = requests
    _, path, data, _ = request.request.call_args.args
    assert path == "/api/chat.update"
    assert json.loads(data) == dict(CARDS[0], channel=bot.CHANNEL_ID, ts=POST["ts"])


def test_launcher_ending_during_auth_suppresses_stale_start(wire, monkeypatch):
    requests, _, responses = wire
    responses.append(AUTH)
    monkeypatch.setattr(bot.select, "select", lambda *_: ([9], [], []))
    assert bot.send_thread(TOKEN, CARDS[:1], start_pidfd=9) == ""
    assert len(requests) == 1


def test_progress_rate_limit_returns_to_observer_without_retry(wire):
    requests, sleeps, responses = wire
    responses.append(429)
    with pytest.raises(bot.EditLimited) as caught:
        bot.update_start(TOKEN, POST["ts"], CARDS[0])
    assert caught.value.delay == 3 and not sleeps and len(requests) == 1
