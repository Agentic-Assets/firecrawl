"""Offline checks for the Slack chart's evidence projection and actual renderer."""

import shutil
from xml.etree import ElementTree

import pytest
from cre_source_policy import load_source_policy
from linux import cre_run_chart as chart

SVG = "{http://www.w3.org/2000/svg}"


def test_roster_changes_keep_siblings_and_missing_counts_distinct():
    keys = ("jll", "jll-investor", "colliers", "colliers-main", "cbre", "cbre-dealflow")
    counts = {"jll": (15, 6, 4, 2), "jll-investor": (0, 0, 0, 0)}
    original = chart.build_chart_rows(
        keys,
        counts,
        partial={"jll"},
        held={"cbre"},
        pending={"colliers"},
        failed={"colliers-main"},
        unverified={"cbre-dealflow"},
    )
    assert [(row.state, row.counts) for row in original] == [
        ("Verified", (0, 0, 0, 0)),
        ("Partial", (15, 6, 4, 2)),
        ("Pending", None),
        ("Failed", None),
        ("Unverified", None),
        ("Held", None),
    ]
    updated = chart.build_chart_rows(keys[0:2] + ("new-later-feed",), counts)
    assert [row.name for row in updated] == [
        "JLL Main",
        "JLL Investor",
        "New Later Feed",
    ]
    assert updated[-1].state == "Not selected" and updated[-1].counts is None


def test_chart_rejects_unregistered_overlapping_and_invalid_aggregates():
    for counts, flags in [
        ({"other": (0, 0, 0, 0)}, {}),
        ({"feed": (0, 0, 0, 0)}, {"held": {"feed"}}),
        ({"feed": (True, 0, 0, 0)}, {}),
        ({"feed": (0, 1, -1, 0)}, {}),
        ({}, {"partial": {"feed"}}),
    ]:
        with pytest.raises(chart.ChartError):
            chart.build_chart_rows(("feed",), counts, **flags)


def test_long_labels_are_distinct_and_resist_svg_injection():
    prefix = "an-unusually-long-brokerage-name-with-same-start-for-both-"
    rows = chart.build_chart_rows(
        [prefix + "a", prefix + "b", "cushman-wakefield", "marcus-millichap"], {}
    )
    labels = chart._labels(rows)
    assert len(set(labels)) == len(rows)
    assert chart._labels(rows[::-1]) == labels[::-1]
    assert "Cushman & Wake." in labels and "Marcus & Mill." in labels
    assert labels[0].endswith("(1)") and labels[1].endswith("(2)")
    image, _, _ = chart._svg(rows, 'Name & <image href="file:///etc/passwd">')
    root = ElementTree.fromstring(image)
    assert not root.findall(f".//{SVG}image")
    assert all("href" not in node.attrib for node in root.iter())
    assert any(node.text == "Cushman & Wake." for node in root.iter(f"{SVG}text"))


def test_two_panels_share_scale_and_keep_one_slot_per_feed():
    keys = [f"feed-{i}" for i in range(74)]
    counts = {key: (50_000 - i * 99, i, i, i) for i, key in enumerate(keys)}
    svg, width, height = chart._svg(chart.build_chart_rows(keys, counts))
    root = ElementTree.fromstring(svg)
    text = list(root.iter(f"{SVG}text"))
    assert [node.text for node in text].count("37 Verified") == 2
    assert [node.text for node in text].count("52,000") == 2
    assert [node.text for node in text].count("0") == 2
    assert len([node for node in text if node.text.startswith("Feed ")]) == 74
    assert len([node for node in text if node.text.startswith("Sale only ")]) == 1
    assert width * height <= chart.CRE_CHART_MAX_PIXELS


def test_actual_renderer_strips_environment_and_handles_current_registry(monkeypatch):
    if not shutil.which("rsvg-convert"):
        pytest.skip("optional rsvg-convert is unavailable")
    keys = list(load_source_policy())
    counts = {
        key: (22_000 - i * 307, i * 29, i * 13, i) for i, key in enumerate(keys[:-6])
    }
    rows = chart.build_chart_rows(
        keys,
        counts,
        partial=keys[-9:-6],
        pending=keys[-6:-4],
        held=keys[-4:-2],
        failed=keys[-2:-1],
    )
    monkeypatch.setenv("SLACK_BOT_TOKEN", "mock-secret")
    monkeypatch.setenv("POSTGRES_URL", "another-mock-secret")
    run = chart.subprocess.run

    def render(*args, **kwargs):
        assert {"SLACK_BOT_TOKEN", "POSTGRES_URL"}.isdisjoint(kwargs["env"])
        return run(*args, **kwargs)

    monkeypatch.setattr(chart.subprocess, "run", render)
    image = chart.render_png(rows, caption="Synthetic Mac or Linux test")
    assert image.startswith(chart.PNG_SIGNATURE) and b"mock-secret" not in image
    assert len(image) < chart.CRE_CHART_MAX_PNG_BYTES
