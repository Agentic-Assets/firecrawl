"""Brokerage notes must add evidence without copying free text into Slack."""

import pytest

from linux.cre_run_notes import broker_note, performance_lines


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"verified_listings": 0, "held_count": 0}, ""),
        (
            {
                "source_key": "foundry-commercial",
                "held_count": 5,
                "database_held_count": 3,
            },
            "5 held for review, including 3 held in database checks",
        ),
        (
            {"source_key": "foundry-commercial", "added_count": 1200, "topped_up_count": 0},
            "1,200 added, 0 topped up",
        ),
        ({"verified_inventory_only": 1240}, "1,240 indexed without detail refresh"),
        (
            {"measurement": "existing_parents_fields_filled"},
            "existing listings updated only",
        ),
        ({"baseline_hold_retained": True}, "baseline still on hold"),
        (
            {"terminal_stop": "worker_failed", "held_count": 2},
            "later batch failed, 2 held for review",
        ),
        ({"terminal_stop": "source_stopped"}, "detail collection stopped"),
        ({"whole_lease_coverage": "unknown"}, "lease coverage unconfirmed"),
        ({"buildout_pending": 2}, "2 pending on Buildout"),
        (
            {"source_key": "avison-young", "held_count": 3, "database_held_count": 2},
            "3 source observations held, 2 held in database checks",
        ),
        (
            {
                "source_key": "colliers-main",
                "held_count": 9,
                "unavailable_count": 3,
                "identity_conflict_count": 2,
                "unconfirmed_count": 4,
            },
            "3 unavailable (HTTP 404), 2 held for conflicting property paths, 4 awaiting confirmation",
        ),
        (
            {
                "terminal_stop": "<!channel>",
                "held_count": True,
                "incomplete_count": -1,
                "buildout_pending": "20",
                "visibility_limitation": "private",
            },
            "",
        ),
    ],
)
def test_broker_note(row, expected):
    assert broker_note(row) == expected


def test_performance_labels_only_startup_samples():
    audit = {
        "startupAdmission": {"elapsedMilliseconds": 1234},
        "hostAdmission": {
            "scope": "linux_host_start_time_only",
            "effectiveAvailableGiB": 4.25,
            "availablePhysicalGiB": 10,
            "cpuPercentDiagnostic": 0,
        },
    }
    assert performance_lines(audit) == [
        "Startup checks  ·  1.2s",
        "Memory available at startup  ·  4.25 GiB",
        "Host CPU at startup  ·  0.0%",
    ]


@pytest.mark.parametrize(
    "host",
    [
        None,
        {"effectiveAvailableGiB": 9},
        {
            "scope": "linux_host_start_time_only",
            "effectiveAvailableGiB": float("inf"),
            "cpuPercentDiagnostic": 101,
        },
        {
            "scope": "linux_host_start_time_only",
            "effectiveAvailableGiB": True,
            "cpuPercentDiagnostic": "<!channel>",
        },
    ],
)
def test_unavailable_metrics_are_omitted(host):
    assert (
        performance_lines(
            {"hostAdmission": host, "startupAdmission": {"elapsedMilliseconds": False}}
        )
        == []
    )
