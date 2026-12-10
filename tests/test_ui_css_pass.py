"""Source-level assertions for the 0.8.6 whole-app UI/CSS pass."""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).parents[1]
PACKAGE_VERSION = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))["version"]

STATIC = Path(__file__).parents[1] / "src/lookout/adapters/web/static"
CSS_DIR = STATIC / "css"
JS_DIR = STATIC / "js"

INDEX = STATIC / "index.html"
SETUP = STATIC / "setup.html"

# Classes that previously carried inline layout styles and must now be styled
# from CSS instead of style=/style.cssText.
INLINE_CLASSES = (
    "provider-auth-card",
    "provider-auth-modal-backdrop",
    "provider-auth-modal-box",
    "provider-auth-guidance",
    "provider-auth-badge",
    "settings-nav",
    "dropdown-item",
    "reset-option",
    "add-camera-menu-wrapper",
    "add-camera-dropdown",
    "timeline-section-header",
    "cs-cam-event-types",
)

# Classes the audit found rendered with no rule at all.
MISSING_UTILITIES = (
    "text-muted",
    "badge",
    "warning-text",
    "duration-timer",
    "metric-item",
    "readout-value",
    "tier-stats",
    "tier-title",
    "focus-clock-local",
    "cam-name",
    "cam-icon",
    "grid-empty-message",
    "tile-controls",
    "meta-camera",
    "meta-time",
    "meta-category",
    "meta-entities",
    "meta-time-local",
    "camera-management-controls",
    "auth-required-badge",
    "camera-notification-card",
    "camera-ha-section",
    "settings-section",
    "settings-section-title",
    "input-control",
    "thumb-wrap",
    "timeline-load-more-sentinel",
    "video-zoom-badge",
    "zoom-text",
    # Issue #208: settings tablist/panel + provider card menu classes.
    "settings-tab",
    "settings-panel",
    "settings-panel-status",
    "setting-feedback",
    "provider-auth-card-menu",
    "provider-auth-card-menu-toggle",
    "provider-auth-card-menu-items",
)


def all_css() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(CSS_DIR.glob("*.css")))


def has_class_rule(css: str, name: str) -> bool:
    return re.search(rf"(?<![\w-])\.{re.escape(name)}(?![\w-])", css) is not None


def _slice(html: str, start_id: str, end_id: str) -> str:
    start = html.index(f'id="{start_id}"')
    end = html.index(f'id="{end_id}"', start)
    return html[start:end]


def test_admin_discovery_mount_lives_in_camera_management() -> None:
    index_html = INDEX.read_text(encoding="utf-8")
    camera_management = _slice(index_html, "section-cameras", "section-integrations")
    integrations = _slice(index_html, "section-integrations", "section-storage")

    assert (
        'id="native-discovery-panel"' in camera_management
        and 'id="native-discovery-panel"' not in integrations
        and 'href="#section-cameras"' in index_html
        and "Camera Management" in index_html
    )


def test_setup_wizard_keeps_the_discovery_mount() -> None:
    setup_html = SETUP.read_text(encoding="utf-8")
    setup_wizard_js = (JS_DIR / "setup-wizard.js").read_text(encoding="utf-8")
    setup_css = (CSS_DIR / "setup.css").read_text(encoding="utf-8")

    assert (
        setup_html.count('id="native-discovery-panel"') == 1
        and "NativeDiscoveryPanel" in setup_wizard_js
        and '@import "./components.css";' in setup_css
    )


def test_provider_auth_inline_layout_styles_moved_to_css() -> None:
    css = all_css()
    auth_js = (JS_DIR / "components/provider-auth-card.js").read_text(encoding="utf-8")

    assert (
        ".provider-auth-card {" in css
        and ".provider-auth-modal-backdrop {" in css
        and ".provider-auth-modal-box {" in css
        and 'card.style.border = "1px solid var(--border-subtle)"' not in auth_js
        and 'box.style.background = "#1e293b"' not in auth_js
    )


def test_listed_inline_styled_classes_and_missing_utilities_have_rules() -> None:
    css = all_css()
    assert all(has_class_rule(css, name) for name in INLINE_CLASSES + MISSING_UTILITIES)


def test_cache_buster_contract_stays_three_tokens() -> None:
    index_html = INDEX.read_text(encoding="utf-8")
    assert index_html.count(f"?v={PACKAGE_VERSION}") == 3 and index_html.count("?v=") == 3


def test_one_shared_emoji_renderer_is_used_by_entities_cameras_and_discovery() -> None:
    emoji_js = (JS_DIR / "utils/emoji.js").read_text(encoding="utf-8")
    discovery_js = (JS_DIR / "components/native-discovery.js").read_text(encoding="utf-8")
    settings_js = (JS_DIR / "components/settings-modal.js").read_text(encoding="utf-8")

    assert (
        "createEmojiInput" in emoji_js
        and "emojiInputMarkup" in emoji_js
        and "createEmojiInput" in discovery_js
        and "emojiInputMarkup" in settings_js
        and "native-device-emoji" in discovery_js
        and "entity-emoji-input" in settings_js
    )
