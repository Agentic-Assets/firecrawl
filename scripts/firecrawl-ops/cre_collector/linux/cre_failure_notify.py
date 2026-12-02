#!/usr/bin/env python3
"""Post one Slack alert that a CRE collector systemd unit failed.

systemd starts this through ``cre-notify@<unit>.service`` (an ``OnFailure=``
target rendered by ``install_systemd.py --notify-env-file``). The webhook comes
from ``SLACK_WEBHOOK_URL``, which systemd loads from that unit's
``EnvironmentFile=``. Standard library only.

The alert names the host, the failed unit and the time, and points at the
journal. It never prints or logs the webhook URL, environment values, journal
lines or collector output.

Exit codes: 0 Slack accepted the post (2xx); 1 missing or invalid webhook, or
the post failed; 2 invalid arguments or unit name.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlsplit

# Notifier policy.
WEBHOOK_ENV = "SLACK_WEBHOOK_URL"
WEBHOOK_HOST = "hooks.slack.com"
WEBHOOK_PATH_PREFIX = "/services/"
REQUEST_TIMEOUT_SECONDS = 10
REPLY_READ_LIMIT_BYTES = 64 * 1024
# Plain unit names only (no backslash escapes), so the name is safe to echo into
# the Slack text and the journalctl hint.
UNIT_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_.@-]{0,200}\.(?:service|timer)")
HOSTNAME_PATTERN = re.compile(r"[A-Za-z0-9.-]{1,253}")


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


def _hostname() -> str:
    name = socket.gethostname()
    return name if HOSTNAME_PATTERN.fullmatch(name) else "unknown"


def build_message(unit: str, now: datetime | None = None) -> str:
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    stamp = moment.isoformat().replace("+00:00", "Z")
    return f"CRE listings host {_hostname()}: {unit} failed at {stamp}. Check: journalctl -u {unit}"


def send(webhook: str, text: str) -> int:
    """POST once; return the HTTP status. Raises NotifyError on transport failure."""
    request = urllib.request.Request(
        webhook,
        data=json.dumps({"text": text}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with _build_opener().open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            response.read(REPLY_READ_LIMIT_BYTES)
            return response.status
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code
    except (urllib.error.URLError, OSError, ValueError) as exc:
        # The type name only: some transport errors embed the host or URL.
        raise NotifyError(f"post failed ({type(exc).__name__})") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cre_failure_notify.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("--unit", required=True, help="the failed systemd unit, e.g. cre-series-daily.service")
    parser.add_argument("--dry-run", action="store_true", help="print the alert text; send nothing")
    args = parser.parse_args(argv)
    if not UNIT_PATTERN.fullmatch(args.unit):
        print("cre_failure_notify: --unit is not a plain systemd unit name", file=sys.stderr)
        return 2
    text = build_message(args.unit)
    if args.dry_run:
        print(text)
        return 0
    try:
        status = send(validate_webhook(os.environ.get(WEBHOOK_ENV)), text)
    except NotifyError as exc:
        print(f"cre_failure_notify: {exc}", file=sys.stderr)
        return 1
    if 200 <= status < 300:
        print(f"cre_failure_notify: alert sent for {args.unit}")
        return 0
    print(f"cre_failure_notify: Slack answered HTTP {status}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
