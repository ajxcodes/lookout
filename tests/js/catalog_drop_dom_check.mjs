// Headless harness for catalogue drop-to-catalog uploads.
// Invoked as:
//   node catalog_drop_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node catalog_drop_dom_check.mjs <js-dir>");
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

const modal = documentShim.createElement("div");
modal.id = "settings-modal";
const list = documentShim.createElement("div");
list.id = "entity-catalog-list";
modal.appendChild(list);

const dropzone = documentShim.createElement("div");
dropzone.id = "catalog-dropzone";
modal.appendChild(dropzone);
const fileInput = documentShim.createElement("input");
fileInput.id = "catalog-file-input";
fileInput.type = "file";
modal.appendChild(fileInput);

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
const png = new Uint8Array([1, 2, 3, 4]);

// --- A drop reuses an existing resident whose display name matches the stem.
settings.entityList = [
  { id: "resident-alice", name: "alice", entity_type: "resident", enrolled_photos: [] },
];
const aliceFile = new File([png], "alice.png", { type: "image/png" });
dropzone.dispatch("drop", { dataTransfer: { files: [aliceFile] } });
await flush();
await flush();

assert.equal(mutations.length, 1, "a catalog drop must issue exactly one upload mutation");
assert.equal(mutations[0].path, "api/entities/resident-alice/photos");
assert.equal(mutations[0].options.method, "POST");
assert.ok(mutations[0].options.body instanceof FormData, "the upload must be multipart");
assert.equal(mutations[0].options.body.get("file").name, "alice.png");
assert.equal(mutations[0].options.body.get("name"), "alice");
assert.equal(mutations[0].options.body.get("entity_type"), "resident");
assert.equal(refreshCount, 1, "a successful drop must refresh the catalog");

// --- A drop without a name match derives a stable resident id --------------
mutations.length = 0;
refreshCount = 0;
settings.entityList = [];
const bobFile = new File([png], "Bob Smith.png", { type: "image/png" });
dropzone.dispatch("drop", { dataTransfer: { files: [bobFile] } });
await flush();
await flush();

assert.equal(mutations.length, 1, "a new resident drop must issue exactly one mutation");
assert.equal(mutations[0].path, "api/entities/resident-bob-smith/photos");
assert.equal(mutations[0].options.body.get("name"), "Bob Smith");

// --- A row drop targets that row's id --------------------------------------
mutations.length = 0;
refreshCount = 0;
const pet = {
  id: "pet-mochi",
  name: "Mochi",
  entity_type: "pet",
  enrolled_photos: [],
};
const petRow = documentShim.createElement("div");
petRow.className = "entity-row";
settings._renderEntityPhotos(petRow, pet);

const petFile = new File([png], "ref.png", { type: "image/png" });
petRow.dispatch("drop", { dataTransfer: { files: [petFile] } });
await flush();
await flush();

assert.equal(mutations.length, 1, "a row drop must issue exactly one mutation");
assert.equal(mutations[0].path, "api/entities/pet-mochi/photos");
assert.equal(mutations[0].options.body.get("file").name, "ref.png");

console.log("PASS: catalog drop-to-catalog DOM harness");
