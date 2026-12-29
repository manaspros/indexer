"""Line charts as SVG text, no plotting package. Both axes are logarithmic.

Measured points are filled and joined by solid lines; estimated ones are hollow and joined by dashed lines.
A diamond marks a crossing. Every point has a hover title, and report.py prints the same numbers as tables.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

WIDTH, HEIGHT = 820, 520
LEFT, RIGHT, TOP, BOTTOM = 70, 20, 112, 86
# A design keeps its colour in every chart. Checked with the dataviz skill's palette validator.
COLOURS = {"sqlite": ("#257de0", "#338ced"), "duckdb-sql": ("#f47230", "#e76624"),
           "duckdb-fts": ("#00b894", "#00a888"), "ducklake": ("#f2a600", "#d28e05"),
           "lancedb": ("#ee7fac", "#e24d8b")}


@dataclass
class Panel:
    title: str
    unit: str
    series: dict[str, list]     # design: [(x, y, estimated, (low, high) or None)]
    marks: list                 # (x, y, estimated, text)
    failing: set[str]
    extra: list                 # (label, [(x, y)]): the language model's own lines
    ticks: list                 # (x, documents, people)
    faint: dict = None          # design: [(x, y, estimated)], a second figure drawn beside its line
    faint_note: str = ""


def _style() -> str:
    light = {"surface": "#ffffff", "ink": "#191919", "soft": "#666666", "grid": "#e7e7e7", "axis": "#c2c2c2"}
    dark = {"surface": "#191919", "ink": "#efefef", "soft": "#9c9c9c", "grid": "#303030", "axis": "#474747"}

    def block(mode: int, tokens: dict) -> str:
        values = "".join(f"--{k}:{v};" for k, v in tokens.items())
        return ":root{" + values + "".join(f"--{n}:{c[mode]};" for n, c in COLOURS.items()) + "}"

    return (block(0, light) + "@media (prefers-color-scheme: dark){" + block(1, dark) + "}"
            "text{font:12px system-ui,-apple-system,'Segoe UI',sans-serif;fill:var(--soft)}"
            ".title{font-size:15px;font-weight:600;fill:var(--ink)}.legend{fill:var(--ink)}")


def _decades(low: float, high: float) -> list[float]:
    return [10.0 ** e for e in range(math.floor(math.log10(low)), math.ceil(math.log10(high)) + 1)]


def write_chart(path: Path, panel: Panel) -> None:
    xs = [x for s in panel.series.values() for x, *_ in s]
    ys = [y for s in panel.series.values() for _, y, _, _ in s] + [y for _, s in panel.extra for _, y in s]
    faint = panel.faint or {}
    ys += [y for s in faint.values() for _, y, _ in s]
    ys = [y for y in ys if y > 0]
    if not ys:
        return
    x0, x1 = min(xs) / 1.3, max(xs) * 1.3
    grid = _decades(min(ys), max(ys))
    y0, y1 = grid[0], max(grid[-1], grid[0] * 10)

    def px(x: float) -> float:
        return LEFT + (WIDTH - LEFT - RIGHT) * math.log(x / x0) / math.log(x1 / x0)

    def py(y: float) -> float:
        return HEIGHT - BOTTOM - (HEIGHT - TOP - BOTTOM) * math.log(max(y, y0) / y0) / math.log(y1 / y0)

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {HEIGHT}" width="{WIDTH}" '
           f'height="{HEIGHT}" role="img" aria-label="{escape(panel.title)}"><style>{_style()}</style>',
           f'<rect width="{WIDTH}" height="{HEIGHT}" fill="var(--surface)"/>',
           f'<text class="title" x="{LEFT}" y="22">{escape(panel.title)}</text>',
           f'<text x="{LEFT}" y="40">{escape(panel.unit)}, log scale. Filled: measured. Hollow, dashed: '
           'estimated. Diamond: crossing.</text>']
    for i, name in enumerate(panel.series):
        x, y = LEFT + 232 * (i % 3), 60 + 18 * (i // 3)
        label = name + (" (✗ fails access check)" if name in panel.failing else "")
        out.append(f'<rect x="{x}" y="{y - 7}" width="14" height="4" rx="2" fill="var(--{name})"/>'
                   f'<text class="legend" x="{x + 20}" y="{y}">{escape(label)}</text>')
    for tick in grid:
        if tick <= y1:
            out.append(f'<line x1="{LEFT}" x2="{WIDTH - RIGHT}" y1="{py(tick):.1f}" y2="{py(tick):.1f}" '
                       f'stroke="var(--grid)"/><text x="{LEFT - 8}" y="{py(tick) + 4:.1f}" '
                       f'text-anchor="end">{_number(tick)}</text>')
    out.append(f'<line x1="{LEFT}" x2="{WIDTH - RIGHT}" y1="{py(y0):.1f}" y2="{py(y0):.1f}" '
               'stroke="var(--axis)"/>')
    shown = -100.0
    for x, documents, people in sorted(panel.ticks):
        if not x0 <= x <= x1 or px(x) - shown < 82:
            continue        # labels that would overlap are left to the tables
        shown = px(x)
        for dy, text in ((16, f"{_number(x)}"), (32, documents), (46, people)):
            out.append(f'<text x="{shown:.1f}" y="{HEIGHT - BOTTOM + dy}" text-anchor="middle">'
                       f'{escape(text)}</text>')
    out.append(f'<text x="{(LEFT + WIDTH - RIGHT) / 2:.0f}" y="{HEIGHT - 12}" text-anchor="middle">passages '
               '(log scale); documents and rough company size below</text>')
    for label, values in panel.extra:
        line = " ".join(f"{px(x):.1f},{py(y):.1f}" for x, y in values)
        out.append(f'<polyline points="{line}" fill="none" stroke="var(--soft)" stroke-width="1.5" '
                   'stroke-dasharray="6 4"/>')
        x, y = values[0]      # at the left, where the designs' lines are not
        out.append(f'<text x="{px(x):.1f}" y="{py(y) - 6:.1f}">{escape(label)}</text>')
    if any(faint.values()):
        out.append(f'<text x="{LEFT}" y="96">{escape(panel.faint_note)}</text>')
    for name, values in faint.items():
        values = sorted(values)
        for (ax, ay, ae), (bx, by, be) in zip(values, values[1:], strict=False):
            dash = ' stroke-dasharray="4 4"' if ae or be else ""
            out.append(f'<line x1="{px(ax):.1f}" y1="{py(ay):.1f}" x2="{px(bx):.1f}" y2="{py(by):.1f}" '
                       f'stroke="var(--{name})" opacity="0.45" stroke-width="2"{dash}/>')
        for x, y, estimated in values:
            tip = f"{name}: {_number(y)} {panel.unit} at {x:,.0f} passages ({panel.faint_note}" + (
                ", estimated)" if estimated else ")")
            out.append(f'<path d="M{px(x) - 4:.1f} {py(y):.1f}h8" stroke="var(--{name})" opacity="0.6" '
                       f'stroke-width="3"><title>{escape(tip)}</title></path>')
    for name, values in panel.series.items():
        values = sorted(values)
        for (ax, ay, ae, _), (bx, by, be, _) in zip(values, values[1:], strict=False):
            dash = ' stroke-dasharray="4 4"' if ae or be else ""
            out.append(f'<line x1="{px(ax):.1f}" y1="{py(ay):.1f}" x2="{px(bx):.1f}" y2="{py(by):.1f}" '
                       f'stroke="var(--{name})" stroke-width="2" stroke-linecap="round"{dash}/>')
        for x, y, estimated, spread in values:
            if spread:
                out.append(f'<line x1="{px(x):.1f}" x2="{px(x):.1f}" y1="{py(spread[0]):.1f}" '
                           f'y2="{py(spread[1]):.1f}" stroke="var(--{name})"/>')
            fill = "var(--surface)" if estimated else f"var(--{name})"
            ring = f"var(--{name})" if estimated else "var(--surface)"
            tip = f"{name}: {_number(y)} {panel.unit} at {x:,.0f} passages" + (
                " (estimated)" if estimated else " (measured)")
            out.append(f'<circle cx="{px(x):.1f}" cy="{py(y):.1f}" r="4.5" fill="{fill}" stroke="{ring}" '
                       f'stroke-width="2"><title>{escape(tip)}</title></circle>')
    for x, y, estimated, text in panel.marks:
        fill = "var(--surface)" if estimated else "var(--ink)"
        out.append(f'<path d="M{px(x):.1f} {py(y) - 6:.1f}l6 6l-6 6l-6 -6z" fill="{fill}" '
                   f'stroke="var(--ink)" stroke-width="1.5"><title>{escape(text)}</title></path>')
    placed = [(x, round(py(y))) for s in panel.series.values() for x, y, _, _ in s]
    if len(set(placed)) < len(placed):
        out.append(f'<text x="{WIDTH - RIGHT}" y="40" text-anchor="end">Equal points hide each other.</text>')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join([*out, "</svg>"]) + "\n", "utf-8")


def _number(value: float) -> str:
    for limit, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if value >= limit:
            return f"{value / limit:.3g}{suffix}"
    return f"{value:.3g}"
