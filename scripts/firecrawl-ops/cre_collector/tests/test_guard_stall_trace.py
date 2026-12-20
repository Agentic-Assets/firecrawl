"""Stall stacks name what the coordinator was doing when a guard tick ran late."""
import time

import cre_checkpoint_refresh as refresh
from checkpoint.guard_stall_trace import StallStackTracer


def test_missed_tick_dumps_every_thread_stack(tmp_path):
    tracer = StallStackTracer(tmp_path / "stacks.txt", stall_seconds=0.1)
    tracer.arm()
    time.sleep(0.5)  # the guard thread never re-arms: a stall
    tracer.close()
    text = (tmp_path / "stacks.txt").read_text()
    assert "most recent call first" in text
    assert "test_missed_tick_dumps_every_thread_stack" in text


def test_healthy_ticks_leave_no_stacks(tmp_path):
    tracer = StallStackTracer(tmp_path / "stacks.txt", stall_seconds=0.3)
    for _ in range(10):
        tracer.arm()
        time.sleep(0.05)
    tracer.close()
    assert (tmp_path / "stacks.txt").read_text() == ""


def test_unwritable_location_never_raises(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    tracer = StallStackTracer(blocker / "stacks.txt", stall_seconds=0.1)
    tracer.arm()
    tracer.close()


def test_watchdog_thread_arms_the_tracer_beside_its_log(tmp_path):
    guard = refresh.HostCpuGuard(
        log_path=tmp_path / "logs" / "cpu.jsonl", sampler=lambda: 20.0,
        sample_seconds=0.01, coordinator_pid=4321)
    guard.start()
    time.sleep(0.2)
    guard.stop()
    assert (tmp_path / "logs" / "guard-stall-stacks.txt").exists()
    assert not guard.thread.is_alive()
