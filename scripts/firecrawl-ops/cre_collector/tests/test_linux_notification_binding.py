"""Qualify only the Linux runner observed at dispatch, including on partial runs."""

import os

import pytest
import test_notification_summary as support

import cre_notification_summary as summary

evidence = support.evidence


@pytest.fixture
def binding(evidence):
    owner = {
        "pid": 42,
        "uid": os.geteuid(),
        "start_ticks": 120,
        "boot_id": "00000000-0000-0000-0000-000000000001",
        "pid_namespace_identity": [4, 4026531836],
    }
    parent = evidence["values"]["parent"]
    parent["latest_invocation_admission"].update(
        windows_admission_unix_ms=None, windows_scope="not_supplied"
    )
    evidence["values"]["control"]["stop_owner"].update(owner)
    evidence["save"]()
    return {
        "windows_admission_ms": None,
        "linux_owner": owner,
        "linux_dispatch_ms": evidence["admission"],
    }


def pipeline(evidence, binding):
    return summary.verified_pipeline_summary(
        evidence["series"], [support.SOURCE, "cbre"], support.SHA, **binding
    )


def test_linux_private_receipts_preserve_verified_peer(evidence, binding):
    support.pipeline_evidence(evidence)
    result = pipeline(evidence, binding)
    assert result["verified"] and not result["complete"]
    assert result["failed_source_keys"] == ["cbre"]
    assert [
        (row["source_key"], row["verified_listings"])
        for row in result["per_source_summaries"]
    ] == [(support.SOURCE, 3)]
    assert "linux_owner" not in result


def test_linux_pipeline_reports_completed_sources_separately(evidence, binding):
    setup = support.pipeline_evidence(evidence)
    support.qualify_pipeline_second_source(evidence, setup)
    result = pipeline(evidence, binding)
    assert result["complete"]
    assert [row["source_key"] for row in result["per_source_summaries"]] == [
        support.SOURCE,
        "cbre",
    ]
    assert "verified_listings" not in result


def test_linux_serial_receipt_still_requires_settlement(evidence, binding):
    assert support.read(evidence, **binding)["verified_listings"] == 3
    evidence["values"]["control"]["local_settlement"] = "unknown"
    evidence["save"]()
    with pytest.raises(summary.SummaryUnavailable):
        support.read(evidence, **binding)


@pytest.mark.parametrize(
    ("key", "other"),
    [
        ("pid", 43),
        ("uid", os.geteuid() + 1),
        ("start_ticks", 121),
        ("boot_id", "00000000-0000-0000-0000-000000000002"),
        ("pid_namespace_identity", [4, 4026531837]),
        ("pid_namespace_identity", [4.0, 4026531836]),
    ],
)
def test_linux_wrong_runner_is_unverified(evidence, binding, key, other):
    support.pipeline_evidence(evidence)
    evidence["values"]["control"]["stop_owner"][key] = other
    evidence["save"]()
    with pytest.raises(summary.SummaryUnavailable):
        pipeline(evidence, binding)


@pytest.mark.parametrize(
    "fault",
    [
        "no_owner",
        "both_missing_ticks",
        "no_dispatch",
        "late",
        "mixed",
        "scope",
        "stamp",
    ],
)
def test_linux_requires_one_complete_dispatch_binding(evidence, binding, fault):
    support.pipeline_evidence(evidence)
    admission = evidence["values"]["parent"]["latest_invocation_admission"]
    if fault == "no_owner":
        del binding["linux_owner"]
    elif fault == "both_missing_ticks":
        del binding["linux_owner"]["start_ticks"]
        del evidence["values"]["control"]["stop_owner"]["start_ticks"]
    elif fault == "no_dispatch":
        del binding["linux_dispatch_ms"]
    elif fault == "late":
        binding["linux_dispatch_ms"] = evidence["admission"] + 1
    elif fault == "mixed":
        binding["windows_admission_ms"] = admission["windows_admission_unix_ms"] = (
            evidence["admission"]
        )
    elif fault == "scope":
        admission["windows_scope"] = "startup_only"
    elif fault == "stamp":
        admission["windows_admission_unix_ms"] = evidence["admission"]
    evidence["save"]()
    with pytest.raises(summary.SummaryUnavailable):
        pipeline(evidence, binding)


def test_linux_trusts_root_only_for_protected_checkout(evidence, binding, monkeypatch):
    support.pipeline_evidence(evidence)
    actual_stat = os.fstat
    checkout = summary.COLLECTOR.stat()
    output = (summary.COLLECTOR / "out").stat()
    # Model non-root service ownership even in a root-run test container.
    uid = os.geteuid() or 501
    monkeypatch.setattr(os, "geteuid", lambda: uid)
    binding["linux_owner"]["uid"] = uid
    evidence["values"]["control"]["stop_owner"]["uid"] = uid
    evidence["save"]()
    protected = {checkout.st_ino}

    def simulated_stat(fd):
        result = actual_stat(fd)
        fields = list(result)
        fields[4] = 0 if result.st_ino in protected else uid
        return os.stat_result(fields)

    monkeypatch.setattr(os, "fstat", simulated_stat)
    assert pipeline(evidence, binding)["verified"]
    protected.add(output.st_ino)
    with pytest.raises(summary.safe.StopRefused):
        pipeline(evidence, binding)
    protected.remove(output.st_ino)
    summary.COLLECTOR.chmod(0o777)
    with pytest.raises(summary.SummaryUnavailable):
        pipeline(evidence, binding)
