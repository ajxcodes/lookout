"""Regression guard: every rendered CSS class has a reachable stylesheet rule.

The guard resolves each page's rendered classes from its HTML plus the actual
ES-module import graph, resolves each page's reachable CSS through ``@import``,
and fails when a rendered class has no rule. Two explicit escape hatches keep
the check honest:

* ``JS_ONLY_HOOKS`` — attributes/classes that exist only as JavaScript hooks or
  as aliases of a shared primitive (documented below).
* ``DYNAMIC_CLASS_CONTRACTS`` — the finite value sets behind interpolated class
  names (``density-${density}``, ``is-${statusTone(x)}``, ...). These are
  verified against real rules instead of being deleted.
"""

from __future__ import annotations

import re
from pathlib import Path

STATIC = Path(__file__).parents[1] / "src/lookout/adapters/web/static"
CSS_DIR = STATIC / "css"
JS_DIR = STATIC / "js"

PAGES = {
    "index.html": STATIC / "js/app.js",
    "setup.html": STATIC / "js/setup-wizard.js",
}

PAGE_STYLESHEETS = {
    "index.html": CSS_DIR / "viewer.css",
    "setup.html": CSS_DIR / "setup.css",
}

# Classes that are intentionally not styled by their own rule:
# * notification_event_types — legacy alias kept on #cs-cam-event-types so old
#   selectors keep matching; the element is styled by .cs-cam-event-types.
# * entity-emoji-input — the existing entity-editor selector; styled by the
#   shared .emoji-input rule (kept for the entity-catalog UI contract).
JS_ONLY_HOOKS = frozenset({"notification_event_types", "entity-emoji-input"})

# Interpolated class values -> the literal classes they can produce. Keys are
# the normalized expression name (``this.density`` -> ``density``); with a
# prefix (``density-${density}``) the value is appended to that prefix.
DYNAMIC_CLASS_CONTRACTS: dict[str, frozenset[str]] = {
    "pillClass": frozenset(
        {
            "unknown",
            "resident",
            "courier",
            "food",
            "pet_elimination",
            "pet",
            "threat",
            "audio",
            "manual_capture",
        }
    ),
    "type": frozenset({"success", "error", "loading"}),
    "provider": frozenset({"ring", "wyze", "generic"}),
    "streamMode": frozenset({"live_rtc", "on_demand"}),
    "statusTone": frozenset({"success", "warning", "error", "muted"}),
    # Native discovery state machine (`_setState`): `idle` renders the base
    # class only; the four non-idle states append `is-<state>`.
    "state": frozenset({"loading", "empty", "error", "success"}),
    "deviceTone": frozenset({"is-online", "is-offline", "is-unknown"}),
    "cssTier": frozenset({"none", "high", "elevated", "low"}),
    "density": frozenset({"auto", "1-col", "2-col", "3-col", "4-col"}),
    "acousticMode": frozenset({"overlay", "below", "hidden", "collapsed"}),
    "classes": frozenset({"input-control", "emoji-input", "entity-emoji-input", "cam-notif-icon"}),
    "extra": frozenset({"entity-emoji-input", "cam-notif-icon"}),
}

_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_JS_LINE_COMMENT = re.compile(r"(?m)^\s*//.*$")
_CLASS_NAME = re.compile(r"""className\s*=\s*(`[^`]*`|"[^"]*"|'[^']*')""")
# Ternary `className` assignments (``className = cond ? "a" : `b ${x}` ``) are
# not matched by ``_CLASS_NAME`` because the right-hand side starts with the
# condition, not a quote. Parse both branches so state-tone classes are never
# silently invisible to the guard.
_CLASS_NAME_TERNARY = re.compile(
    r"""className\s*=\s*[^;?]*\?\s*(`[^`]*`|"[^"]*"|'[^']*')"""
    r"""\s*:\s*(`[^`]*`|"[^"]*"|'[^']*')"""
)
_CLASSLIST = re.compile(r"classList\.(?:add|remove|toggle)\(([^)]*)\)")
_QUOTED = re.compile(r"""["']([^"']*)["']""")
_CSS_CLASS = re.compile(r"\.([A-Za-z_-][A-Za-z0-9_-]*)")
_IMPORT = re.compile(r"""(?:from|import)\s*["']([^"']+)["']""")
_PLACEHOLDER = "\x00"


