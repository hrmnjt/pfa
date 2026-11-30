"""Charts as inline SVG, drawn on the server. No chart library, no CDN.

Colours come from CSS custom properties (see app.css), so light and dark mode
each get their own validated steps. Every chart carries the data for its hover
tooltip in ``data-tip`` attributes, and every chart is rendered next to a table
of the same numbers, so nothing is readable only by hovering or only by colour.
"""

from __future__ import annotations

import json
import math
from datetime import date

from markupsafe import Markup, escape

SERIES_VARS = [f"var(--s{i})" for i in range(1, 7)]
OTHER_VAR = "var(--s-other)"


def nice_ticks(lo: float, hi: float, target: int = 4) -> list[float]:
    """Round tick values covering [lo, hi]."""
    if hi <= lo:
        hi = lo + 1
    raw = (hi - lo) / max(target, 1)
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    start = math.floor(lo / step) * step
    ticks, v = [], start
    while v < hi + step * 0.999:
        ticks.append(round(v, 10))
        v += step
    return ticks


def _places(step: float, cap: int = 4) -> int:
    """Decimals needed to print a tick step exactly (0.25 -> 2, 0.5 -> 1, 5 -> 0)."""
    if not step or step >= 1:
        return 0
    return min(cap, len(f"{step:.4f}".rstrip("0").split(".")[1]))


def compact(v: float, axis_max: float, step: float = 0) -> str:
    """Axis labels: in full under 10,000, compact (10K, 1.2M) on an axis that reaches it.

    Every tick on one axis gets the same number of decimals, taken from the step.
    """
    if v == 0:
        return "0"
    if abs(axis_max) >= 10_000:
        size, suffix = (1_000_000, "M") if abs(axis_max) >= 1_000_000 else (1_000, "K")
        return f"{v / size:,.{_places(step / size, 2)}f}{suffix}"
    return f"{v:,.{_places(step)}f}"


def month_tick(label: str, first: bool) -> str:
    """'2026-11' -> 'Nov', with the year on January and on the first tick."""
    y, m = (int(x) for x in label.split("-"))
    name = date(y, m, 1).strftime("%b")
    return f"{name} ’{y % 100:02d}" if first or m == 1 else name


def _tip(title: str, rows: list[tuple[str, str, str]]) -> str:
    """Tooltip payload as an attribute: a title and (label, value, colour) rows."""
    return f'data-tip="{escape(json.dumps({"title": title, "rows": rows}))}"'


def _frame(width: int, height: int, label: str, body: list[str]) -> Markup:
    return Markup(
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" aria-label="{escape(label)}" '
        f'preserveAspectRatio="xMidYMid meet">{"".join(body)}</svg>'
    )


def _y_axis(ticks: list[float], y, left: int, right: int, top_value: float) -> list[str]:
    out = []
    step = abs(ticks[1] - ticks[0]) if len(ticks) > 1 else 0
    for t in ticks:
        cls = "baseline" if t == 0 else "grid"
        out.append(f'<line class="{cls}" x1="{left}" x2="{right}" y1="{y(t):.1f}" y2="{y(t):.1f}"/>')
        out.append(f'<text class="tick" x="{left - 8}" y="{y(t) + 4:.1f}" text-anchor="end">{compact(t, top_value, step)}</text>')
    return out


def stacked_columns(labels: list[str], series: list[tuple[str, list[float], str]], unit: str, title: str) -> Markup:
    """Monthly totals split by category. ``series`` is (name, values, colour)."""
    width, height = 720, 300
    left, right, top, bottom = 52, 708, 24, 268
    if not labels:
        return Markup("")
    totals = [sum(max(s[1][i], 0) for s in series) for i in range(len(labels))]
    ticks = nice_ticks(0, max(totals) or 1)
    top_value = ticks[-1]

    def y(v: float) -> float:
        return bottom - (v / top_value) * (bottom - top)

    band = (right - left) / len(labels)
    bar = min(24.0, band * 0.6)  # thin marks: never fill the slot
    body = _y_axis(ticks, y, left, right, top_value)
    for i, label in enumerate(labels):
        cx = left + band * (i + 0.5)
        x0 = cx - bar / 2
        acc = 0.0
        parts = [(name, max(values[i], 0), color) for name, values, color in series if max(values[i], 0) > 0]
        for n, (_name, value, color) in enumerate(parts):
            y1, y0 = y(acc + value), y(acc)
            acc += value
            h = y0 - y1 - (2 if n < len(parts) - 1 else 0)  # 2px surface gap between segments
            if h <= 0:
                continue
            ytop = y0 - h
            if n == len(parts) - 1 and h > 4:  # rounded data-end on the cap only
                r = 4
                d = (f"M{x0:.1f},{y0:.1f} V{ytop + r:.1f} Q{x0:.1f},{ytop:.1f} {x0 + r:.1f},{ytop:.1f} "
                     f"H{x0 + bar - r:.1f} Q{x0 + bar:.1f},{ytop:.1f} {x0 + bar:.1f},{ytop + r:.1f} V{y0:.1f} Z")  # fmt: skip
                body.append(f'<path d="{d}" fill="{color}"/>')
            else:
                body.append(f'<rect x="{x0:.1f}" y="{ytop:.1f}" width="{bar:.1f}" height="{h:.1f}" fill="{color}"/>')
        rows = [(name, f"{values[i]:,.2f} {unit}", color) for name, values, color in reversed(series) if values[i]]
        rows.append(("Total", f"{totals[i]:,.2f} {unit}", ""))
        body.append(
            f'<rect class="hit" x="{left + band * i:.1f}" y="{top}" width="{band:.1f}" height="{bottom - top}" '
            f'tabindex="0" {_tip(month_tick(label, True), rows)}/>'
        )
        body.append(f'<text class="tick" x="{cx:.1f}" y="{bottom + 18}" text-anchor="middle">{escape(month_tick(label, i == 0))}</text>')
    # One selective direct label: the latest month's total.
    last = len(labels) - 1
    body.append(
        f'<text class="value" x="{left + band * (last + 0.5):.1f}" y="{y(totals[last]) - 6:.1f}" '
        f'text-anchor="middle">{compact(totals[last], top_value, top_value / 100)}</text>'
    )
    return _frame(width, height, title, body)


