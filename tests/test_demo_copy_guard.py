"""TR-1/TR-2: production sources stay free of demo copy and generic empty text.

Scans shipped Python, JavaScript, HTML, and CSS under ``src/lookout``. Test
fixtures are intentionally out of scope: they may name a household pet or
vehicle to exercise catalog matching.
"""

from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "lookout"
SUFFIXES = {".py", ".js", ".html", ".css"}

DEMO_COPY = re.compile(r"(Mochi|Pooping|Civic|Honda|Event poster|[ \t]\(ms\))")
GENERIC_EMPTY_STATE = re.compile(
    r"(No events match current filter|No camera feeds selected in Live Grid)"
)


def _production_sources() -> list[Path]:
    return sorted(path for path in SRC.rglob("*") if path.is_file() and path.suffix in SUFFIXES)


def _offenders(pattern: re.Pattern[str]) -> list[str]:
    hits: list[str] = []
    for path in _production_sources():
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if pattern.search(line):
                hits.append(f"{path.relative_to(SRC)}:{line_number}: {line.strip()}")
    return hits


def test_production_sources_have_no_demo_copy() -> None:
    """TR-1: no demo names, placeholder alt text, or stray ``(ms)`` fragments."""
    assert _offenders(DEMO_COPY) == []


def test_production_sources_have_no_generic_empty_state_literals() -> None:
    """TR-2: the one-size empty messages are gone in favour of specific states."""
    assert _offenders(GENERIC_EMPTY_STATE) == []
