"""Source-level assertions for the entity catalog editor in the settings modal."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_JS_DIR = ROOT / "src/lookout/adapters/web/static/js"
_INDEX = ROOT / "src/lookout/adapters/web/static/index.html"


def test_settings_modal_entity_edit_and_emoji() -> None:
    """TR-8 (AC3/AC5): the settings modal renders stored emoji and offers inline Edit."""
    js = (_JS_DIR / "components" / "settings-modal.js").read_text(encoding="utf-8")

    # Stored emoji is rendered, with a type-default fallback map.
    assert "ent.emoji" in js
    assert "defaultEmoji" in js

    # Inline edit controls for both name and emoji, plus an Edit action.
    assert "Edit" in js
    assert "entity-edit" in js
    assert "entity-emoji-input" in js
    assert "entity-name-input" in js

    # Saving POSTs the full payload (including emoji) to the entity upsert endpoint.
    assert 'resolveUrl("/api/entities")' in js
    assert "emoji: emoji" in js

    # The list refreshes after a successful save.
    assert "await this.loadEntities()" in js


# TR-10
def test_entity_create_dom_harness() -> None:
    result = subprocess.run(
        ["node", str(ROOT / "tests/js/entity_create_dom_check.mjs"), str(_JS_DIR)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout


# TR-3 / AC1 — reference metadata selectors and targeted multipart fields.
def test_entity_photo_metadata_controls_are_wired() -> None:
    js = (_JS_DIR / "components" / "settings-modal.js").read_text(encoding="utf-8")
    css = (_JS_DIR.parent / "css" / "viewer.css").read_text(encoding="utf-8")

    # Keep the pinned photo and create-form imports byte-identical.
    assert 'import { entityPhotoFilename, entityPhotoUrl } from "../utils/entity-photo.js";' in js
    assert 'import { slugifyEntityId } from "../utils/entity-form.js";' in js
    assert "entityPhotoMetadata" in js
    assert "entityPhotoMetadata(photo)" in js

    # Existing photo wiring remains intact.
    assert "_renderEntityPhotos(row, ent)" in js
    assert "api/entities/${encodeURIComponent(ent.id)}/photos" in js
    assert "/photos/${encodeURIComponent(filename)}" in js
    assert ".entity-photos" in css
    assert ".entity-photo-badge" in css

    # Stable selectors/data attributes and metadata badges are rendered.
    assert "data-entity-photo-camera" in js
    assert "data-entity-photo-kind" in js
    assert 'dataset.entityPhotoCamera = "1"' in js
    assert 'dataset.entityPhotoKind = "1"' in js
    assert 'dataset.entityPhotoBadge = "camera"' in js
    assert 'dataset.entityPhotoBadge = "kind"' in js
    assert "entity-photo-badges" in js
    assert "entity-photo-badges" in css

    # Upload sends targeted form fields only when selected; defaults stay legacy.
    assert 'formData.append("file", file)' in js
    assert 'if (cameraId) formData.append("camera_id", cameraId)' in js
    assert 'if (kind !== "unknown") formData.append("kind", kind)' in js
    assert "this._rowEntityPhotoMetadata(row)" in js


# TR-11
def test_entity_create_form_is_wired() -> None:
    html = _INDEX.read_text(encoding="utf-8")
    js = (_JS_DIR / "components" / "settings-modal.js").read_text(encoding="utf-8")

    assert html.count('id="entity-create-form"') == 1
    assert html.count('id="entity-create-name"') == 1
    assert html.count('id="entity-create-emoji"') == 1

    assert 'import { slugifyEntityId } from "../utils/entity-form.js";' in js
    assert "runMutation(" in js
    assert "this.onEntitiesChanged" in js