def line_chart(labels: list[str], series: list[tuple[str, list[float | None], str]], unit: str, title: str,
               tick_labels: list[str] | None = None, decimals: int = 2) -> Markup:  # fmt: skip
    """One or two lines over time. The y axis is fitted to the data, not forced to zero."""
    width, height = 720, 280
    left, right, top, bottom = 60, 648, 20, 244
    values = [v for _, vals, _ in series for v in vals if v is not None]
    if not labels or not values:
        return Markup("")
    lo, hi = min(values), max(values)
    pad = (hi - lo) * 0.08 or abs(hi) * 0.05 or 1
    ticks = nice_ticks(lo - pad, hi + pad)
    ymin, ymax = ticks[0], ticks[-1]
    n = len(labels)

    def x(i: int) -> float:
        return left + (right - left) * (i / (n - 1) if n > 1 else 0.5)

    def y(v: float) -> float:
        return bottom - (v - ymin) / (ymax - ymin) * (bottom - top)

    body = _y_axis(ticks, y, left, right, max(abs(ymin), abs(ymax)))
    body.append(f'<line class="baseline" x1="{left}" x2="{right}" y1="{bottom}" y2="{bottom}"/>')
    shown = tick_labels or labels
    every = max(1, math.ceil(n / 8))
    for i in range(0, n, every):
        body.append(f'<text class="tick" x="{x(i):.1f}" y="{bottom + 18}" text-anchor="middle">{escape(shown[i])}</text>')
    body.append(f'<line class="crosshair" y1="{top}" y2="{bottom}" x1="0" x2="0" visibility="hidden"/>')
    ends = []
    for name, vals, color in series:
        pts = [(x(i), y(v)) for i, v in enumerate(vals) if v is not None]
        if not pts:
            continue
        d = "M" + " L".join(f"{px:.1f},{py:.1f}" for px, py in pts)
        body.append(f'<path class="line" d="{d}" stroke="{color}"/>')
        ex, ey = pts[-1]
        body.append(f'<circle class="dot" cx="{ex:.1f}" cy="{ey:.1f}" r="4" fill="{color}"/>')  # ringed in the surface colour
        last = next(v for v in reversed(vals) if v is not None)
        ends.append((ey, name if len(series) > 1 else "", last, ex))
    # End labels, nudged apart only as far as needed to stay readable.
    ends.sort()
    prev = -1e9
    for ey, name, last, ex in ends:
        ly = max(ey + 4, prev + 14)
        prev = ly
        text = f"{last:,.{decimals}f}" + (f" {name}" if name else "")
        body.append(f'<text class="value" x="{ex + 9:.1f}" y="{ly:.1f}">{escape(text)}</text>')
    step = (right - left) / max(n - 1, 1)
    for i in range(n):
        rows = [(name, f"{vals[i]:,.{decimals}f} {unit}".strip(), color) for name, vals, color in series if vals[i] is not None]
        body.append(
            f'<rect class="hit" x="{x(i) - step / 2:.1f}" y="{top}" width="{step:.1f}" height="{bottom - top}" '
            f'tabindex="0" data-x="{x(i):.1f}" {_tip(shown[i], rows)}/>'
        )
    return _frame(width, height, title, body)


def sparkline(values: list[float]) -> Markup:
    """A small trend line for a table cell: de-emphasised, latest point marked."""
    if len(values) < 2:
        return Markup("")
    w, h = 96, 22
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1
    pts = [(2 + (w - 6) * i / (len(values) - 1), h - 3 - (h - 6) * (v - lo) / span) for i, v in enumerate(values)]
    d = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    ex, ey = pts[-1]
    return Markup(
        f'<svg class="spark" viewBox="0 0 {w} {h}" width="{w}" height="{h}" aria-hidden="true">'
        f'<path d="{d}"/><circle cx="{ex:.1f}" cy="{ey:.1f}" r="2.5"/></svg>'
    )
