"""Render verified results as a wide chart, with one slot per registered feed."""

from __future__ import annotations

import math
import os
import shutil
import struct
import subprocess
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from itertools import count, groupby
from xml.sax.saxutils import escape

from limits_and_budgets import (
    CRE_CHART_MAX_CAPTION_CHARS,
    CRE_CHART_MAX_COUNT,
    CRE_CHART_MAX_FEEDS,
    CRE_CHART_MAX_PIXELS,
    CRE_CHART_MAX_PNG_BYTES,
    CRE_CHART_MAX_WIDTH,
    CRE_CHART_RENDER_SECONDS,
)
from reporting.fleet_watch import DISPLAY_NAMES, FEED_KEY, Feed

Counts = tuple[int, int, int, int]
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
INK = "#142c3d"
MUTED = "#415c6d"
GRID = "#d9e4eb"
LABEL_SIZE = 34
LABEL_WIDTH = 410
COUNT_SIZE = 29
COUNT_STRETCH = 0.70
SHORT_WORDS = {
    "Associates": "Assoc.",
    "Wakefield": "Wake.",
    "Millichap": "Mill.",
    "Commercial": "Comm.",
    "SalesTracker": "Sales",
}
MIX = (
    ("Sale only", "#245ba5"),
    ("Lease only", "#0b978d"),
    ("Both", "#f1ad3d"),
    ("Unknown", "#788698"),
)
STATES = {
    "Verified": (INK, "#f9fbfd", ""),
    "Partial": ("#825100", "#fff4de", "*"),
    "Pending": ("#315d71", "#ebf4f8", "…"),
    "Failed": ("#ad411d", "#fbeee6", "!"),
    "Unverified": ("#894b32", "#f8eee8", "?"),
    "Held": ("#754393", "#f3edf7", "Ⅱ"),
    "Not selected": (MUTED, "#f1f4f6", "–"),
}


class ChartError(ValueError):
    """Chart unavailable. Text reporting can still proceed."""


@dataclass(frozen=True)
class ChartRow:
    key: str
    state: str
    counts: Counts | None = None

    @property
    def name(self) -> str:
        return Feed(self.key, "", None, None, "").name


def build_chart_rows(
    registry: Collection[str],
    verified: Mapping[str, Counts],
    *,
    partial: Collection[str] = (),
    pending: Collection[str] = (),
    failed: Collection[str] = (),
    unverified: Collection[str] = (),
    held: Collection[str] = (),
) -> list[ChartRow]:
    """Project only caller-verified counts. Other slots have no numeric value."""
    keys = set(registry)
    completed = set(verified)
    partial_keys = set(partial)
    groups = {
        "Verified": completed - partial_keys,
        "Partial": partial_keys,
        "Pending": set(pending),
        "Failed": set(failed),
        "Unverified": set(unverified),
        "Held": set(held),
    }
    included = set().union(*groups.values())
    if (
        not 0 < len(keys) == len(registry) <= CRE_CHART_MAX_FEEDS
        or any(not isinstance(key, str) or not FEED_KEY.fullmatch(key) for key in keys)
        or not included <= keys
        or not partial_keys <= completed
        or sum(map(len, groups.values())) != len(included)
        or any(
            not isinstance(counts, (tuple, list))
            or len(counts) != len(MIX)
            or any(
                type(n) is not int or not 0 <= n <= CRE_CHART_MAX_COUNT for n in counts
            )
            or sum(counts) > CRE_CHART_MAX_COUNT
            for counts in verified.values()
        )
    ):
        raise ChartError("Invalid chart rows")
    groups["Not selected"] = keys - included
    rows = [
        ChartRow(key, state, tuple(verified[key]) if key in completed else None)
        for state, group in groups.items()
        for key in group
    ]
    return sorted(
        rows,
        key=lambda row: (
            tuple(STATES).index(row.state),
            -sum(row.counts or ()),
            row.name.casefold(),
            row.key,
        ),
    )


