"""PDF statements, read by position on the page. No model is involved.

Words are extracted with their coordinates, grouped into lines, and put into
columns. Numeric columns are found from the data itself: right-aligned amounts
share a right edge, so those edges cluster, and each cluster is one column.
That holds however the bank happens to align the column headers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import pdfplumber

from ..config import Source
from ..money import ZERO, AmountError, looks_numeric
from .base import ParsedStatement, ParseError, StatementRow, parse_date, signed
from .csv_parser import _resolve_account

NUMERIC_ROLES = ("debit", "credit", "amount", "balance")
DEFAULT_DATE_FORMATS = ["%d %b %Y", "%d/%m/%Y", "%d-%b-%Y", "%d%b%y", "%d-%m-%Y"]


@dataclass
class Word:
    text: str
    x0: float
    x1: float


@dataclass
class Line:
    page: int
    top: float
    words: list[Word]

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)


@dataclass
class Column:
    role: str
    x0: float
    x1: float


@dataclass
class Layout:
    columns: list[Column]  # as found in the header, left to right
    numeric_edges: dict[str, float] = field(default_factory=dict)  # role -> right edge
    guessed: bool = False

    def column(self, role: str) -> Column | None:
        return next((c for c in self.columns if c.role == role), None)


def extract_lines(path: Path, password: str | None, lay: dict) -> list[Line]:
    try:
        pdf = pdfplumber.open(path, password=password or None)
    except Exception as e:  # pdfminer raises several unrelated types here
        hint = " Is it password-protected? Set 'keychain' for this source." if not password else ""
        raise ParseError(f"{path.name}: cannot open PDF ({type(e).__name__}: {e}).{hint}") from None
    y_tol = float(lay.get("y_tolerance", 3))
    lines: list[Line] = []
    with pdf:
        for page_no, page in enumerate(pdf.pages, start=1):
            words = page.extract_words(
                x_tolerance=float(lay.get("x_tolerance", 2)), y_tolerance=y_tol, keep_blank_chars=False
            )
            words.sort(key=lambda w: (w["top"], w["x0"]))
            current: Line | None = None
            for w in words:
                if current is None or w["top"] - current.top > y_tol:
                    current = Line(page_no, w["top"], [])
                    lines.append(current)
                current.words.append(Word(w["text"], w["x0"], w["x1"]))
            for line in lines:
                if line.page == page_no:
                    line.words.sort(key=lambda w: w.x0)
    if not lines:
        raise ParseError(f"{path.name}: no text found. A scanned PDF needs OCR first.")
    return lines


def _merge_markers(line: Line, markers: tuple[str, ...]) -> None:
    """Join a separate ``CR``/``DR`` word onto the number just before it."""
    out: list[Word] = []
    for w in line.words:
        if out and w.text.upper() in markers and looks_numeric(out[-1].text) and w.x0 - out[-1].x1 < 10:
            out[-1] = Word(out[-1].text + w.text, out[-1].x0, w.x1)
        else:
            out.append(w)
    line.words = out


def find_header(line: Line, aliases: dict[str, list[str]]) -> list[Column] | None:
    """Match column-header aliases against a line. Longest aliases claim first."""
    words = [re.sub(r"[^a-z0-9]", "", w.text.lower()) for w in line.words]
    candidates = sorted(
        ((role, [re.sub(r"[^a-z0-9]", "", p) for p in alias.lower().split()]) for role, names in aliases.items() for alias in names),
        key=lambda c: -len(c[1]),
    )
    claimed: set[int] = set()
    found: dict[str, Column] = {}
    for role, parts in candidates:
        if role in found or not parts:
            continue
        for i in range(len(words) - len(parts) + 1):
            span = range(i, i + len(parts))
            if words[i : i + len(parts)] == parts and not claimed & set(span):
                claimed |= set(span)
                found[role] = Column(role, line.words[i].x0, line.words[i + len(parts) - 1].x1)
                break
    if "date" in found and any(r in found for r in ("amount", "debit", "credit")):
        return sorted(found.values(), key=lambda c: c.x0)
    return None


def _clusters(values: list[float], gap: float = 12.0) -> list[float]:
    """Group nearby values and return each group's largest member."""
    out: list[list[float]] = []
    for v in sorted(values):
        if out and v - out[-1][-1] <= gap:
            out[-1].append(v)
        else:
            out.append([v])
    return [max(g) for g in out if len(g) >= 1]


