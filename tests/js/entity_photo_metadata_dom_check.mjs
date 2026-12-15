// Headless harness for structured reference-photo metadata (camera/kind).
// Invoked as:
//   node entity_photo_metadata_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node entity_photo_metadata_dom_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();
globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost", pathname: "/" },
  addEventListener() {},
  removeEventListener() {},
};
globalThis.FormData = FormData;

const { SettingsModal } = await import(
  pathToFileURL(`${jsDir}/components/settings-modal.js`).href
);
const { entityPhotoFilename, entityPhotoMetadata } = await import(
  pathToFileURL(`${jsDir}/utils/entity-photo.js`).href
);

assert.equal(
  entityPhotoFilename({ path: "/media/entities/vehicle-1/night.png" }),
  "night.png"
);
assert.deepEqual(
  entityPhotoMetadata({
    path: "/media/entities/vehicle-1/night.png",
    camera_id: "backyard",
    kind: "night",
  }),
  { cameraId: "backyard", kind: "night" }
);
assert.deepEqual(entityPhotoMetadata("/media/entities/vehicle-1/legacy.png"), {
  cameraId: null,
  kind: "unknown",
});

const modal = documentShim.createElement("div");
modal.id = "settings-modal";
const list = documentShim.createElement("div");
list.id = "entity-catalog-list";
modal.appendChild(list);

const mutations = [];
const mutationFetch = async (path, options) => {
  mutations.push({ path, options });
  return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
};

const settings = new SettingsModal({
  modalBackdrop: modal,
  fetchImpl: mutationFetch,
  toastCenter: null,
  confirmFn: async () => true,
});
settings._entityCameraIds = ["backyard", "front-door"];

let refreshCount = 0;
settings.loadEntities = async () => {
  refreshCount += 1;
};

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));
const png = new Uint8Array([1, 2, 3, 4]);

// --- Structured reference renders thumbnail and metadata badges -----------
const vehicle = {
  id: "vehicle-1",
  name: "Silver Sedan",
  entity_type: "vehicle",
  enrolled_photos: [
    {
      path: "/media/entities/vehicle-1/night.png",
      camera_id: "backyard",
      kind: "night",
    },
  ],
};
const vehicleRow = documentShim.createElement("div");
vehicleRow.className = "entity-row";
settings._renderEntityPhotos(vehicleRow, vehicle);

const thumb = vehicleRow.querySelector(".face-img");
assert.ok(thumb, "a structured reference must render a thumbnail");
assert.equal(thumb.src, "/media/entities/vehicle-1/night.png");
const cameraBadge = vehicleRow.querySelector('[data-entity-photo-badge="camera"]');
const kindBadge = vehicleRow.querySelector('[data-entity-photo-badge="kind"]');
assert.ok(cameraBadge, "a structured reference must show its camera badge");
assert.equal(cameraBadge.textContent, "backyard");
assert.ok(kindBadge, "a structured reference must show its kind badge");
assert.equal(kindBadge.textContent, "night");

// --- Camera/kind selectors include configured cameras and safe defaults ----
const cameraSelect = vehicleRow.querySelector("[data-entity-photo-camera]");
const kindSelect = vehicleRow.querySelector("[data-entity-photo-kind]");
assert.ok(cameraSelect, "rows must expose a camera selector");
assert.ok(kindSelect, "rows must expose a kind selector");
assert.equal(cameraSelect.value, "");
assert.equal(kindSelect.value, "unknown");
const cameraValues = cameraSelect
  .querySelectorAll("option")
  .map((option) => option.value);
assert.deepEqual(cameraValues, ["", "backyard", "front-door"]);
const kindValues = kindSelect
  .querySelectorAll("option")
  .map((option) => option.value);
assert.deepEqual(kindValues, ["unknown", "color", "ir", "night"]);

// --- Upload sends selected camera_id and kind multipart fields -------------
cameraSelect.value = "backyard";
kindSelect.value = "night";
const input = vehicleRow.querySelector("[data-entity-photo-input]");
const nightFile = new File([png], "night-upload.png", { type: "image/png" });
input.files = [nightFile];
input.dispatch("change");
await flush();
await flush();