def _estimate(value: str, size: int) -> float:
    # Conservative bold DejaVu Sans advances, also used with the Mac fallback.
    return size * sum(
        0.4
        if char in " il.,'!"
        else 1.08
        if char in "MW@&%"
        else 0.85
        if char.isupper() or char == "…"
        else 0.72
        for char in value
    )


def _labels(rows: list[ChartRow]) -> list[str]:
    partial_marker = STATES["Partial"][2]

    def fit(name: str, suffix: str) -> str:
        available = LABEL_WIDTH - _estimate(suffix + partial_marker, LABEL_SIZE)
        while _estimate(name.rstrip(), LABEL_SIZE) > available:
            name = name[:-1]
        return name.rstrip() + suffix

    def abbreviate(name: str) -> str:
        if _estimate(name, LABEL_SIZE) <= LABEL_WIDTH:
            return name
        return " ".join(SHORT_WORDS.get(word, word) for word in name.split())

    def shorten(name: str) -> str:
        if _estimate(name, LABEL_SIZE) <= LABEL_WIDTH:
            return name
        prefix = fit(name, "…")
        head, _, last = name.rpartition(" ")
        before_penultimate = head.rpartition(" ")[0]
        suffix = f"… {last}"
        # Keep a distant office token when the readable prefix never reaches
        # the end of the name and the brokerage name still fits.
        if (
            before_penultimate
            and not prefix.startswith(before_penultimate + " ")
            and _estimate(name.split()[0] + suffix + partial_marker, LABEL_SIZE)
            <= LABEL_WIDTH
        ):
            return fit(head, suffix)
        return prefix

    labels = {row.key: shorten(abbreviate(" ".join(row.name.split()))) for row in rows}
    groups = defaultdict(list)
    for key, label in labels.items():
        groups[label.casefold()].append(key)

    # Reserve curated names even when their feed is out of scope for this chart.
    aliases = {
        shorten(abbreviate(name)).casefold(): key for key, name in DISPLAY_NAMES.items()
    }
    taken = set(groups) | set(aliases)
    ordinals = count(1)
    for label, keys in sorted(groups.items()):
        owner = aliases.get(label)
        if len(keys) == 1 and (owner is None or owner == keys[0]):
            continue
        tokens = {key: key.split("-") for key in keys}
        frequency = Counter(token for parts in tokens.values() for token in set(parts))
        for key in sorted(keys):
            if key == owner:
                continue
            name = labels[key].rstrip("…")
            for token in reversed(tokens[key]):
                if not token or frequency[token] != 1 or token in label.split():
                    continue
                suffix = f"… {token.title()}"
                if (
                    _estimate(name[:4] + suffix + partial_marker, LABEL_SIZE)
                    <= LABEL_WIDTH
                ):
                    candidate = fit(name, suffix)
                    if candidate.casefold() not in taken:
                        break
            else:
                # Number only names that cannot be distinguished by a readable
                # token. One sequence spans every group, including after trimming.
                candidate = fit(name, f"… [{next(ordinals)}]")
                while candidate.casefold() in taken:
                    candidate = fit(name, f"… [{next(ordinals)}]")
            labels[key] = candidate
            taken.add(candidate.casefold())
    return [
        labels[row.key] + (partial_marker if row.state == "Partial" else "")
        for row in rows
    ]


