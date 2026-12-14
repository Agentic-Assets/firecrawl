"""Post a CRE summary and ordered replies to the designated Slack channel."""

from __future__ import annotations

import http.client
import json
import re
import select
import sys
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from limits_and_budgets import (
    CRE_CHART_INDEX_RETRY_SECONDS,
    CRE_CHART_MAX_PNG_BYTES,
    CRE_CHART_UPLOAD_SECONDS,
    CRE_CHART_UPLOAD_URL_MAX_CHARS,
)

TEAM_ID = "T0AFPVB3HU2"
CHANNEL_ID = "C0C9K5SCWRY"
UPLOAD_HOST = "files.slack.com"
CHART_TITLE = "Verified CRE listing counts by feed"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
FILE_ID = re.compile(r"F[A-Z0-9]{1,31}")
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


class EditLimited(BotError):
    """Let the observer honor Retry-After without sleeping through exit."""

    def __init__(self, delay):
        super().__init__("Slack rate limited progress")
        self.delay = delay


class _InvalidBlocks(BotError):
    """Slack explicitly rejected the message before posting it."""


TRANSPORT_ERRORS = (
    OSError,
    http.client.HTTPException,
    ValueError,
    TypeError,
    RecursionError,
)


def _wait(seconds: int, deadline: float) -> None:
    if time.monotonic() + seconds >= deadline:
        raise BotError("Slack delivery budget exceeded")
    time.sleep(seconds)


def _call(method: str, token: str, payload: dict, deadline: float) -> dict:
    # A fixed HTTPS origin and no redirect handling keep the bearer header local
    # to Slack. Never repeat a POST after an ambiguous transport or API error.
    if method == "files.getUploadURLExternal":
        data = urlencode(payload).encode()
        content_type = "application/x-www-form-urlencoded"
    else:
        data = json.dumps(payload, allow_nan=False).encode()
        content_type = "application/json"
    headers = {"Authorization": "Bearer " + token, "Content-Type": content_type}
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
                if method == "chat.update":
                    delay = (
                        int(retry)
                        if re.fullmatch(r"[0-9]{1,9}", retry)
                        else float("inf")
                    )
                    raise EditLimited(max(1, delay))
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
                    if (
                        method == "chat.postMessage"
                        and code == "invalid_blocks"
                        and result.get("ok") is False
                    ):
                        raise _InvalidBlocks(
                            "Slack chat.postMessage failed (invalid_blocks)"
                        )
                    if not isinstance(code, str) or code not in SAFE_ERRORS:
                        code = "unconfirmed"
                    raise BotError(f"Slack {method} failed ({code})")
                return result
        finally:
            client.close()
        _wait(max(1, int(retry)), deadline)
    raise BotError("Slack rate limited delivery")