assert.equal(mutations.length, 1, "metadata upload must issue one mutation");
assert.equal(mutations[0].path, "api/entities/vehicle-1/photos");
assert.equal(mutations[0].options.method, "POST");
assert.ok(mutations[0].options.body instanceof FormData);
assert.equal(mutations[0].options.body.get("file").name, "night-upload.png");
assert.equal(mutations[0].options.body.get("camera_id"), "backyard");
assert.equal(mutations[0].options.body.get("kind"), "night");
assert.equal(refreshCount, 1);

// --- Drag-drop uses the row's selected metadata -----------------------------
mutations.length = 0;
refreshCount = 0;
cameraSelect.value = "front-door";
kindSelect.value = "ir";
const dropped = new File([png], "dropped.png", { type: "image/png" });
vehicleRow.dispatch("drop", { dataTransfer: { files: [dropped] } });
await flush();
await flush();
assert.equal(mutations.length, 1, "row drop must issue one mutation");
assert.equal(mutations[0].options.body.get("camera_id"), "front-door");
assert.equal(mutations[0].options.body.get("kind"), "ir");
assert.equal(refreshCount, 1);

// --- Delete still targets the canonical filename endpoint -------------------
mutations.length = 0;
refreshCount = 0;
const removeControl = vehicleRow.querySelector(".face-card-del");
removeControl.click();
await flush();
await flush();
assert.equal(mutations.length, 1, "remove must issue one mutation");
assert.equal(mutations[0].path, "api/entities/vehicle-1/photos/night.png");
assert.equal(mutations[0].options.method, "DELETE");

// --- Legacy string refs render without badges and upload without metadata ---
const legacyRow = documentShim.createElement("div");
settings._renderEntityPhotos(legacyRow, {
  id: "pet-1",
  name: "Mochi",
  entity_type: "pet",
  enrolled_photos: ["/media/entities/pet-1/legacy.png"],
});
const legacyThumb = legacyRow.querySelector(".face-img");
assert.ok(legacyThumb, "a legacy string reference must still render");
assert.equal(legacyThumb.src, "/media/entities/pet-1/legacy.png");
assert.equal(
  legacyRow.querySelector("[data-entity-photo-badge]"),
  null,
  "legacy string references must not render metadata badges"
);
const legacyCamera = legacyRow.querySelector("[data-entity-photo-camera]");
const legacyKind = legacyRow.querySelector("[data-entity-photo-kind]");
assert.equal(legacyCamera.value, "");
assert.equal(legacyKind.value, "unknown");
mutations.length = 0;
refreshCount = 0;
const legacyInput = legacyRow.querySelector("[data-entity-photo-input]");
legacyInput.files = [new File([png], "legacy-upload.png", { type: "image/png" })];
legacyInput.dispatch("change");
await flush();
await flush();
assert.equal(mutations.length, 1);
assert.equal(mutations[0].path, "api/entities/pet-1/photos");
assert.equal(mutations[0].options.body.get("file").name, "legacy-upload.png");
assert.equal(mutations[0].options.body.get("camera_id"), null);
assert.equal(mutations[0].options.body.get("kind"), null);

// --- Default global/unknown upload omits metadata fields even on structured rows ---
const defaultsRow = documentShim.createElement("div");
settings._renderEntityPhotos(defaultsRow, {
  id: "vehicle-2",
  name: "Other",
  entity_type: "vehicle",
  enrolled_photos: [],
});
mutations.length = 0;
refreshCount = 0;
const defaultsInput = defaultsRow.querySelector("[data-entity-photo-input]");
defaultsInput.files = [new File([png], "plain.png", { type: "image/png" })];
defaultsInput.dispatch("change");
await flush();
await flush();
assert.equal(mutations.length, 1);
assert.equal(mutations[0].options.body.get("camera_id"), null);
assert.equal(mutations[0].options.body.get("kind"), null);

console.log("PASS: entity reference-photo metadata DOM harness");