def strip_css_comments(text: str) -> str:
    return _CSS_COMMENT.sub("", text)


def strip_js_comments(text: str) -> str:
    return _JS_LINE_COMMENT.sub("", _CSS_COMMENT.sub("", text))


def extract_class_attrs(text: str) -> list[str]:
    """Return every ``class="..."`` value, tolerating quoted ``${...}`` branches."""
    values: list[str] = []
    for match in re.finditer(r"class\s*=\s*", text):
        index = match.end()
        if index >= len(text) or text[index] not in "\"'`":
            continue
        quote = text[index]
        index += 1
        buffer: list[str] = []
        depth = 0
        while index < len(text):
            char = text[index]
            if depth == 0 and char == quote:
                break
            if char == "$" and index + 1 < len(text) and text[index + 1] == "{":
                depth += 1
                buffer.append("${")
                index += 2
                continue
            if depth > 0:
                if char == "{":
                    depth += 1
                elif char == "}":
                    depth -= 1
            buffer.append(char)
            index += 1
        values.append("".join(buffer))
    return values


def css_classes(text: str) -> set[str]:
    return set(_CSS_CLASS.findall(strip_css_comments(text)))


def _split_expressions(raw: str) -> tuple[str, list[str]]:
    """Replace ``${expr}`` with placeholders; return (skeleton, expressions)."""
    out: list[str] = []
    expressions: list[str] = []
    index = 0
    while True:
        start = raw.find("${", index)
        if start == -1:
            out.append(raw[index:])
            break
        out.append(raw[index:start])
        depth = 0
        end = start + 1
        while end < len(raw):
            char = raw[end]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    break
            end += 1
        expression = raw[start + 2 : end]
        expressions.append(expression)
        out.append(f"{_PLACEHOLDER}{len(expressions) - 1}{_PLACEHOLDER}")
        index = end + 1
    return "".join(out), expressions


def _expression_key(expression: str) -> str:
    text = expression.strip()
    if "(" in text:
        text = text.split("(", 1)[0]
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    return text.strip()


def class_tokens(raw: str) -> tuple[set[str], set[str], set[str]]:
    """Return (literal classes, dynamic classes, unresolved expressions)."""
    skeleton, expressions = _split_expressions(raw)
    literals: set[str] = set()
    dynamic: set[str] = set()
    unresolved: set[str] = set()

    for token in skeleton.split():
        if _PLACEHOLDER not in token:
            if re.fullmatch(r"[A-Za-z0-9_-]+", token):
                literals.add(token)
            continue
        # Literal string branches inside the interpolation are real classes.
        for index, expression in enumerate(expressions):
            if f"{_PLACEHOLDER}{index}{_PLACEHOLDER}" not in token:
                continue
            branches = _QUOTED.findall(expression)
            if branches:
                for branch in branches:
                    for name in branch.split():
                        if re.fullmatch(r"[A-Za-z0-9_-]+", name):
                            literals.add(name)
                continue
            key = _expression_key(expression)
            values = DYNAMIC_CLASS_CONTRACTS.get(key)
            if values is None:
                unresolved.add(key or expression)
                continue
            prefix = token.split(_PLACEHOLDER, 1)[0]
            for value in values:
                dynamic.add(f"{prefix}{value}")

    return literals, dynamic, unresolved


