"""WCAG AA and token-wiring contracts for the setup wizard status colours (#207)."""

from __future__ import annotations

import re
from pathlib import Path

TOKENS = Path("src/lookout/adapters/web/static/css/tokens.css")
PRIMITIVES = Path("src/lookout/adapters/web/static/css/primitives.css")
SETUP = Path("src/lookout/adapters/web/static/css/setup.css")

STATUS_PAIRS = ("success", "error", "loading")


def _root_block(tokens: str) -> str:
    match = re.search(r"(?m)^:root\s*\{([^{}]*)\}", tokens)
    assert match, "missing :root token block"
    return match.group(1)


def _dark_block(tokens: str) -> str:
    match = re.search(
        r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{\s*:root\s*\{([^{}]*)\}\s*\}",
        tokens,
    )
    assert match, "missing dark-mode :root token block"
    return match.group(1)


def _token(block: str, name: str) -> str:
    match = re.search(rf"--{re.escape(name)}:\s*(#[0-9a-fA-F]{{6}})\s*;", block)
    assert match, f"missing --{name} hex token"
    return match.group(1)


def _luminance(hex_color: str) -> float:
    channels = [int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(fg: str, bg: str) -> float:
    light, dark = _luminance(fg), _luminance(bg)
    return (max(light, dark) + 0.05) / (min(light, dark) + 0.05)


def _rule(css: str, selector: str) -> str:
    match = re.search(rf"(?m)^{re.escape(selector)}\s*\{{([^{{}}]*)\}}", css)
    assert match, f"missing CSS rule: {selector}"
    return match.group(1)


def test_setup_status_pairs_meet_wcag_aa_in_both_themes() -> None:
    """TR-13: success, error and loading pairs clear 4.5:1 in both themes."""
    tokens = TOKENS.read_text(encoding="utf-8")
    for theme, block in (("light", _root_block(tokens)), ("dark", _dark_block(tokens))):
        for tone in STATUS_PAIRS:
            fg = _token(block, f"status-{tone}-fg")
            bg = _token(block, f"status-{tone}-bg")
            ratio = _contrast(fg, bg)
            assert ratio >= 4.5, f"{theme} {tone}: {fg} on {bg} = {ratio:.2f}:1"


def test_status_pill_and_step_rules_use_dedicated_status_tokens() -> None:
    """TR-14: status surfaces reference the dedicated pairs, not category colours."""
    primitives = PRIMITIVES.read_text(encoding="utf-8")
    setup = SETUP.read_text(encoding="utf-8")

    for tone in STATUS_PAIRS:
        body = _rule(primitives, f".status-pill.{tone}")
        assert f"var(--status-{tone}-fg)" in body, tone
        assert f"var(--status-{tone}-bg)" in body, tone
        for legacy in ("--color-pet", "--color-threat", "--color-neutral"):
            assert legacy not in body, f".status-pill.{tone} still uses {legacy}"

    completed_num = _rule(setup, ".step-indicator.completed .step-num")
    assert "var(--status-success-fg)" in completed_num
    assert "var(--status-success-bg)" in completed_num

    error_region = _rule(setup, ".setup-error")
    assert "var(--status-error-fg)" in error_region
    assert "var(--status-error-bg)" in error_region

    indicator = _rule(setup, ".step-indicator")
    assert "var(--text-muted-aa)" in indicator