def _chart_image(token: str, png: bytes, deadline: float) -> dict:
    if (
        not isinstance(png, bytes)
        or not png.startswith(PNG_SIGNATURE)
        or len(png) > CRE_CHART_MAX_PNG_BYTES
    ):
        raise BotError("Invalid Slack chart")
    ticket = _call(
        "files.getUploadURLExternal",
        token,
        {"filename": "cre-listing-counts.png", "length": len(png)},
        deadline,
    )
    url, file_id = ticket.get("upload_url"), ticket.get("file_id")
    if (
        not isinstance(file_id, str)
        or not FILE_ID.fullmatch(file_id)
        or not isinstance(url, str)
        or not 0 < len(url) <= CRE_CHART_UPLOAD_URL_MAX_CHARS
        or any(not 33 <= ord(char) <= 126 for char in url)
    ):
        raise BotError("Invalid Slack upload ticket")
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != UPLOAD_HOST
        or not parts.path.startswith("/")
        or parts.path.startswith("//")
        or "\\" in url
        or "#" in url
    ):
        raise BotError("Invalid Slack upload URL")
    target = parts.path + ("?" + parts.query if parts.query else "")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BotError("Slack chart upload budget exceeded")
    client = http.client.HTTPSConnection(
        UPLOAD_HOST, timeout=min(remaining, REQUEST_SECONDS)
    )
    try:
        # The upload URL is opaque. Send only raw PNG bytes, with no bearer or redirects.
        client.request(
            "POST", target, png, {"Content-Type": "application/octet-stream"}
        )
        if client.getresponse().status != 200:
            raise BotError("Slack chart upload failed")
    finally:
        client.close()

    # Without a channel_id, this completion cannot publish a separate message.
    completed = _call(
        "files.completeUploadExternal",
        token,
        {"files": [{"id": file_id, "title": CHART_TITLE}]},
        deadline,
    ).get("files")
    if (
        not isinstance(completed, list)
        or len(completed) != 1
        or not isinstance(completed[0], dict)
        or completed[0].get("id") != file_id
    ):
        raise BotError("Slack chart completion did not match")
    return {
        "type": "image",
        "slack_file": {"id": file_id},
        "alt_text": (
            "Verified listings by brokerage feed, split into sale only, lease only, "
            "both, and unknown. Per-feed counts and coverage are in the thread."
        ),
    }


def _post_chart_parent(
    token: str, body: dict, text_blocks: list, deadline: float
) -> dict:
    attempt_deadline = deadline
    for delay in (0, *CRE_CHART_INDEX_RETRY_SECONDS):
        if delay:
            # Leave one request window for text if indexing continues to lag.
            attempt_deadline = deadline - REQUEST_SECONDS
            if time.monotonic() + delay + REQUEST_SECONDS >= attempt_deadline:
                break
            _wait(delay, attempt_deadline)
        try:
            return _call("chat.postMessage", token, body, attempt_deadline)
        except _InvalidBlocks:
            # Slack explicitly refused this parent. The private file can take
            # time to become available to Block Kit. Reuse the same image ID.
            continue
    return _call("chat.postMessage", token, {**body, "blocks": text_blocks}, deadline)


def send_thread(
    token: str,
    cards: list[dict],
    *,
    chart_png: bytes | None = None,
    start_pidfd: int | None = None,
) -> str:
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
        # Authentication can outlast a failed startup. Suppress obsolete starts.
        if start_pidfd is not None and select.select([start_pidfd], [], [], 0)[0]:
            return ""
        image = None
        if chart_png is not None:
            try:
                image = _chart_image(
                    token,
                    chart_png,
                    min(deadline, time.monotonic() + CRE_CHART_UPLOAD_SECONDS),
                )
            except (BotError, *TRANSPORT_ERRORS):
                # Private upload failures cannot create a visible parent.
                pass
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
            if not index and image is not None:
                # Keep the visible summary and warnings ahead of the image.
                body["blocks"] = [*card["blocks"][:-1], image, *card["blocks"][-1:]]
                posted = _post_chart_parent(token, body, card["blocks"], deadline)
            else:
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
    except (BotError, *TRANSPORT_ERRORS) as exc:
        detail = str(exc) if isinstance(exc, BotError) else "Slack delivery unconfirmed"
        if parent:
            detail = f"Parent {parent} accepted, reply {index} unconfirmed. {detail}"
        raise BotError(detail) from None


def update_start(token: str, parent: str, card: dict) -> None:
    """Edit only the timestamp acknowledged by send_thread in this process."""
    body = {
        "channel": CHANNEL_ID,
        "ts": parent,
        "text": card["text"],
        "blocks": card["blocks"],
    }
    try:
        result = _call("chat.update", token, body, time.monotonic() + REQUEST_SECONDS)
    except TRANSPORT_ERRORS:
        raise BotError("Slack progress delivery unconfirmed") from None
    if result.get("channel") != CHANNEL_ID or result.get("ts") != parent:
        raise BotError("Slack edit acknowledgment did not match")