def rendered_classes(text: str, *, is_js: bool) -> tuple[set[str], set[str], set[str]]:
    literals: set[str] = set()
    dynamic: set[str] = set()
    unresolved: set[str] = set()

    for raw in extract_class_attrs(text):
        if not raw:
            continue
        toks = class_tokens(raw)
        literals |= toks[0]
        dynamic |= toks[1]
        unresolved |= toks[2]

    if is_js:
        for match in _CLASS_NAME.finditer(text):
            raw = match.group(1)
            raw = raw[1:-1] if raw[:1] in "`\"'" else raw
            toks = class_tokens(raw)
            literals |= toks[0]
            dynamic |= toks[1]
            unresolved |= toks[2]
        for match in _CLASS_NAME_TERNARY.finditer(text):
            for branch in match.groups():
                raw = branch[1:-1] if branch[:1] in "`\"'" else branch
                toks = class_tokens(raw)
                literals |= toks[0]
                dynamic |= toks[1]
                unresolved |= toks[2]
        for match in _CLASSLIST.finditer(text):
            for quoted in _QUOTED.findall(match.group(1)):
                for name in quoted.split():
                    if re.fullmatch(r"[A-Za-z0-9_-]+", name):
                        literals.add(name)

    return literals, dynamic, unresolved


def _resolve_imports(entry: Path) -> set[Path]:
    """Follow relative ES-module imports from ``entry``."""
    seen: set[Path] = set()
    queue = [entry]
    while queue:
        current = queue.pop()
        if current in seen or not current.exists():
            continue
        seen.add(current)
        text = strip_js_comments(current.read_text(encoding="utf-8"))
        for spec in _IMPORT.findall(text):
            if not spec.startswith("."):
                continue
            target = (current.parent / spec).resolve()
            if target.exists():
                queue.append(target)
    return seen


def reachable_css(path: Path) -> set[Path]:
    seen: set[Path] = set()
    queue = [path]
    while queue:
        current = queue.pop()
        if current in seen or not current.exists():
            continue
        seen.add(current)
        text = strip_css_comments(current.read_text(encoding="utf-8"))
        for spec in _IMPORT.findall(text):
            if not spec.startswith("."):
                continue
            target = (current.parent / spec).resolve()
            if target.exists():
                queue.append(target)
    return seen


def all_css_text() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(CSS_DIR.glob("*.css")))


def all_css_classes() -> set[str]:
    return set(_CSS_CLASS.findall(strip_css_comments(all_css_text())))


_AT_IMPORT = re.compile(r"@import\s+[^;]+;")


def defined_class_names() -> set[str]:
    """Class names declared by real CSS (not ``@import`` path fragments)."""
    return set(_CSS_CLASS.findall(_AT_IMPORT.sub("", strip_css_comments(all_css_text()))))


def unresolved_imports() -> list[str]:
    missing: list[str] = []
    for path in sorted(CSS_DIR.glob("*.css")):
        text = strip_css_comments(path.read_text(encoding="utf-8"))
        for spec in _IMPORT.findall(text):
            if not spec.startswith("."):
                continue
            if not (path.parent / spec).exists():
                missing.append(f"{path.name}: {spec}")
    return missing


def _page_sources(page: str) -> tuple[set[str], set[str], set[str]]:
    literals: set[str] = set()
    dynamic: set[str] = set()
    unresolved: set[str] = set()

    html_path = STATIC / page
    html = strip_js_comments(html_path.read_text(encoding="utf-8"))
    html = re.sub(r"<!--.*?-->", "", html, flags=re.S)
    toks = rendered_classes(html, is_js=False)
    literals |= toks[0]
    dynamic |= toks[1]
    unresolved |= toks[2]

    for module in _resolve_imports(PAGES[page]):
        text = strip_js_comments(module.read_text(encoding="utf-8"))
        toks = rendered_classes(text, is_js=True)
        literals |= toks[0]
        dynamic |= toks[1]
        unresolved |= toks[2]
    return literals, dynamic, unresolved


def _page_stylesheet(page: str) -> Path:
    return PAGE_STYLESHEETS[page]


def missing_for(page: str) -> list[str]:
    literals, dynamic, _unresolved = _page_sources(page)
    stylesheets: set[Path] = set()
    for sheet in reachable_css(_page_stylesheet(page)):
        stylesheets.add(sheet)
    css_text = "\n".join(sheet.read_text(encoding="utf-8") for sheet in stylesheets)
    defined = css_classes(css_text)
    rendered = (literals | dynamic) - JS_ONLY_HOOKS
    return sorted(rendered - defined)


