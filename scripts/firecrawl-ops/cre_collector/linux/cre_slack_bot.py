"""Post a CRE summary and ordered replies to the designated Slack channel."""

from __future__ import annotations

import http.client
import json
import re
import time

TEAM_ID = "T0AFPVB3HU2"
CHANNEL_ID = "C0C9K5SCWRY"
# Leave room in the 60s notification unit for loading and checking receipts.
DELIVERY_SECONDS = 45
REQUEST_SECONDS = 8
MAX_RESPONSE_BYTES = 256 * 1024
SAFE_ERRORS = {
    "account_inactive",
    "channel_not_found",
    "invalid_auth",
    "invalid_blocks",
    "is_archived",
    "missing_scope",
    "msg_too_long",
    "not_in_channel",
    "thread_not_found",
    "token_revoked",
}


class BotError(Exception):
    """Only safe diagnostics may be shown in the service journal."""


def _wait(seconds: int, deadline: float) -> None:
    if time.monotonic() + seconds >= deadline:
        raise BotError("Slack delivery budget exceeded")
    time.sleep(seconds)


def _call(method: str, token: str, payload: dict, deadline: float) -> dict:
    # A fixed HTTPS origin and no redirect handling keep the bearer header local
    # to Slack. Never repeat a POST after an ambiguous transport or API error.
    data = json.dumps(payload, allow_nan=False).encode()
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BotError("Slack delivery budget exceeded")
        client = http.client.HTTPSConnection(
            "slack.com", timeout=min(remaining, REQUEST_SECONDS)
        )
        try:
            client.request("POST", "/api/" + method, data, headers)
            response = client.getresponse()
            if response.status == 429:
                retry = response.getheader("Retry-After") or ""
                if attempt or not re.fullmatch(r"[0-9]{1,4}", retry):
                    raise BotError("Slack rate limited delivery")
            elif response.status != 200:
                raise BotError(f"Slack HTTP {response.status}")
            else:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise BotError("Slack response too large")
                result = json.loads(raw)
                if not isinstance(result, dict) or result.get("ok") is not True:
                    code = result.get("error") if isinstance(result, dict) else None
                    if not isinstance(code, str) or code not in SAFE_ERRORS:
                        code = "unconfirmed"
                    raise BotError(f"Slack {method} failed ({code})")
                return result
        finally:
            client.close()
        _wait(max(1, int(retry)), deadline)
    raise BotError("Slack rate limited delivery")


def send_thread(token: str, cards: list[dict]) -> str:
    """Return the acknowledged parent timestamp. Never fall back on partial delivery."""
    if not isinstance(token, str) or not re.fullmatch(
        r"xoxb-[A-Za-z0-9_-]{20,512}", token
    ):
        raise BotError("Invalid SLACK_BOT_TOKEN")
    if not cards or any(
        not isinstance(card, dict)
        or not isinstance(card.get("text"), str)
        or not card["text"].strip()
        or not isinstance(card.get("blocks"), list)
        for card in cards
    ):
        raise BotError("Invalid Slack summary")
    deadline = time.monotonic() + DELIVERY_SECONDS
    parent = ""
    index = 0
    try:
        if _call("auth.test", token, {}, deadline).get("team_id") != TEAM_ID:
            raise BotError("Unexpected Slack workspace")
        for index, card in enumerate(cards):
            body = {
                "channel": CHANNEL_ID,
                "text": card["text"],
                "blocks": card["blocks"],
                "unfurl_links": False,
                "unfurl_media": False,
            }
            if parent:
                body.update(thread_ts=parent, reply_broadcast=False)
                _wait(1, deadline)
            posted = _call("chat.postMessage", token, body, deadline)
            ts = posted.get("ts")
            if (
                posted.get("channel") != CHANNEL_ID
                or not isinstance(ts, str)
                or not re.fullmatch(r"[0-9]{1,20}\.[0-9]{6}", ts)
                or ts == parent
            ):
                raise BotError("Slack message acknowledgment did not match")
            if not parent:
                parent = ts
        return parent
    except (
        BotError,
        OSError,
        http.client.HTTPException,
        ValueError,
        TypeError,
        RecursionError,
    ) as exc:
        detail = str(exc) if isinstance(exc, BotError) else "Slack delivery unconfirmed"
        if parent:
            detail = f"Parent {parent} accepted, reply {index} unconfirmed. {detail}"
        raise BotError(detail) from None
