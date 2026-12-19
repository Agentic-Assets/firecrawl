"""Linux CPU guard tolerates a late or slow read; real overload still trips.

The Linux percentage is a delta of cumulative kernel tick counters, so a
sample taken after a stall still averages the whole gap. Stale telemetry on its
own is therefore never a reason to stop a run (the 2026-12-19 exit 75 trips).
"""
import json

import cre_checkpoint_refresh as refresh
import pytest


@pytest.fixture(autouse=True)
def clear_trip(monkeypatch):
    """A sustained-load trip signals the coordinator; capture it, never send it."""
    refresh._clear_cpu_guard_trip()
    signals = []
    monkeypatch.setattr(refresh.os, "kill", lambda *args: signals.append(args))
    yield signals
    refresh._clear_cpu_guard_trip()


@pytest.fixture
def setup_guard(tmp_path, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(refresh.sys, "platform", "linux")
    monkeypatch.setattr(refresh.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(refresh.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    sampler = refresh.LinuxCpuSampler(read_ticks=lambda: (1, 2, 3, 4))
    sampler.previous = (1, 2, 3, 4)
    value = [20.0]
    monkeypatch.setattr(refresh, "linux_cpu_percent", lambda *_: value[0])
    guard = refresh.HostCpuGuard(log_path=tmp_path / "cpu.jsonl", sampler=sampler)
    guard.value = value
    return guard, now, monkeypatch


def _states(guard):
    return [json.loads(line)["state"] for line in guard.log_path.read_text().splitlines()]


def test_late_sample_is_accepted_and_recorded(setup_guard):
    guard, now, _ = setup_guard
    guard.sample_once()
    now[0] = 7.9
    assert guard.sample_once() == 20.0
    assert _states(guard) == ["ok", "gap_tolerated", "ok"]
    assert guard.previous_observed == pytest.approx(7.9)
    assert guard.high_since is None


def test_repeated_and_back_to_back_gaps_never_stop_the_run(setup_guard):
    """The old one-recovery-per-60-seconds budget is gone."""
    guard, now, _ = setup_guard
    guard.sample_once()
    for _ in range(10):
        now[0] += 9.0  # longer than the previous 8 second cap, back to back
        guard.sample_once()
    assert _states(guard).count("gap_tolerated") == 10


def test_gap_after_a_high_sample_is_tolerated_and_counts_toward_sustain(setup_guard):
    guard, now, _ = setup_guard
    guard.value[0] = 99.0
    guard.sample_once()
    assert guard.high_since == 0.0
    now[0] = 10.0
    guard.sample_once()  # still high, 10 s into the window: no trip yet
    assert refresh._peek_cpu_guard_trip() is None
    now[0] = 70.0  # a 60 s stall while the host stayed saturated
    guard.sample_once()
    trip = refresh._peek_cpu_guard_trip()
    assert trip is not None and "remained at or above" in trip


def test_gap_beyond_the_cap_fails_closed_and_names_the_rule(setup_guard):
    guard, now, _ = setup_guard
    guard.sample_once()
    now[0] = refresh.CPU_GAP_TOLERANCE_SECONDS + 1
    with pytest.raises(refresh.CpuTelemetryError) as raised:
        guard.sample_once()
    message = str(raised.value)
    assert message.startswith("host CPU observation time stale")
    assert "refused_by=gap_over_cap" in message


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0, 100.5, True])
def test_invalid_sample_after_gap_fails_closed(setup_guard, bad):
    guard, now, _ = setup_guard
    guard.sample_once()
    guard.value[0] = bad
    now[0] = 9.0
    with pytest.raises(refresh.CpuTelemetryError):
        guard.sample_once()


def test_darwin_keeps_the_strict_stale_rule(setup_guard):
    guard, now, monkeypatch = setup_guard
    guard.sample_once()
    monkeypatch.setattr(refresh.sys, "platform", "darwin")
    now[0] = 7.9
    with pytest.raises(refresh.CpuTelemetryError, match="stale") as raised:
        guard.sample_once()
    assert "non_linux_sampler" in str(raised.value)


def test_unknown_sampler_keeps_the_strict_stale_rule(tmp_path, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(refresh.sys, "platform", "linux")
    monkeypatch.setattr(refresh.time, "monotonic", lambda: now[0])
    guard = refresh.HostCpuGuard(log_path=tmp_path / "cpu.jsonl", sampler=lambda: 20.0)
    guard.sample_once()
    now[0] = 7.9
    with pytest.raises(refresh.CpuTelemetryError, match="non_linux_sampler"):
        guard.sample_once()


def test_gap_record_evidence_failure_still_stops(setup_guard, monkeypatch):
    guard, now, _ = setup_guard
    guard.sample_once()
    now[0] = 7.9
    monkeypatch.setattr(guard, "_write_record", lambda **_: (_ for _ in ()).throw(refresh.CpuEvidenceError("unavailable")))
    with pytest.raises(refresh.CpuEvidenceError):
        guard.sample_once()


def test_tolerated_gap_never_feeds_extra_collection_slots(setup_guard):
    guard, now, _ = setup_guard
    guard.sample_once()
    assert guard.dispatch_cpu == (0.0, 20.0)
    now[0] = 9.0
    guard.sample_once()
    assert guard.dispatch_cpu is None
    now[0] = 10.0
    guard.sample_once()
    assert guard.dispatch_cpu == (10.0, 20.0)


def _stall_reads(guard, now, delays):
    delays = iter(delays)

    def read_ticks():
        now[0] += next(delays)
        return (1, 2, 3, 4)

    guard.sampler.read_ticks = read_ticks


def test_stalled_linux_read_is_tolerated_every_time(setup_guard):
    guard, now, _ = setup_guard
    guard.sample_once()
    for _ in range(3):
        now[0] += 2.0
        _stall_reads(guard, now, [1.5])
        assert guard.sample_once() == 20.0
    records = [json.loads(line) for line in guard.log_path.read_text().splitlines()]
    tolerated = [r for r in records if r["state"] == "gap_tolerated"]
    assert len(tolerated) == 3
    assert tolerated[0]["reason"].startswith("stale read 1.500s")


def test_stalled_read_beyond_the_cap_reports_read_seconds(setup_guard):
    guard, now, _ = setup_guard
    guard.sample_once()
    _stall_reads(guard, now, [refresh.CPU_GAP_TOLERANCE_SECONDS + 5])
    with pytest.raises(refresh.CpuTelemetryError) as raised:
        guard.sample_once()
    message = str(raised.value)
    assert message.startswith("host CPU read time stale")
    assert "gap_over_cap" in message


def test_refusal_message_survives_absurd_sample_and_names_rules(setup_guard):
    """Building the diagnostic must never raise something other than the trip."""
    guard, now, monkeypatch = setup_guard
    guard.sample_once()
    monkeypatch.setattr(refresh.sys, "platform", "darwin")
    monkeypatch.setattr(refresh, "linux_cpu_percent", lambda *_: 10**400)
    now[0] = 5.0
    with pytest.raises(refresh.CpuTelemetryError) as raised:
        guard.sample_once()
    message = str(raised.value)
    assert "non_linux_sampler" in message
    assert "invalid_sample" in message


def test_stalls_do_not_trip_but_sustained_saturation_does(setup_guard, monkeypatch):
    """Real-world mix: a stall alone never trips, saturation afterwards still does."""
    guard, now, _ = setup_guard
    guard.sample_once()
    now[0] += 20.0
    guard.sample_once()
    assert refresh._peek_cpu_guard_trip() is None
    guard.value[0] = 95.0
    for _ in range(40):
        now[0] += 2.0
        guard.sample_once()
        if refresh._peek_cpu_guard_trip() is not None:
            break
    assert "remained at or above" in refresh._peek_cpu_guard_trip()


def test_real_watchdog_thread_rides_out_slow_reads_without_tripping(tmp_path, monkeypatch, clear_trip):
    """A starved guard thread (slow tick reads every cycle) must keep running."""
    import time as real_time

    monkeypatch.setattr(refresh.sys, "platform", "linux")
    monkeypatch.setattr(refresh, "linux_cpu_percent", lambda *_: 20.0)

    def slow_read():
        real_time.sleep(0.04)  # well over the 1.5 * sample_seconds budget
        return (1, 2, 3, 4)

    sampler = refresh.LinuxCpuSampler(read_ticks=slow_read)
    sampler.previous = (1, 2, 3, 4)
    guard = refresh.HostCpuGuard(
        log_path=tmp_path / "cpu.jsonl", sampler=sampler, sample_seconds=0.01,
        sustain_seconds=30.0, coordinator_pid=4321)
    # Admission takes its first sample like the real run does.
    guard.previous_observed = None
    guard.start()
    real_time.sleep(0.4)
    still_running = guard.thread.is_alive()
    guard.stop()
    assert still_running
    assert refresh._peek_cpu_guard_trip() is None
    assert clear_trip == []
    states = {json.loads(line)["state"] for line in guard.log_path.read_text().splitlines()}
    assert "gap_tolerated" in states and "tripped" not in states


def _records(guard):
    return [json.loads(line) for line in guard.log_path.read_text().splitlines()]


def test_spike_that_clears_inside_the_window_is_logged_for_look_back(setup_guard):
    guard, now, _ = setup_guard
    guard.sample_once()
    guard.value[0] = 97.0
    for t in (2.0, 4.0, 6.0):
        now[0] = t
        guard.sample_once()
    guard.value[0] = 30.0
    now[0] = 8.0
    guard.sample_once()
    assert refresh._peek_cpu_guard_trip() is None
    cleared = [r for r in _records(guard) if r["state"] == "high_cleared"]
    assert len(cleared) == 1
    assert "high for 6.0s, peak 97.0%" in cleared[0]["reason"]


def test_stop_writes_one_run_summary(setup_guard):
    guard, now, _ = setup_guard
    guard.sample_once()
    guard.value[0] = 97.0
    now[0] = 2.0
    guard.sample_once()
    guard.value[0] = 20.0
    now[0] = 14.0  # tolerated gap, and the spike clears
    guard.sample_once()
    guard.stop()
    guard.stop()
    summaries = [r for r in _records(guard) if r["state"] == "summary"]
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary["samples"] == 3
    assert summary["peak_host_cpu_percent"] == 97.0
    assert summary["high_episodes"] == 1
    assert summary["longest_high_seconds"] == 12.0
    assert summary["gap_tolerated_count"] == 1
    assert summary["max_gap_seconds"] == 12.0


def test_summary_failure_never_breaks_shutdown(setup_guard, monkeypatch):
    guard, _, _ = setup_guard
    guard.sample_once()
    monkeypatch.setattr(guard, "_write_record", lambda **_: (_ for _ in ()).throw(refresh.CpuEvidenceError("unavailable")))
    guard.stop()


def test_production_ceiling_is_95_percent_for_a_minute():
    assert refresh.DEFAULT_MAX_HOST_CPU_PERCENT == 95.0
    assert refresh.DEFAULT_CPU_SUSTAIN_SECONDS == 60.0


def test_a_ninety_four_percent_minute_does_not_stop_the_run(setup_guard):
    guard, now, _ = setup_guard
    guard.sample_once()
    guard.value[0] = 94.0
    for _ in range(40):
        now[0] += 2.0
        guard.sample_once()
    assert refresh._peek_cpu_guard_trip() is None


def test_ninety_five_percent_for_a_minute_still_stops_the_run(setup_guard):
    guard, now, _ = setup_guard
    guard.sample_once()
    guard.value[0] = 95.0
    for _ in range(40):
        now[0] += 2.0
        guard.sample_once()
        if refresh._peek_cpu_guard_trip() is not None:
            break
    assert now[0] <= 2.0 + 62.0
    assert "remained at or above 95.0% for 60.0 seconds" in refresh._peek_cpu_guard_trip()


def test_raising_the_stop_ceiling_does_not_loosen_extra_slot_admission(tmp_path, monkeypatch):
    monkeypatch.setattr(refresh.sys, "platform", "linux")
    monkeypatch.setattr(refresh, "windows_wsl", lambda: False)
    clock = [1.0]
    monkeypatch.setattr(refresh.time, "monotonic", lambda: clock[0])
    cpu = refresh.HostCpuGuard(tmp_path / "cpu", sampler=lambda: 74.0)
    cpu.dispatch_cpu = (1.0, 74.0)

    class Memory:
        sample_seconds = 2.0
        dispatch_memory = (1.0, 8 * 1024**3)

    assert cpu.max_percent == 95.0
    # 74% is under 95 - 20 but above the fixed 90 - 20 reference: not four slots.
    assert refresh.collection_limit(4, cpu, Memory())() == 3
