"""Statement parsers: one deterministic reader per kind of file."""

from __future__ import annotations

from fnmatch import fnmatch
from pathlib import Path

from ..config import Config, Source
from .base import CheckResult, ParsedStatement, ParseError, StatementRow, check_statement
from .csv_parser import parse_csv, read_text

__all__ = [
    "CheckResult",
    "ParseError",
    "ParsedStatement",
    "StatementRow",
    "check_statement",
    "detect_source",
    "parse_file",
]

_KINDS = {".pdf": "pdf", ".csv": "csv", ".txt": "csv", ".tsv": "csv"}


def _head_text(path: Path, kind: str) -> str:
    try:
        if kind == "csv":
            return read_text(path)[:4000]
        import pdfplumber

        with pdfplumber.open(path) as pdf:
            return (pdf.pages[0].extract_text() or "") if pdf.pages else ""
    except Exception:  # an unreadable file simply matches no detect phrases
        return ""


def detect_source(cfg: Config, path: Path) -> Source:
    """Work out which source a file belongs to: folder, then name, then content."""
    kind = _KINDS.get(path.suffix.lower())
    if kind is None:
        raise ParseError(f"{path.name}: not a statement file (expected .pdf or .csv)")
    candidates = [s for s in cfg.sources if s.kind == kind]

    by_folder = [s for s in candidates if s.name == path.parent.name]
    if by_folder:
        return by_folder[0]

    name = path.name.lower()
    scored = [
        (max(len(p) for p in s.match if fnmatch(name, p.lower())), s)
        for s in candidates
        if any(fnmatch(name, p.lower()) for p in s.match)
    ]
    if scored:
        best = max(score for score, _ in scored)
        winners = [s for score, s in scored if score == best]
        if len(winners) == 1:
            return winners[0]

    with_detect = [s for s in candidates if s.detect]
    if with_detect:
        head = _head_text(path, kind).lower()
        hits = [s for s in with_detect if all(p.lower() in head for p in s.detect)]
        if len(hits) == 1:
            return hits[0]

    names = ", ".join(s.name for s in candidates) or "none configured"
    raise ParseError(
        f"{path.name}: cannot tell which source this is. Put it in a sub-folder named "
        f"after the source (inbox/<source>/) or rename it. {kind.upper()} sources: {names}"
    )


def parse_file(cfg: Config, path: Path, source: Source | None = None) -> list[ParsedStatement]:
    source = source or detect_source(cfg, path)
    if source.kind == "csv":
        return parse_csv(path, source)
    from .pdf_parser import parse_pdf

    return parse_pdf(path, source)