def build_layout(lines: list[Line], aliases: dict[str, list[str]]) -> tuple[Layout, set[int]]:
    """Find the table header and work out where each numeric column sits."""
    header_ids: set[int] = set()
    columns: list[Column] | None = None
    for i, line in enumerate(lines):
        cols = find_header(line, aliases)
        if cols:
            header_ids.add(i)
            columns = columns or cols
    if not columns:
        wanted = {r: v for r, v in aliases.items()}
        raise ParseError(
            "no table header found. Expected a line with a date column and an amount column; "
            f"looking for {wanted}. Adjust [source.layout.columns]."
        )
    layout = Layout(columns)
    numeric = [c for c in columns if c.role in NUMERIC_ROLES]
    left_limit = min(c.x0 for c in numeric) - 5
    first_header = min(header_ids)
    edges = [
        w.x1
        for i, line in enumerate(lines)
        if i > first_header and i not in header_ids
        for w in line.words
        if looks_numeric(w.text) and w.x1 > left_limit
    ]
    clusters = _clusters(edges)
    # Keep only well-populated clusters: stray numbers in descriptions are noise.
    if len(clusters) > len(numeric):
        counts = {c: sum(1 for e in edges if abs(e - c) <= 12) for c in clusters}
        clusters = sorted(sorted(clusters, key=lambda c: -counts[c])[: len(numeric)])
    if len(clusters) == len(numeric):
        layout.numeric_edges = {c.role: e for c, e in zip(numeric, clusters, strict=True)}
    else:
        # A column with no values anywhere (a statement with no credits, say):
        # fall back to the header positions.
        layout.guessed = True
        layout.numeric_edges = {c.role: c.x1 for c in numeric}
        for e in clusters:
            nearest = min(numeric, key=lambda c: min(abs(e - c.x1), abs(e - (c.x0 + c.x1) / 2)))
            layout.numeric_edges[nearest.role] = e
    return layout, header_ids


@dataclass
class Cells:
    dates: dict[str, str]
    numbers: dict[str, str]
    text: list[Word]


def split_line(line: Line, layout: Layout, slack: float = 15.0) -> Cells:
    cols = layout.columns
    date_bands = {}
    for i, c in enumerate(cols):
        if c.role in ("date", "post_date"):
            right = cols[i + 1].x0 - 1 if i + 1 < len(cols) else c.x1 + 60
            date_bands[c.role] = (c.x0 - slack, right)
    dates: dict[str, list[str]] = {}
    numbers: dict[str, str] = {}
    text: list[Word] = []
    for w in line.words:
        role = next((r for r, (lo, hi) in date_bands.items() if lo <= w.x0 < hi), None)
        if role:
            dates.setdefault(role, []).append(w.text)
            continue
        if looks_numeric(w.text):
            hit = next((r for r, e in layout.numeric_edges.items() if abs(w.x1 - e) <= 8), None)
            if hit and hit not in numbers:
                numbers[hit] = w.text
                continue
        text.append(w)
    return Cells({r: " ".join(v) for r, v in dates.items()}, numbers, text)


_MONEY = re.compile(r"\.\d{2}\)?(CR|DR)?$", re.IGNORECASE)


def _find_label(line: Line, label: str) -> tuple[int, int] | None:
    """Word span (start, end) where ``label`` appears in the line, if it does."""
    want = [re.sub(r"[^a-z0-9]", "", p) for p in label.lower().split()]
    have = [re.sub(r"[^a-z0-9]", "", w.text.lower()) for w in line.words]
    for i in range(len(have) - len(want) + 1):
        if have[i : i + len(want)] == want:
            return i, i + len(want)
    return None


def _label_value(lines: list[Line], labels: list[str], last: bool) -> str | None:
    """The amount printed beside (or just below) the first label that appears."""
    for label in labels:
        hits = [(i, span) for i, line in enumerate(lines) if (span := _find_label(line, label))]
        for i, (a, b) in reversed(hits) if last else hits:
            line = lines[i]
            nums = [w for w in line.words[b:] if looks_numeric(w.text)]
            money = [w for w in nums if _MONEY.search(w.text)]
            if money or nums:
                return (money or nums)[0].text
            # summary boxes print a row of labels above a row of values
            if i + 1 < len(lines) and lines[i + 1].page == line.page:
                centre = (line.words[a].x0 + line.words[b - 1].x1) / 2
                below = [w for w in lines[i + 1].words if looks_numeric(w.text)]
                if below:
                    best = min(below, key=lambda w: abs((w.x0 + w.x1) / 2 - centre))
                    if abs((best.x0 + best.x1) / 2 - centre) < 60:
                        return best.text
    return None


def _password(source: Source) -> str | None:
    if not source.keychain:
        return None
    from ..keychain import find_password

    return find_password(source.keychain)


