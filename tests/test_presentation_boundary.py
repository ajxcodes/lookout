"""Presentation-boundary fitness tests (issue #174).

Reuses the CSS/JS scanners from the #173 class-coverage guard instead of
duplicating them. Four contracts are enforced:

* explicit cascade layers (tokens -> primitives -> components);
* token-only primitives/components (colour, spacing, radius);
* no new inline layout assignments from JS (legacy display debt frozen);
* domain/ports never reference web assets, CSS classes or markup.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import test_css_class_coverage as class_coverage
from test_css_class_coverage import (
    CSS_DIR,
    JS_DIR,
    STATIC,
    strip_css_comments,
    strip_js_comments,
)

# ---------------------------------------------------------------------------
# Design-system cascade layers
# ---------------------------------------------------------------------------

LAYER_ORDER_STATEMENT = "@layer tokens, primitives, components;"

LAYER_FILES = {
    "tokens.css": "tokens",
    "primitives.css": "primitives",
    "components.css": "components",
}


def iter_declarations(css: str) -> list[tuple[str, str]]:
    """Return ``(property, value)`` for declarations inside rule blocks.

    Brace-depth aware and comment stripped: at-rule preludes and selectors are
    consumed when their block opens, so only declarations reach the result.
    """
    text = strip_css_comments(css)
    declarations: list[tuple[str, str]] = []
    buffer: list[str] = []
    depth = 0

    def flush() -> None:
        raw = "".join(buffer).strip()
        if not raw or raw.startswith("@") or ":" not in raw:
            return
        prop, _, value = raw.partition(":")
        prop = prop.strip().lower()
        value = value.strip()
        if not prop or not value or "{" in prop or "}" in prop:
            return
        declarations.append((prop, value))

    for char in text:
        if char == "{":
            buffer.clear()
            depth += 1
        elif char == "}":
            if depth > 0:
                flush()
            buffer.clear()
            depth = max(0, depth - 1)
        elif char == ";":
            if depth > 0:
                flush()
            buffer.clear()
        else:
            buffer.append(char)

    return declarations


def top_level_layer_blocks(css: str) -> list[tuple[str, str]]:
    """Return ``(layer, body)`` for each top-level ``@layer <name> { ... }``."""
    text = strip_css_comments(css)
    blocks: list[tuple[str, str]] = []
    index = 0
    length = len(text)
    while index < length:
        match = re.search(r"@layer\s+([A-Za-z0-9_-]+)\s*\{", text[index:])
        if match is None:
            break
        body_start = index + match.end()
        depth = 1
        cursor = body_start
        while cursor < length and depth:
            if text[cursor] == "{":
                depth += 1
            elif text[cursor] == "}":
                depth -= 1
            cursor += 1
        blocks.append((match.group(1), text[body_start : cursor - 1]))
        index = cursor
    return blocks


def content_outside_layers(css: str) -> str:
    """Return any non-whitespace content left outside top-level layer blocks."""
    text = strip_css_comments(css)
    remainder: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        match = re.search(r"@layer\s+[A-Za-z0-9_-]+\s*\{", text[index:])
        if match is None:
            remainder.append(text[index:])
            break
        remainder.append(text[index : index + match.start()])
        body_start = index + match.end()
        depth = 1
        cursor = body_start
        while cursor < length and depth:
            if text[cursor] == "{":
                depth += 1
            elif text[cursor] == "}":
                depth -= 1
            cursor += 1
        index = cursor
    return "".join(remainder).strip()


def custom_properties(name: str) -> list[str]:
    """Return the ``--*`` custom property names declared in a CSS file."""
    text = (CSS_DIR / name).read_text(encoding="utf-8")
    return sorted({prop for prop, _value in iter_declarations(text) if prop.startswith("--")})


def referenced_tokens(name: str) -> set[str]:
    """Return every ``var(--token)`` name referenced by a CSS file."""
    text = strip_css_comments((CSS_DIR / name).read_text(encoding="utf-8"))
    return set(re.findall(r"var\(\s*(--[A-Za-z0-9_-]+)", text))


# ---------------------------------------------------------------------------
# Token-only lint (colour, spacing, radius)
# ---------------------------------------------------------------------------

_COLOR_LITERAL = re.compile(r"#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)|hsla?\([^)]*\)")
_LENGTH_LITERAL = re.compile(r"(?<![\w-])(-?\d*\.?\d+)(px|rem|em|pt|vh|vw)\b")
_SPACING_EXACT = frozenset({"gap", "row-gap", "column-gap"})
_SPACING_PREFIXES = ("padding", "margin")
_RADIUS_PROPERTIES = frozenset({"border-radius"})


def _is_spacing_property(prop: str) -> bool:
    return prop in _SPACING_EXACT or prop.startswith(_SPACING_PREFIXES)


def token_violations_from_text(css: str) -> list[tuple[str, str]]:
    """Return ``(property, literal)`` for raw colour/spacing/radius values."""
    violations: list[tuple[str, str]] = []
    for prop, value in iter_declarations(css):
        if prop.startswith("--"):
            # Components may not declare tokens; surface the declaration itself.
            violations.append((prop, value))
            continue
        for match in _COLOR_LITERAL.finditer(value):
            violations.append((prop, match.group(0)))
        if _is_spacing_property(prop) or prop in _RADIUS_PROPERTIES:
            for match in _LENGTH_LITERAL.finditer(value):
                if float(match.group(1)) == 0:
                    continue
                violations.append((prop, match.group(0)))
    return sorted(violations)


def token_violations(name: str) -> list[tuple[str, str]]:
    return token_violations_from_text((CSS_DIR / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# No-inline-layout lint
# ---------------------------------------------------------------------------

# Frozen by issue #174: the legacy `style.display` toggles that predate the
# state-class migration. Each toggle restores an element-specific display value
# (none -> flex/block), so they are frozen per file rather than blindly moved to
# a `hidden` attribute, which would change behaviour.
INLINE_LAYOUT_DEBT: dict[tuple[str, str], int] = {
    ("app.js", "display"): 46,
    ("components/event-player.js", "display"): 17,
    ("components/live-grid.js", "display"): 16,
    ("components/live-player.js", "display"): 15,
    ("components/provider-auth-card.js", "display"): 8,
    ("components/scrubber.js", "display"): 2,
    ("components/settings-modal.js", "display"): 15,
    ("components/zoom-controller.js", "display"): 4,
    ("setup-wizard.js", "display"): 4,
}

# Dynamic geometry that genuinely belongs in JS: computed dimensions/positions
# cannot be expressed as a static class. Every entry needs a documented reason.
DYNAMIC_INLINE_ALLOWLIST: dict[tuple[str, str], int] = {
    ("components/acoustic-canvas.js", "width"): 1,
    ("components/scrubber.js", "left"): 3,
    ("components/settings-modal.js", "width"): 3,
    ("components/timeline.js", "maxHeight"): 1,
    ("components/timeline.js", "overflowY"): 1,
    ("components/zoom-controller.js", "transform"): 2,
    ("components/zoom-controller.js", "transformOrigin"): 1,
}

DYNAMIC_INLINE_REASONS: dict[tuple[str, str], str] = {
    ("components/acoustic-canvas.js", "width"): "VU meter level is a computed percentage.",
    (
        "components/scrubber.js",
        "left",
    ): "Playhead and tooltip positions are computed percentages/pixels.",
    ("components/settings-modal.js", "width"): "Storage quota fill is a computed percentage.",
    (
        "components/timeline.js",
        "maxHeight",
    ): "Scroll container height is measured from the viewport.",
    (
        "components/timeline.js",
        "overflowY",
    ): "Scroll container behaviour flips with the measured height.",
    (
        "components/zoom-controller.js",
        "transform",
    ): "Pan/zoom matrix is computed from pointer deltas.",
    (
        "components/zoom-controller.js",
        "transformOrigin",
    ): "Zoom anchor point is computed from the pointer.",
}

# Everything the issue names, plus the union of both registers. Properties that
# only paint (color, background, fontSize, cursor, ...) are deliberately absent.
_BANNED_EXACT = frozenset(
    {
        "cssText",
        "display",
        "position",
        "top",
        "right",
        "bottom",
        "left",
        "order",
        "float",
        "width",
        "height",
        "minWidth",
        "maxWidth",
        "minHeight",
        "maxHeight",
        "transform",
        "transformOrigin",
        "borderRadius",
        "gap",
        "rowGap",
        "columnGap",
    }
)
_BANNED_PREFIXES = ("margin", "padding", "inset", "flex", "grid", "align", "justify", "overflow")

_STYLE_ASSIGN = re.compile(r"\.style\.([A-Za-z][\w]*)\s*=(?!=)")
_STYLE_SET_PROPERTY = re.compile(r"""\.style\.setProperty\(\s*["']([^"']+)["']""")


def _is_banned_layout_property(prop: str) -> bool:
    return prop in _BANNED_EXACT or prop.startswith(_BANNED_PREFIXES)


def scan_inline_layout(source: str) -> dict[str, int]:
    """Count layout-affecting inline style writes in a JS source string."""
    text = strip_js_comments(source)
    counts: dict[str, int] = {}

    def record(prop: str) -> None:
        if _is_banned_layout_property(prop):
            counts[prop] = counts.get(prop, 0) + 1

    for match in _STYLE_ASSIGN.finditer(text):
        record(match.group(1))
    for match in _STYLE_SET_PROPERTY.finditer(text):
        prop = match.group(1)
        if prop.startswith("--"):
            continue
        record(prop)
    return counts


def inline_layout_inventory() -> dict[tuple[str, str], int]:
    """Return ``(path relative to JS_DIR, property) -> count`` for the tree."""
    inventory: dict[tuple[str, str], int] = {}
    for path in sorted(JS_DIR.rglob("*.js")):
        relative = path.relative_to(JS_DIR).as_posix()
        for prop, count in scan_inline_layout(path.read_text(encoding="utf-8")).items():
            if count:
                inventory[(relative, prop)] = count
    return inventory


# ---------------------------------------------------------------------------
# Asset / presentation boundary lint (domain + ports)
# ---------------------------------------------------------------------------

_WEB_ADAPTER = "lookout.adapters.web"
_STATIC_MARKERS = ("static/", "static\\", "web/static", "adapters/web", "?v=")
_ASSET_FILENAME = re.compile(
    r"[A-Za-z0-9_-]+\.(?:css|js|html|ico|woff2?|ttf|png|jpe?g|gif|svg|webp|mp4|webm)$",
    re.IGNORECASE,
)
_MARKUP_MARKERS = ('class="', "className", "classList", "style=")
_MOCK_PREFIX = "/mock/"


def _is_web_adapter_import(module: str) -> bool:
    return module == _WEB_ADAPTER or module.startswith(f"{_WEB_ADAPTER}.")


def _is_import_module_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "import_module"
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "import_module"
        and isinstance(func.value, ast.Name)
        and func.value.id == "importlib"
    )


def _string_violations(value: str) -> list[str]:
    if any(marker in value for marker in _STATIC_MARKERS):
        return [f"static asset reference: {value}"]
    if value.startswith(_MOCK_PREFIX):
        return []
    findings: list[str] = []
    if _ASSET_FILENAME.fullmatch(value):
        findings.append(f"presentation asset: {value}")
    if any(marker in value for marker in _MARKUP_MARKERS):
        findings.append(f"markup construct: {value}")
    return findings


def asset_boundary_violations(source: str) -> list[str]:
    """Return asset/presentation-boundary violations in a Python source string."""
    tree = ast.parse(source)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_web_adapter_import(alias.name):
                    violations.append(f"web adapter import: {_WEB_ADAPTER}")
        elif isinstance(node, ast.ImportFrom):
            if node.module and _is_web_adapter_import(node.module):
                violations.append(f"web adapter import: {_WEB_ADAPTER}")
        elif (
            isinstance(node, ast.Call)
            and _is_import_module_call(node)
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and _is_web_adapter_import(node.args[0].value)
        ):
            violations.append(f"web adapter import: {_WEB_ADAPTER}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            violations.extend(_string_violations(node.value))
    return sorted(violations)


def asset_boundary_violations_in_tree() -> list[str]:
    """Scan every domain and ports module for presentation-boundary leaks."""
    lookout_root = STATIC.parents[2]
    findings: list[str] = []
    for package in ("domain", "ports"):
        for path in sorted((lookout_root / package).rglob("*.py")):
            relative = path.relative_to(lookout_root).as_posix()
            for message in asset_boundary_violations(path.read_text(encoding="utf-8")):
                findings.append(f"{relative}: {message}")
    return findings


def _css(name: str) -> str:
    return (CSS_DIR / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Layer tests
# ---------------------------------------------------------------------------


def test_entry_stylesheets_declare_layer_order() -> None:
    for name in ("viewer.css", "setup.css"):
        text = _css(name)
        assert LAYER_ORDER_STATEMENT in text, name
        assert text.index(LAYER_ORDER_STATEMENT) < text.index("@import"), name


def test_design_system_files_are_wrapped_in_their_layer() -> None:
    for name, layer in LAYER_FILES.items():
        text = _css(name)
        blocks = top_level_layer_blocks(text)
        assert len(blocks) == 1, name
        assert blocks[0][0] == layer, name
        assert blocks[0][1].strip(), name
        assert content_outside_layers(text) == "", name


def test_design_system_layers_do_not_redeclare_tokens() -> None:
    assert custom_properties("primitives.css") == []
    assert custom_properties("components.css") == []


def test_design_system_layers_only_use_tokens_defined_in_tokens_css() -> None:
    used = referenced_tokens("primitives.css") | referenced_tokens("components.css")
    defined = set(custom_properties("tokens.css"))
    assert sorted(used - defined) == []


def test_components_and_primitives_have_no_raw_token_values() -> None:
    assert token_violations("primitives.css") + token_violations("components.css") == []


def test_token_only_lint_reports_raw_color_spacing_and_radius() -> None:
    assert sorted(
        token_violations_from_text(".x { color: #fff; padding: 8px; border-radius: 4px; }")
    ) == [("border-radius", "4px"), ("color", "#fff"), ("padding", "8px")]


def test_token_only_lint_allows_zero_percentages_vars_and_media_queries() -> None:
    assert (
        token_violations_from_text(
            "@media (max-width: 640px) { .x { margin: 0; padding: 0; "
            "border-radius: 100%; color: var(--text-main); } }"
        )
        == []
    )


# ---------------------------------------------------------------------------
# Inline-layout tests
# ---------------------------------------------------------------------------


def test_no_undeclared_inline_layout_assignments() -> None:
    assert inline_layout_inventory() == {**INLINE_LAYOUT_DEBT, **DYNAMIC_INLINE_ALLOWLIST}
    assert {prop for (_file, prop) in INLINE_LAYOUT_DEBT} == {"display"}


def test_dynamic_inline_allowlist_entries_have_documented_reasons() -> None:
    assert set(DYNAMIC_INLINE_ALLOWLIST) == set(DYNAMIC_INLINE_REASONS)
    assert all(reason.strip() for reason in DYNAMIC_INLINE_REASONS.values())


def test_inline_layout_scanner_flags_new_display_and_padding() -> None:
    assert scan_inline_layout("el.style.display = 'none';\nel.style.padding = '8px';") == {
        "display": 1,
        "padding": 1,
    }


def test_setup_camera_rows_are_class_styled() -> None:
    setup_css = _css("setup.css")
    setup_js = (JS_DIR / "setup-wizard.js").read_text(encoding="utf-8")
    assert "setup-camera-row" in setup_css
    assert "setup-camera-remove" in setup_css
    assert "item.style.padding" not in setup_js
    assert "item.style.display" not in setup_js


def test_timeline_empty_state_is_class_styled() -> None:
    components_css = _css("components.css")
    timeline_js = (JS_DIR / "components/timeline.js").read_text(encoding="utf-8")
    assert "timeline-empty-message" in components_css
    assert "emptyCard.style.padding" not in timeline_js


def test_page_layer_owns_specificity_sensitive_override() -> None:
    assert ".provenance-chip.tier3" in _css("viewer.css")
    assert ".provenance-chip.tier3" not in _css("components.css")


# ---------------------------------------------------------------------------
# Asset / presentation boundary tests
# ---------------------------------------------------------------------------


def test_domain_and_ports_do_not_reference_web_assets() -> None:
    assert asset_boundary_violations_in_tree() == []


def test_asset_boundary_scanner_flags_static_css_reference() -> None:
    assert asset_boundary_violations('ASSET = "static/css/tokens.css"') == [
        "static asset reference: static/css/tokens.css"
    ]


def test_asset_boundary_scanner_flags_web_adapter_import() -> None:
    assert asset_boundary_violations("from lookout.adapters.web.app import create_app") == [
        "web adapter import: lookout.adapters.web"
    ]


def test_asset_boundary_scanner_allows_mock_media_data_uris() -> None:
    assert asset_boundary_violations('SNAP = "/mock/snapshots/porch.jpg"') == []
    assert asset_boundary_violations('SNAP = f"/mock/snapshots/{cam}.jpg"') == []


def test_presentation_guard_reuses_173_helpers() -> None:
    assert strip_css_comments is class_coverage.strip_css_comments
    assert strip_js_comments is class_coverage.strip_js_comments


# ---------------------------------------------------------------------------
# Documentation
# ---------------------------------------------------------------------------


def test_architecture_guide_documents_presentation_boundary() -> None:
    guide = (Path(__file__).parents[1] / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "## 7. Presentation Boundary" in guide
    assert "tests/test_presentation_boundary.py" in guide
