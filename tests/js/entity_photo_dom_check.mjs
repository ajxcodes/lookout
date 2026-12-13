// Headless harness for the entity reference-photo controls.
// Invoked as:
//   node entity_photo_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node entity_photo_dom_check.mjs <js-dir>");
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
const { entityPhotoFilename, entityPhotoUrl } = await import(
  pathToFileURL(`${jsDir}/utils/entity-photo.js`).href
);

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

let refreshCount = 0;
settings.loadEntities = async () => {
  refreshCount += 1;
};

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

// --- URL helper contract --------------------------------------------------
assert.equal(
  entityPhotoUrl("pet-1", "/media/entities/pet-1/a b.png"),
  "/media/entities/pet-1/a%20b.png"
);
assert.equal(
  entityPhotoUrl("pet-1", "/srv/photos/mochi dog.png"),
  "/media/entities/pet-1/mochi%20dog.png"
);
assert.equal(
  entityPhotoUrl("pet-1", "https://example.test/photo.png"),
  "https://example.test/photo.png"
);
assert.equal(entityPhotoFilename("/media/entities/pet-1/a%20b.png?x=1"), "a%20b.png");

// --- A vehicle row renders thumbnails and controls ------------------------
const vehicle = {
  id: "vehicle-1",
  name: "Silver Sedan",
  entity_type: "vehicle",
  enrolled_photos: ["/media/entities/vehicle-1/ref.png"],
};
const vehicleRow = documentShim.createElement("div");
vehicleRow.className = "entity-row";
settings._renderEntityPhotos(vehicleRow, vehicle);

const photoWrap = vehicleRow.querySelector(".entity-photos");
assert.ok(photoWrap, "a vehicle row must render .entity-photos");
const thumb = vehicleRow.querySelector(".face-img");
assert.ok(thumb, "the reference photo must render a thumbnail");
assert.equal(thumb.src, "/media/entities/vehicle-1/ref.png");
assert.equal(thumb.alt, "Silver Sedan");
const addControl = vehicleRow.querySelector("[data-entity-photo-add]");
assert.ok(addControl, "a vehicle row must render an add-photo control");
const input = vehicleRow.querySelector("[data-entity-photo-input]");
assert.ok(input, "the add control must own a hidden file input");
assert.equal(input.type, "file");
assert.ok(String(input.accept).includes("image/png"));

// --- Upload posts multipart to the entity photos route -------------------
const file = new File([new Uint8Array([1, 2, 3, 4])], "new.png", {
  type: "image/png",
});
input.files = [file];
input.dispatch("change");
await flush();
await flush();

assert.equal(mutations.length, 1, "upload must issue one mutation");
assert.equal(mutations[0].path, "api/entities/vehicle-1/photos");
assert.equal(mutations[0].options.method, "POST");
assert.ok(mutations[0].options.body instanceof FormData, "upload must be multipart");
assert.equal(mutations[0].options.body.get("file").name, "new.png");
assert.equal(refreshCount, 1, "a successful upload must refresh the catalog");

// --- Remove deletes the canonical filename -------------------------------
const removeControl = vehicleRow.querySelector(".face-card-del");
assert.ok(removeControl, "the thumbnail must offer a remove control");
removeControl.click();
await flush();
await flush();

assert.equal(mutations.length, 2, "remove must issue one mutation");
assert.equal(mutations[1].path, "api/entities/vehicle-1/photos/ref.png");
assert.equal(mutations[1].options.method, "DELETE");
assert.equal(refreshCount, 2, "a successful remove must refresh the catalog");

// --- Residents get the same surface; things and unknown types never do -----
const residentRow = documentShim.createElement("div");
settings._renderEntityPhotos(residentRow, {
  id: "resident-1",
  name: "Alice",
  entity_type: "resident",
  enrolled_photos: ["/media/entities/resident-1/face.png"],
});
assert.ok(residentRow.querySelector(".entity-photos"), "a resident row must render the surface");
assert.ok(residentRow.querySelector(".face-img"), "a resident row must render its thumbnail");
assert.ok(residentRow.querySelector(".face-img-link"), "a resident thumbnail must offer View");
assert.ok(residentRow.querySelector(".face-card-del"), "a resident thumbnail must offer remove");
assert.ok(
  residentRow.querySelector("[data-entity-photo-add]"),
  "a resident row must render an add-photo control"
);

for (const entityType of ["thing", "courier"]) {
  const otherRow = documentShim.createElement("div");
  settings._renderEntityPhotos(otherRow, {
    id: `${entityType}-1`,
    name: entityType,
    entity_type: entityType,
    enrolled_photos: [],
  });
  assert.equal(
    otherRow.querySelector(".entity-photos"),
    null,
    `${entityType} rows must not render photo controls`
  );
}

console.log("PASS: entity reference-photo DOM harness");
