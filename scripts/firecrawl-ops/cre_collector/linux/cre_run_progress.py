"""Follow one Linux launcher from the isolated Slack start service."""

from __future__ import annotations

import os
import re
import select
import subprocess
import sys
import time
from datetime import datetime, timezone

from cre_run_result import _label, payload
from cre_slack_bot import BotError, EditLimited, update_start
from limits_and_budgets import (
    CRE_PROGRESS_BIND_ATTEMPTS,
    CRE_PROGRESS_BIND_DELAY_SECONDS,
    CRE_PROGRESS_CHECKIN_SECONDS,
    CRE_PROGRESS_POLL_SECONDS,
    CRE_PROGRESS_UNIT_QUERY_SECONDS,
    CRE_PROGRESS_VISIBLE_FEEDS,
)

BAR_WIDTH = 24


def _launcher(unit):
    # The notifier has its own INVOCATION_ID. Ask systemd about the producer
    # instead, without passing the notifier's private environment to a child.
    result = subprocess.run(
        ["/usr/bin/systemctl", "show", "-p", "InvocationID,MainPID,ActiveState", unit],
        env={"LC_ALL": "C"},
        capture_output=True,
        text=True,
        timeout=CRE_PROGRESS_UNIT_QUERY_SECONDS,
        check=True,
    )
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines())
    key = fields.get("InvocationID", "")
    pid = int(fields.get("MainPID") or 0)
    if (
        fields.get("ActiveState") in {"activating", "active"}
        and re.fullmatch("[a-f0-9]{32}", key)
        and pid > 1
    ):
        return key, pid
    return None


def bind(unit):
    """Pin the launcher before posting. A fast exit or PID reuse cannot rebind."""
    fd = None
    try:
        for _ in range(CRE_PROGRESS_BIND_ATTEMPTS):
            identity = _launcher(unit)
            if identity:
                fd = os.pidfd_open(identity[1])
                if _launcher(unit) == identity:
                    return identity[0], fd
                break
            time.sleep(CRE_PROGRESS_BIND_DELAY_SECONDS)
    except (AttributeError, KeyError, OSError, ValueError, subprocess.SubprocessError):
        pass
    if fd is not None:
        os.close(fd)
    print("CRE progress unavailable for this invocation", file=sys.stderr)
    return None


def card(counts, elapsed, *, ended=False):
    stamp = datetime.now(timezone.utc).strftime("%H:%M UTC")
    context = f"{elapsed // 60} min elapsed  ·  Checked {stamp}"
    if ended:
        return payload(
            "☁️ CRE listings | Run ended",
            ["Check the separate result for verified counts or warnings."],
            context,
        )
    if counts is None:
        return payload(
            "☁️ CRE listings | Run active",
            ["Feed progress unavailable at this check."],
            context,
        )
    total, full, partial, failed, latest, active, awaiting_audit = counts
    done = full + partial + failed + awaiting_audit
    filled = done * BAR_WIDTH // total
    bar = "█" * filled + "░" * (BAR_WIDTH - filled)
    activity = []
    if latest:
        key, limited = latest
        activity.append(
            f"Last verified  ·  {_label(key)}" + (" (partial)" if limited else "")
        )
    for key, stage in active[:CRE_PROGRESS_VISIBLE_FEEDS]:
        activity.append(f"{stage}  ·  {_label(key)}")
    if len(active) > CRE_PROGRESS_VISIBLE_FEEDS:
        activity.append(f"+{len(active) - CRE_PROGRESS_VISIBLE_FEEDS} more active")
    if awaiting_audit:
        progress_text = f"{done} of {total} selected feeds processed"
        status_text = f"{awaiting_audit} checked, awaiting full audit  ·  {failed} failed"
    else:
        progress_text = f"{done} of {total} selected feeds finished"
        status_text = f"{full} complete  ·  {partial} partial  ·  {failed} failed"
    result = payload(
        "☁️ CRE listings | Final checks"
        if done == total
        else "☁️ CRE listings | Running 🔄",
        [
            f"{done * 100 // total}%",
            progress_text,
            status_text,
            *activity,
        ],
        context,
    )
    # Keep decorative characters out of the accessible fallback.
    section = result["blocks"][1]["text"]
    section["text"] = bar + "   " + section["text"]
    return result


def follow(binding, token, parent):
    """Coalesce outcomes. No timer, disk state or polling of Slack or the DB."""
    from cre_progress_evidence import snapshot

    invocation, fd = binding
    poll = select.poll()
    poll.register(fd, select.POLLIN)
    start = last_edit = time.monotonic()
    previous = None
    retry_after = 0
    while True:
        ended = bool(poll.poll(CRE_PROGRESS_POLL_SECONDS * 1000))
        if time.monotonic() < retry_after:
            if ended:
                return
            continue
        counts = None if ended else snapshot(invocation)
        now = time.monotonic()
        if (
            not ended
            and counts == previous
            and now - last_edit < CRE_PROGRESS_CHECKIN_SECONDS
        ):
            continue
        ended = ended or bool(poll.poll(0))
        try:
            update_start(token, parent, card(counts, int(now - start), ended=ended))
        except EditLimited as exc:
            retry_after = time.monotonic() + exc.delay
            print("CRE progress paused by Slack", file=sys.stderr)
        except BotError as exc:
            print(f"CRE progress edit skipped: {exc}", file=sys.stderr)
        else:
            previous = counts
            last_edit = now
        if ended:
            return