def missing_from_sources(*, html: str, js: str, css: str) -> list[str]:
    literals: set[str] = set()
    dynamic: set[str] = set()
    for text, is_js in ((html, False), (js, True)):
        toks = rendered_classes(text, is_js=is_js)
        literals |= toks[0]
        dynamic |= toks[1]
    defined = css_classes(css)
    return sorted((literals | dynamic) - JS_ONLY_HOOKS - defined)


def unresolved_dynamic_classes() -> list[str]:
    classes = all_css_classes()
    unresolved: set[str] = set()
    for page in PAGES:
        _literals, dynamic, expressions = _page_sources(page)
        unresolved |= expressions
        for name in dynamic - JS_ONLY_HOOKS:
            if name not in classes:
                unresolved.add(name)
    return sorted(unresolved)


def test_every_rendered_class_has_a_reachable_stylesheet_rule() -> None:
    assert missing_for("index.html") == [] and missing_for("setup.html") == []


def test_dynamic_class_contracts_resolve_to_rules() -> None:
    assert sorted(unresolved_dynamic_classes()) == []


def test_guard_reports_a_synthetic_missing_class() -> None:
    assert missing_from_sources(
        html='<div class="ghost-class"></div>',
        js="",
        css=".real-class {}",
    ) == ["ghost-class"]


# Finite native-discovery status tone contract. ``_setState`` renders exactly
# one of these tone classes for each non-idle state, so dropping its rule must
# fail the guard instead of silently leaving the live region unstyled.
DISCOVERY_STATUS_TONES = ("is-loading", "is-empty", "is-error", "is-success")


def test_discovery_status_tone_contract_is_rendered_and_rule_guarded() -> None:
    discovery_js = (JS_DIR / "components/native-discovery.js").read_text(encoding="utf-8")
    components = (CSS_DIR / "components.css").read_text(encoding="utf-8")

    literals, dynamic, _unresolved = rendered_classes(discovery_js, is_js=True)
    rendered = literals | dynamic
    for tone in DISCOVERY_STATUS_TONES:
        assert tone in rendered, f"{tone} is not rendered by native-discovery.js"
        assert f".native-discovery-status.{tone}" in components, tone

    # Simulated drift: removing either tone rule makes it a reported class.
    for tone in ("is-loading", "is-empty"):
        stripped = components.replace(
            f".native-discovery-status.{tone} {{",
            ".native-discovery-status.is-dropped {",
        )
        assert tone not in css_classes(stripped)
        assert tone in missing_from_sources(html="", js=discovery_js, css=stripped)


def test_shared_layers_are_imported_by_both_pages_and_primitives_are_defined_once() -> None:
    viewer_text = (CSS_DIR / "viewer.css").read_text(encoding="utf-8")
    setup_text = (CSS_DIR / "setup.css").read_text(encoding="utf-8")
    primitives_text = (CSS_DIR / "primitives.css").read_text(encoding="utf-8")

    assert (
        '@import "./primitives.css";' in viewer_text
        and '@import "./components.css";' in viewer_text
        and '@import "./primitives.css";' in setup_text
        and '@import "./components.css";' in setup_text
        and primitives_text.count(".btn {") == 1
        and all(
            primitives_text.count(f".{name} {{") == 1
            for name in (
                "input-control",
                "emoji-input",
                "status-pill",
                "dropzone",
                "badge",
                "text-muted",
            )
        )
        and ".btn {" not in viewer_text
        and ".btn {" not in setup_text
    )


def test_dead_rules_removed_and_every_import_resolves() -> None:
    all_css = all_css_text()
    assert (
        ".live-pulse" not in all_css
        and "@keyframes pulse {" not in all_css
        and ".form-textarea" not in all_css
        and unresolved_imports() == []
    )


def test_no_unreferenced_css_classes() -> None:
    """Every declared class is rendered by a page or documented as a JS hook."""
    rendered: set[str] = set()
    for page in PAGES:
        literals, dynamic, _unresolved = _page_sources(page)
        rendered |= literals | dynamic
    unreferenced = sorted(defined_class_names() - rendered - JS_ONLY_HOOKS)
    assert unreferenced == []
