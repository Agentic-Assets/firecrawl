#!/usr/bin/env python3
"""Send CRE Slack notifications from the isolated Linux notifier.

systemd supplies the triggering unit and invocation. For supervised reviews,
--audit selects a specific private launcher record. Never relay raw output.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from cre_run_result import AUDIT_NAME, ChartNotification, message, start_message
from cre_slack_bot import BotError, send_thread

# Notifier policy.
WEBHOOK_ENV = "SLACK_WEBHOOK_URL"
WEBHOOK_HOST = "hooks.slack.com"
WEBHOOK_PATH_PREFIX = "/services/"
REQUEST_TIMEOUT_SECONDS = 10
REPLY_READ_LIMIT_BYTES = 64 * 1024
# Plain unit names only (no backslash escapes), so the name is safe to echo into
# the Slack text and the journalctl hint.
UNIT_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_.@-]{0,200}\.(?:service|timer)")


class NotifyError(Exception):
    """A failure whose message is safe to print: it never holds the URL."""


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # the 3xx then surfaces as an HTTPError


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_RefuseRedirects())


def validate_webhook(value: str | None) -> str:
    if not value:
        raise NotifyError(f"{WEBHOOK_ENV} is not set")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise NotifyError(f"{WEBHOOK_ENV} is not a valid Slack webhook URL")
    try:
        parts = urlsplit(value)
    except ValueError:
        raise NotifyError(f"{WEBHOOK_ENV} is not a valid Slack webhook URL") from None
    if (
        parts.scheme != "https"
        or parts.netloc != WEBHOOK_HOST  # exact: no userinfo, port or lookalike suffix
        or not parts.path.startswith(WEBHOOK_PATH_PREFIX)
        or len(parts.path) <= len(WEBHOOK_PATH_PREFIX)
        or parts.query
        or parts.fragment
    ):
        raise NotifyError(f"{WEBHOOK_ENV} is not a valid Slack webhook URL")
    return value


def send(webhook: str, payload: dict) -> int:
    """POST once; return the HTTP status. Raises NotifyError on transport failure."""
    request = urllib.request.Request(
        webhook,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with _build_opener().open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read(REPLY_READ_LIMIT_BYTES)
            if response.status == 200 and body.strip() != b"ok":
                raise NotifyError("Slack did not acknowledge the message")
            return response.status
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code
    except (urllib.error.URLError, OSError, ValueError) as exc:
        # The type name only: some transport errors embed the host or URL.
        raise NotifyError(f"post failed ({type(exc).__name__})") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="cre_failure_notify.py", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument(
        "--unit",
        required=True,
        help="the monitored systemd unit, e.g. cre-series-daily.service",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the alert text; send nothing"
    )
    parser.add_argument(
        "--audit", help="exact launcher audit filename for a supervised run"
    )
    parser.add_argument(
        "--thread-preview", action="store_true", help="preview all replies offline"
    )
    parser.add_argument(
        "--starting", action="store_true", help="announce startup checks"
    )
    parser.add_argument(
        "--follow", action="store_true", help="update a bot start message until launcher exit"
    )
    args = parser.parse_args(argv)
    if args.follow and not (args.starting and args.unit.endswith(".service")):
        return 2
    if not UNIT_PATTERN.fullmatch(args.unit):
        print(
            "cre_failure_notify: --unit is not a plain systemd unit name",
            file=sys.stderr,
        )
        return 2
    if args.audit is not None and not AUDIT_NAME.fullmatch(args.audit):
        print("cre_failure_notify: expected an audit filename", file=sys.stderr)
        return 2
    use_bot = "SLACK_BOT_TOKEN" in os.environ
    if args.starting and (args.audit or not args.unit.startswith("cre-series-")):
        return 2
    chart = use_bot and not (args.dry_run or args.thread_preview)
    payload = (
        start_message(args.unit)
        if args.starting
        else message(
            args.unit, args.audit, threaded=use_bot or args.thread_preview, chart=chart
        )
    )
    if args.dry_run or args.thread_preview:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    binding = None
    if args.follow and use_bot:
        import cre_run_progress

        binding = cre_run_progress.bind(args.unit)
        if binding is None:
            # The producer can finish before systemd starts its observer.
            return 0
    try:
        if use_bot:
            token = os.environ["SLACK_BOT_TOKEN"]
            if binding:
                cards = [payload]
                receipt = send_thread(token, cards, start_pidfd=binding[1])
                if not receipt:
                    return 0
            elif isinstance(payload, ChartNotification):
                cards = payload.cards
                receipt = send_thread(token, cards, chart_png=payload.png)
            else:
                cards = payload if isinstance(payload, list) else [payload]
                receipt = send_thread(token, cards)
            print(
                f"cre_failure_notify: Slack accepted {len(cards)} messages for {args.unit} ({receipt})"
            )
            if binding:
                cre_run_progress.follow(binding, token, receipt)
            return 0
        status = send(validate_webhook(os.environ.get(WEBHOOK_ENV)), payload)
    except (BotError, NotifyError) as exc:
        print(f"cre_failure_notify: {exc}", file=sys.stderr)
        return 1
    finally:
        if binding:
            os.close(binding[1])
    if status == 200:
        print(f"cre_failure_notify: Slack accepted result for {args.unit}")
        return 0
    print(f"cre_failure_notify: Slack answered HTTP {status}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
