"""Settings reference-photo UI wiring and headless DOM harness (issue #259)."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_JS_DIR = ROOT / "src/lookout/adapters/web/static/js"
_CSS = ROOT / "src/lookout/adapters/web/static/css/viewer.css"


# TR-17 / AC1 — URL helpers resolve and encode the media path.
def test_entity_photo_url_helpers_resolve_and_encode() -> None:
    script = """
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

const modulePath = process.argv[1];
const { entityPhotoUrl, entityPhotoFilename } = await import(
  pathToFileURL(modulePath).href
);

assert.equal(
  entityPhotoUrl("pet-1", "/media/entities/pet-1/a b.png"),
  "/media/entities/pet-1/a%20b.png"
);
assert.equal(
  entityPhotoUrl("pet-1", "/srv/reference/mochi.png"),
  "/media/entities/pet-1/mochi.png"
);
assert.equal(
  entityPhotoUrl("pet-1", "https://example.test/photo.png"),
  "https://example.test/photo.png"
);
assert.equal(entityPhotoFilename("/media/entities/pet-1/mochi.png"), "mochi.png");
console.log("PASS: entity photo URL helpers");
"""
    result = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            script,
            str(_JS_DIR / "utils" / "entity-photo.js"),
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout


# TR-18 / AC1 — the DOM harness drives the real SettingsModal surface.
def test_entity_photo_dom_harness() -> None:
    result = subprocess.run(
        ["node", str(ROOT / "tests/js/entity_photo_dom_check.mjs"), str(_JS_DIR)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout


# TR-1 / AC1 — structured reference helpers preserve legacy string behavior.
def test_entity_photo_structured_reference_helpers() -> None:
    script = """
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

const modulePath = process.argv[1];
const {
  entityPhotoUrl,
  entityPhotoFilename,
  entityPhotoMetadata,
} = await import(pathToFileURL(modulePath).href);

const structured = {
  path: "/media/entities/vehicle-silver/night ref.png",
  camera_id: "backyard",
  kind: "night",
};
assert.equal(entityPhotoFilename(structured), "night ref.png");
assert.equal(
  entityPhotoUrl("vehicle-silver", structured),
  "/media/entities/vehicle-silver/night%20ref.png"
);
assert.equal(
  entityPhotoUrl("vehicle-silver", "/srv/reference/night.png"),
  "/media/entities/vehicle-silver/night.png"
);
assert.deepEqual(entityPhotoMetadata(structured), {
  cameraId: "backyard",
  kind: "night",
});
assert.deepEqual(entityPhotoMetadata({ path: "/media/x.png" }), {
  cameraId: null,
  kind: "unknown",
});
assert.deepEqual(
  entityPhotoMetadata({ path: "/media/x.png", camera_id: " ", kind: "IR" }),
  { cameraId: null, kind: "ir" }
);
assert.equal(
  entityPhotoFilename("/media/entities/pet-1/mochi.png"),
  "mochi.png"
);
assert.equal(
  entityPhotoUrl("pet-1", "/media/entities/pet-1/a b.png"),
  "/media/entities/pet-1/a%20b.png"
);
assert.equal(
  entityPhotoUrl("pet-1", "https://example.test/photo.png"),
  "https://example.test/photo.png"
);
assert.deepEqual(entityPhotoMetadata("/media/entities/pet-1/mochi.png"), {
  cameraId: null,
  kind: "unknown",
});
console.log("PASS: structured entity photo reference helpers");
"""
    result = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            script,
            str(_JS_DIR / "utils" / "entity-photo.js"),
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout


# TR-2 / AC1 — structured refs render badges and metadata uploads.
def test_entity_photo_metadata_dom_harness() -> None:
    result = subprocess.run(
        [
            "node",
            str(ROOT / "tests/js/entity_photo_metadata_dom_check.mjs"),
            str(_JS_DIR),
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "PASS:" in result.stdout


# TR-19 / AC1 — the modal wires the photo helpers and the CSS class exists.
def test_settings_entity_photo_controls_are_wired() -> None:
    js = (_JS_DIR / "components" / "settings-modal.js").read_text(encoding="utf-8")
    css = _CSS.read_text(encoding="utf-8")

    assert 'import { entityPhotoFilename, entityPhotoUrl } from "../utils/entity-photo.js";' in js
    assert "_renderEntityPhotos(row, ent)" in js
    assert "api/entities/${encodeURIComponent(ent.id)}/photos" in js
    assert "/photos/${encodeURIComponent(filename)}" in js
    assert ".entity-photos" in css
    # Keep the pinned create-form import byte-identical.
    assert 'import { slugifyEntityId } from "../utils/entity-form.js";' in js