def _svg(rows: list[ChartRow], caption: str = "") -> tuple[bytes, int, int]:
    if len(caption) > CRE_CHART_MAX_CAPTION_CHARS or not all(
        ch.isprintable() for ch in caption
    ):
        raise ChartError("Invalid chart caption")
    labels = _labels(rows)
    numeric = [row.counts for row in rows if row.counts is not None]
    totals = [sum(k) for k in zip(*numeric, strict=True)] if numeric else [0] * len(MIX)
    maximum = max(map(sum, numeric), default=0)
    scale = 10 ** max(0, len(str(maximum)) - 2)
    tick = max(1, math.ceil(maximum / (4 * scale))) * scale
    ceiling = tick * 4
    left = math.ceil(max(_estimate(f"{ceiling:,}", 27) + 52, LABEL_WIDTH * 0.43 - 36))
    step = max(
        74, math.ceil(_estimate(f"{maximum:,}", COUNT_SIZE) * COUNT_STRETCH) + 12
    )
    title = (
        f"Verified listings across {len(rows)} {'feed' if len(rows) == 1 else 'feeds'}"
    )
    selected = sum(row.state not in {"Held", "Not selected"} for row in rows)
    verified_feeds = "feed" if len(numeric) == 1 else "feeds"
    subtitle = (
        f"{sum(totals):,} verified brokerage listings · "
        f"{len(numeric)} {verified_feeds} with verified results · {selected} selected"
    )
    footer_text = "Both rows use the same scale. Blank slots have no verified count. Full feed names and coverage are in the thread."
    mix_labels = [
        (f"{category} {count:,}", color)
        for (category, color), count in zip(MIX, totals, strict=True)
        if count or category != "Unknown"
    ]
    mix_width = sum(_estimate(label, 36) + 77 for label, _ in mix_labels)
    columns = (len(rows) + 1) // 2
    width = math.ceil(
        max(
            1320,
            left + columns * step + 90,
            _estimate(title, 73) + 88,
            _estimate(subtitle, 33) + 88,
            _estimate(footer_text, 28) + 88,
            _estimate(caption, 27) + 88,
            mix_width + 60,
        )
    )
    step = (width - left - 90) / columns
    if width > CRE_CHART_MAX_WIDTH:
        raise ChartError("Chart exceeds width limit")
    label_room = math.ceil(max(_estimate(name, LABEL_SIZE) for name in labels) * 0.91)
    first_top, plot_height = 408, 382
    row_spacing = plot_height + label_room + 175
    footer = first_top + row_spacing + plot_height + label_room + 40
    height = footer + 73
    density = min(
        2,
        CRE_CHART_MAX_WIDTH / width,
        math.sqrt(CRE_CHART_MAX_PIXELS / (width * height)),
    )
    pixel_width, pixel_height = (
        math.floor(width * density),
        math.floor(height * density),
    )
    parts = [
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{pixel_width}" '
            f'height="{pixel_height}" viewBox="0 0 {width} {height}">'
        ),
        '<g font-family="DejaVu Sans, Arial, sans-serif">',
    ]

    def rect(x, y, w, h, fill):
        parts.append(
            f'<rect x="{x:.2f}" y="{y:.2f}" width="{w:.2f}" height="{h:.2f}" fill="{fill}"/>'
        )

    def text(x, y, value, size, fill=INK, *, anchor="start", bold=False):
        weight = "700" if bold else "400"
        parts.append(
            f'<text x="{x:.2f}" y="{y:.2f}" font-size="{size}" fill="{fill}" '
            f'text-anchor="{anchor}" font-weight="{weight}">{escape(value)}</text>'
        )

    rect(0, 0, width, height, "#ffffff")
    if caption:
        text(width - 44, 46, caption, 27, MUTED, anchor="end", bold=True)
    text(42, 126, title, 73, bold=True)
    text(44, 177, subtitle, 33, MUTED)
    x, legend_y = width - mix_width - 24, 120
    if x < _estimate(title, 73) + 80:
        x, legend_y = 44, 236
    for legend, color in mix_labels:
        rect(x, legend_y - 29, 29, 29, color)
        text(x + 43, legend_y, legend, 36, bold=True)
        x += _estimate(legend, 36) + 77

    def plot(start, end, top):
        panel_rows = rows[start:end]
        panel_labels = labels[start:end]
        bottom = top + plot_height
        plot_width = step * columns
        if start == end:
            heading = "No additional feeds"
        elif start + 1 == end:
            heading = f"Feed {end:02d}"
        else:
            heading = f"Feeds {start + 1:02d}–{end:02d}"
        rect(44, top - 145, width - 88, 2, GRID)
        text(44, top - 112, heading, 30, MUTED, bold=True)
        group_x = left
        short_groups = []
        for state, group in groupby(panel_rows, key=lambda row: row.state):
            count = sum(1 for _ in group)
            color, background, marker = STATES[state]
            group_width = step * count
            legend = f"{count} {state}"
            rect(group_x + 2, top - 38, group_width - 4, bottom - top + 38, background)
            rect(group_x + 2, top - 93, group_width - 4, 5, color)
            if _estimate(legend, 30) + 14 <= group_width:
                text(
                    group_x + group_width / 2,
                    top - 54,
                    legend,
                    30,
                    color,
                    anchor="middle",
                    bold=True,
                )
            else:
                text(
                    group_x + group_width / 2,
                    top - 54,
                    marker or "✓",
                    30,
                    color,
                    anchor="middle",
                    bold=True,
                )
                short_groups.append(f"{marker or '✓'} {state}")
            group_x += group_width
        if short_groups:
            text(
                width - 44, top - 112, "   ".join(short_groups), 25, MUTED, anchor="end"
            )

        for value in range(0, ceiling + 1, tick):
            y = bottom - (bottom - top) * value / ceiling
            rect(left, y, plot_width, 1.5, GRID)
            text(left - 12, y + 9, f"{value:,}", 27, MUTED, anchor="end")

        for index, (row, name) in enumerate(zip(panel_rows, panel_labels, strict=True)):
            x = left + (index + 0.5) * step
            color, _, marker = STATES[row.state]
            bar = min(step * 0.68, 68)
            if row.counts is None:
                rect(x - bar / 2, top + 8, bar, bottom - top - 16, "#ffffff")
                text(
                    x, (top + bottom) / 2, marker, 34, color, anchor="middle", bold=True
                )
            else:
                y = bottom
                for (_, fill), count in zip(MIX, row.counts, strict=True):
                    if count:
                        segment = (bottom - top) * count / ceiling
                        rect(x - bar / 2, y - segment, bar, segment, fill)
                        y -= segment
                parts.append(
                    f'<g transform="translate({x:.2f},{y - 13:.2f}) scale({COUNT_STRETCH},1)">'
                )
                text(
                    0, 0, f"{sum(row.counts):,}", COUNT_SIZE, anchor="middle", bold=True
                )
                parts.append("</g>")
            parts.append(
                f'<g transform="translate({x + 9:.2f},{bottom + 25}) rotate(-65)">'
            )
            text(0, 0, name, LABEL_SIZE, color, anchor="end", bold=True)
            parts.append("</g>")

    plot(0, columns, first_top)
    plot(columns, len(rows), first_top + row_spacing)

    rect(44, footer, width - 88, 2, GRID)
    text(44, footer + 43, footer_text, 28, MUTED)
    parts.append("</g></svg>")
    return "".join(parts).encode(), pixel_width, pixel_height


def render_png(rows: list[ChartRow], *, caption: str = "") -> bytes:
    """Render trusted chart rows in memory using an optional rsvg-convert."""
    if not 0 < len(rows) <= CRE_CHART_MAX_FEEDS:
        raise ChartError("Invalid number of chart rows")
    svg, width, height = _svg(rows, caption)
    binary = shutil.which("rsvg-convert")
    if not binary:
        raise ChartError("Chart renderer unavailable")
    try:
        png = subprocess.run(
            [binary, "--format=png"],
            input=svg,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=CRE_CHART_RENDER_SECONDS,
            env={"PATH": os.defpath, "LANG": "C"},
            cwd="/",
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise ChartError("Chart rendering failed") from None
    if (
        not 24 <= len(png) <= CRE_CHART_MAX_PNG_BYTES
        or not png.startswith(PNG_SIGNATURE)
        or png[12:16] != b"IHDR"
        or struct.unpack(">II", png[16:24]) != (width, height)
    ):
        raise ChartError("Invalid chart image")
    return png