def parse_pdf(path: Path, source: Source) -> list[ParsedStatement]:
    lay = source.layout
    aliases = lay.get("columns") or {}
    if not aliases:
        raise ParseError(f"source {source.name}: [source.layout.columns] is missing")
    formats = lay.get("date_formats", DEFAULT_DATE_FORMATS)
    cr, dr = lay.get("credit_marker", "CR"), lay.get("debit_marker", "DR")

    lines = extract_lines(path, _password(source), lay)
    for line in lines:
        _merge_markers(line, (cr.upper(), dr.upper()))
    try:
        layout, header_ids = build_layout(lines, aliases)
    except ParseError as e:
        raise ParseError(f"{path.name}: {e}") from None

    full_text = "\n".join(line.text for line in lines)
    account = _resolve_account(source, path, full_text[:4000])
    stmt = ParsedStatement(source.name, account, source.currency, path)
    if layout.guessed:
        stmt.notes.append("numeric columns were matched to headers by position; check with --debug")

    stop = [s.lower() for s in lay.get("stop", [])]
    balance_labels = [s.lower() for s in lay.get("opening", []) + lay.get("closing", [])]
    desc_col = layout.column("description")
    desc_left = (desc_col.x0 - 20) if desc_col else 0
    first_header = min(header_ids)
    pages_with_header = {lines[i].page for i in header_ids}

    current: StatementRow | None = None
    last_top, last_page, in_table = 0.0, 0, False
    row_no = 0
    for i, line in enumerate(lines):
        if i < first_header:
            continue
        if line.page != last_page:
            in_table = line.page not in pages_with_header  # wait for the header if the page has one
            current, last_page = None, line.page
        if i in header_ids:
            in_table, current = True, None
            continue
        if not in_table:
            continue
        low = line.text.lower()
        if any(s in low for s in stop):
            in_table, current = False, None
            continue

        cells = split_line(line, layout)
        d = parse_date(cells.dates.get("date", ""), formats)
        if d is None:
            # A line without a date continues the description above it, as long
            # as it sits close by, starts in the description column and carries
            # no amounts of its own.
            near = current is not None and 0 < line.top - last_top <= float(lay.get("wrap_gap", 16))
            if near and not cells.numbers and cells.text and cells.text[0].x0 >= desc_left:
                current.description += " " + " ".join(w.text for w in cells.text)
                last_top = line.top
            else:
                current = None
            continue

        description = " ".join(w.text for w in cells.text)
        try:
            if "amount" in cells.numbers:
                amount = signed(cells.numbers["amount"], source.invert, cr, dr)
            else:
                debit = abs(signed(cells.numbers["debit"], False, cr, dr)) if "debit" in cells.numbers else ZERO
                credit = abs(signed(cells.numbers["credit"], False, cr, dr)) if "credit" in cells.numbers else ZERO
                amount = credit - debit
            balance = signed(cells.numbers["balance"], source.invert, cr, dr) if "balance" in cells.numbers else None
        except AmountError as e:
            raise ParseError(f"{path.name} page {line.page}: {e} in line {line.text!r}") from None

        has_amount = any(r in cells.numbers for r in ("amount", "debit", "credit"))
        if not has_amount:
            # "Balance brought forward" rows carry a date and a balance only.
            if not any(lbl in low for lbl in balance_labels):
                stmt.notes.append(f"page {line.page}: dated line without an amount ignored: {line.text!r}")
            current = None
            continue
        row_no += 1
        current = StatementRow(
            date=d,
            description=description,
            amount=amount,
            row=row_no,
            balance=balance,
            post_date=parse_date(cells.dates.get("post_date", ""), formats),
        )
        stmt.rows.append(current)
        last_top = line.top

    for attr, labels, last in (("opening", lay.get("opening", []), False), ("closing", lay.get("closing", []), True)):
        raw = _label_value(lines, labels, last)
        if raw is not None:
            try:
                setattr(stmt, attr, signed(raw, source.invert, cr, dr))
            except AmountError:
                stmt.notes.append(f"could not read the {attr} balance from {raw!r}")

    period = lay.get("period")
    if period:
        m = re.search(period, full_text)
        if m and len(m.groups()) >= 2:
            stmt.period_start = parse_date(m.group(1), formats)
            stmt.period_end = parse_date(m.group(2), formats)

    if not stmt.rows and stmt.opening is None:
        raise ParseError(f"{path.name}: a table header was found but no rows could be read")
    return [stmt]


def debug_pdf(path: Path, source: Source) -> str:
    """Show how each line was read. For calibrating a layout; writes nothing."""
    lay = source.layout
    lines = extract_lines(path, _password(source), lay)
    cr, dr = lay.get("credit_marker", "CR"), lay.get("debit_marker", "DR")
    for line in lines:
        _merge_markers(line, (cr.upper(), dr.upper()))
    out = []
    try:
        layout, header_ids = build_layout(lines, lay.get("columns") or {})
    except ParseError as e:
        out.append(f"!! {e}")
        out += [f"p{line.page} y={line.top:6.1f} | " + "  ".join(f"{w.text}@{w.x0:.0f}" for w in line.words) for line in lines]
        return "\n".join(out)
    out.append("header columns: " + ", ".join(f"{c.role}[{c.x0:.0f}-{c.x1:.0f}]" for c in layout.columns))
    out.append(
        "numeric right edges: "
        + ", ".join(f"{r}={e:.0f}" for r, e in layout.numeric_edges.items())
        + ("  (guessed from headers)" if layout.guessed else "")
    )
    for i, line in enumerate(lines):
        if i in header_ids:
            out.append(f"p{line.page} HEADER  | {line.text}")
            continue
        c = split_line(line, layout)
        cells = " ".join(f"{k}={v!r}" for k, v in {**c.dates, **c.numbers}.items())
        out.append(f"p{line.page} y={line.top:6.1f} | {cells or '-':<60} | {' '.join(w.text for w in c.text)}")
    return "\n".join(out)
