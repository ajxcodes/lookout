// Headless harness for the entity-catalog create flow.
// Invoked as:
//   node entity_create_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node entity_create_dom_check.mjs <js-dir>");
  process.exit(2);
}

function memoryStorage() {
  const map = new Map();
  return {
    getItem(key) {
      return map.has(key) ? map.get(key) : null;
    },
    setItem(key, value) {
      map.set(key, String(value));
    },
    removeItem(key) {
      map.delete(key);
    },
  };
}

const { documentShim } = createDom();
globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost", pathname: "/" },
  addEventListener() {},
  removeEventListener() {},
  sessionStorage: memoryStorage(),
  localStorage: memoryStorage(),
};
globalThis.localStorage = globalThis.window.localStorage;

const { SettingsModal } = await import(
  pathToFileURL(`${jsDir}/components/settings-modal.js`).href
);

// --- Build the catalog panel the modal expects ----------------------------
const modal = documentShim.createElement("div");
modal.id = "settings-modal";

const list = documentShim.createElement("div");
list.id = "entity-catalog-list";
modal.appendChild(list);

const form = documentShim.createElement("form");
form.id = "entity-create-form";
modal.appendChild(form);

function addInput(id, tag = "input") {
  const element = documentShim.createElement(tag);
  element.id = id;
  form.appendChild(element);
  return element;
}

const typeSelect = addInput("entity-create-type", "select");
typeSelect.value = "resident";
const nameInput = addInput("entity-create-name");
const emojiInput = addInput("entity-create-emoji");
const speciesInput = addInput("entity-create-species");
const breedInput = addInput("entity-create-breed");
const makeInput = addInput("entity-create-make");
const modelInput = addInput("entity-create-model");
const colorInput = addInput("entity-create-color");
const plateInput = addInput("entity-create-license-plate");
const descriptionInput = addInput("entity-create-description");
const submitButton = addInput("entity-create-submit", "button");
const errorEl = documentShim.createElement("div");
errorEl.id = "entity-create-error";
errorEl.hidden = true;
form.appendChild(errorEl);

["pet", "vehicle", "thing"].forEach((field) => {
  const row = documentShim.createElement("div");
  row.dataset.entityField = field;
  row.hidden = true;
  form.appendChild(row);
});

// --- Stubs ----------------------------------------------------------------
const mutations = [];
const catalog = [];
const mutationFetch = async (path, options) => {
  mutations.push({ path, options });
  // Keep the read-back catalog in step with the write, like the real server.
  if (options && options.body) {
    const written = JSON.parse(options.body);
    catalog.push(written);
  }
  return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
};

const changedPayloads = [];
const settings = new SettingsModal({
  modalBackdrop: modal,
  fetchImpl: mutationFetch,
  toastCenter: null,
  onEntitiesChanged: (entities) => changedPayloads.push(entities),
});

// Spy on the real instance method: TR-10 asserts the post-success refresh call,
// and the shim's innerHTML does not build the editable rows the real list does.
let loadEntitiesCalls = 0;
settings.loadEntities = async () => {
  loadEntitiesCalls += 1;
  settings.entityList = catalog.map((entity) => ({ ...entity }));
  if (typeof settings.onEntitiesChanged === "function") {
    settings.onEntitiesChanged(settings.entityList);
  }
};

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

function fillPet() {
  typeSelect.value = "pet";
  typeSelect.dispatch("change");
  nameInput.value = "Mochi";
  emojiInput.value = "🐕";
  speciesInput.value = "dog";
  breedInput.value = "Corgi";
}

// Row visibility follows the selected type.
fillPet();
const rows = form.querySelectorAll("[data-entity-field]");
assert.equal(rows.find((row) => row.dataset.entityField === "pet").hidden, false);
assert.equal(rows.find((row) => row.dataset.entityField === "vehicle").hidden, true);
assert.equal(rows.find((row) => row.dataset.entityField === "thing").hidden, true);

// 1. A successful create posts the full payload and refreshes the list.
form.dispatch("submit", { preventDefault() {} });
await flush();
await flush();

assert.equal(mutations.length, 1, "create must post exactly one mutation");
assert.equal(mutations[0].path, "api/entities");
assert.equal(mutations[0].options.method, "POST");
assert.deepEqual(JSON.parse(mutations[0].options.body), {
  id: "pet-mochi",
  name: "Mochi",
  entity_type: "pet",
  species: "dog",
  attributes: { breed: "Corgi" },
  emoji: "🐕",
});
assert.equal(nameInput.value, "", "the form must reset after success");
assert.equal(loadEntitiesCalls, 1, "a successful create must refresh the catalog");
assert.equal(changedPayloads.length, 1, "the list refresh must publish the catalog");
assert.equal(changedPayloads[0].length, 1);
assert.equal(changedPayloads[0][0].id, "pet-mochi");
assert.equal(changedPayloads[0][0].emoji, "🐕");

// 2. A duplicate display name derives a collision-suffixed id.
fillPet();
form.dispatch("submit", { preventDefault() {} });
await flush();
await flush();
assert.equal(mutations.length, 2);
assert.equal(JSON.parse(mutations[1].options.body).id, "pet-mochi-2");
assert.equal(loadEntitiesCalls, 2);

// 3. A blank name shows an inline error and never reaches the network.
const before = mutations.length;
nameInput.value = "   ";
form.dispatch("submit", { preventDefault() {} });
await flush();
assert.equal(mutations.length, before, "a blank name must not issue a request");
assert.equal(errorEl.hidden, false, "a blank name must show the inline error");
assert.ok(String(errorEl.textContent).trim().length > 0);

console.log("PASS: entity create DOM harness");
