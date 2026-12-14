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
    image, _, _ = chart._svg(rows, 'Name & <image href="file:///etc/passwd">')
    root = ElementTree.fromstring(image)
    assert not root.findall(f".//{SVG}image")
    assert all("href" not in node.attrib for node in root.iter())
    assert any(node.text == "Cushman & Wake." for node in root.iter(f"{SVG}text"))


def test_truncated_labels_stay_stable_when_earlier_sibling_is_added():
    prefix = "an-unusually-long-brokerage-name-with-same-start-for-both-"
    original = chart.build_chart_rows([prefix + "b", prefix + "c"], {})
    expanded = chart.build_chart_rows([prefix + "a", prefix + "b", prefix + "c"], {})
    assert chart._labels(original) == chart._labels(expanded)[1:]
    assert chart._labels(original[:1]) == chart._labels(original)[:1]


def test_label_collision_groups_remain_distinct_after_shortening():
    keys = [
        f"aaaaaaaaaaaaa{group}-acquisitions-{office}"
        for group in ("b", "c")
        for office in ("one", "two")
    ]
    rows = chart.build_chart_rows(keys, {keys[0]: (0, 0, 0, 0)}, partial=keys[:1])
    labels = chart._labels(rows)
    assert len({label.rstrip("*").casefold() for label in labels}) == len(keys)
    assert labels[0].endswith("*")
    assert all(
        chart._estimate(label, chart.LABEL_SIZE) <= chart.LABEL_WIDTH
        for label in labels
    )
    svg, _, _ = chart._svg(rows)
    text = [node.text for node in ElementTree.fromstring(svg).iter(f"{SVG}text")]
    assert all(text.count(label) == 1 for label in labels)


def test_labels_stay_readable_with_new_keys_matching_display_names():
    original = chart.build_chart_rows(("jll", "colliers"), {})
    expanded = chart.build_chart_rows(
        ("jll", "jll-main", "jll--main", "colliers", "colliers-sales"), {}
    )
    original_labels = dict(
        zip((row.key for row in original), chart._labels(original), strict=True)
    )
    expanded_labels = dict(
        zip((row.key for row in expanded), chart._labels(expanded), strict=True)
    )
    assert original_labels == {"jll": "JLL Main", "colliers": "Colliers Sales"}
    assert {key: expanded_labels[key] for key in original_labels} == original_labels
    assert len(set(expanded_labels.values())) == len(expanded)


def test_labels_keep_office_names_when_long_labels_share_a_brokerage():
    keys = ("cbre-east-arizona-office", "cbre-east-texas-office")
    rows = chart.build_chart_rows(keys, {})
    arizona, texas = chart._labels(rows)
    assert arizona.startswith("CBRE") and "Arizona" in arizona
    assert texas.startswith("CBRE") and "Texas" in texas


@pytest.mark.parametrize(
    ("original", "sibling", "sibling_geography"),
    [
        (
            "regional-brokerage-arizona-office",
            "regional-brokerage-texas-office",
            "Texas",
        ),
        ("cbre-east-arizona-office", "cbre-east-arizona-retail", "Arizona"),
    ],
)
def test_long_feed_labels_keep_geography_when_siblings_join(
    original, sibling, sibling_geography
):
    before = chart._labels(chart.build_chart_rows([original], {}))[0]
    rows = chart.build_chart_rows([original, sibling], {})
    labels = dict(zip((row.key for row in rows), chart._labels(rows), strict=True))
    assert labels[original] == before
    assert "Arizona" in before and before.endswith(" O")
    assert sibling_geography in labels[sibling]
    assert labels[sibling] != before


def test_labels_keep_identifying_tokens_for_previously_colliding_digests():
    keys = ("regional-brokerage-office-060122", "regional-brokerage-office-064567")
    rows = chart.build_chart_rows(keys, {})
    first, second = chart._labels(rows)
    assert first.startswith("Regional") and "060122" in first
    assert second.startswith("Regional") and "064567" in second
    svg, _, _ = chart._svg(rows)
    text = [node.text for node in ElementTree.fromstring(svg).iter(f"{SVG}text")]
    assert text.count(first) == text.count(second) == 1


def test_labels_are_unique_when_no_readable_token_can_distinguish_feeds():
    keys = ("alpha-beta", "alpha--beta", "alpha---beta", "alpha-beta-")
    rows = chart.build_chart_rows(keys, {})
    labels = chart._labels(rows)
    assert len(set(labels)) == len(keys)
    assert chart._labels(rows[::-1]) == labels[::-1]


@pytest.mark.parametrize("size", [1, 2, 5, 52, 72, 74, chart.CRE_CHART_MAX_FEEDS])
def test_chart_always_uses_two_balanced_rows_with_one_scale(size):
    keys = [f"feed-{i}" for i in range(size)]
    counts = {key: (50_000 - i * 99, i, i, i) for i, key in enumerate(keys)}
    svg, width, height = chart._svg(chart.build_chart_rows(keys, counts))
    text = [node.text for node in ElementTree.fromstring(svg).iter(f"{SVG}text")]
    first = (size + 1) // 2
    second = size - first
    assert ("Feed 01" if first == 1 else f"Feeds 01–{first:02d}") in text
    if second == 0:
        assert "No additional feeds" in text
    else:
        assert (
            f"Feed {size:02d}" if second == 1 else f"Feeds {first + 1:02d}–{size:02d}"
        ) in text
    assert text.count("0") == 2
    assert text.count("52,000") == 2
    assert all(text.count(f"Feed {i}") == 1 for i in range(size))
    assert sum(label.startswith("Sale only ") for label in text) == 1
    assert width * height <= chart.CRE_CHART_MAX_PIXELS


def test_roster_above_resource_limit_is_rejected():
    keys = [f"feed-{i}" for i in range(chart.CRE_CHART_MAX_FEEDS + 1)]
    with pytest.raises(chart.ChartError, match="Invalid chart rows"):
        chart.build_chart_rows(keys, {})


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
