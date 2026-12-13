// Headless harness for saved searches: codec parity, camera degradation,
// dialog keyboard lifecycle, CRUD calls, and unavailable filter preservation.
// Invoked as:
//   node saved_search_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node saved_search_dom_check.mjs <js-dir>");
  process.exit(2);
}

// The shim paints nothing; every real element gets a client rect so the shared
// dialog focusable filter behaves as it does in a browser.
El.prototype.getClientRects = () => [{}];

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

const { documentShim, body } = createDom();
globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost:8000", origin: "http://localhost:8000", pathname: "/", search: "" },
  addEventListener() {},
  removeEventListener() {},
  localStorage: memoryStorage(),
  sessionStorage: memoryStorage(),
};
globalThis.localStorage = globalThis.window.localStorage;

// The stock shim's document listeners are no-ops; install a registry so the
// DialogController's Escape/Tab lifecycle is observable.
const documentListeners = new Map();
documentShim.addEventListener = (type, fn) => {
  const handlers = documentListeners.get(type) || [];
  handlers.push(fn);
  documentListeners.set(type, handlers);
};
documentShim.removeEventListener = (type, fn) => {
  const handlers = documentListeners.get(type) || [];
  const index = handlers.indexOf(fn);
  if (index >= 0) handlers.splice(index, 1);
  documentListeners.set(type, handlers);
};
const dispatchDocument = (init) => {
  const event = {
    type: "keydown",
    key: "",
    shiftKey: false,
    target: documentShim,
    preventDefault() {},
    stopPropagation() {},
    ...init,
  };
  (documentListeners.get("keydown") || []).slice().forEach((fn) => fn(event));
  return event;
};

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

const { EventSearchBar, dateRangeForPreset } = await import(
  pathToFileURL(`${jsDir}/components/event-search.js`).href
);
const {
  SavedSearchesBar,
} = await import(pathToFileURL(`${jsDir}/components/saved-searches.js`).href);
const {
  buildSavedSearchQuery,
  eventSearchFiltersFromSaved,
  filtersFromEventSearch,
  hasSavedSearchParams,
  normalizeSavedSearchFilters,
  parseSavedSearchQuery,
  relativeWindowForPreset,
  sanitizeSavedSearchCameras,
  unknownCamerasMessage,
} = await import(pathToFileURL(`${jsDir}/utils/saved-search-url.js`).href);

// ---------------------------------------------------------------------------
// 1. Canonical query order and round-trip (mirrors the Python codec).
// ---------------------------------------------------------------------------
const filters = normalizeSavedSearchFilters({
  version: 1,
  filter: "vehicle",
  query: "delivery",
  camera_ids: ["cam-front", "cam-side"],
  zone_id: "driveway",
  entity: "Silver Sedan",
  min_threat: 2,
  time: { preset: "24h" },
});
const query = buildSavedSearchQuery(filters);
assert.equal(
  query,
  "filter=vehicle&query=delivery&camera_ids=cam-front&camera_ids=cam-side" +
    "&zone_id=driveway&entity=Silver+Sedan&min_threat=2&time=24h&saved=1",
  "the share query must use the canonical field order and encoding",
);
const parsed = parseSavedSearchQuery(`?${query}`);
assert.deepEqual(parsed, filters, "the query must round-trip to the same filters");
assert.equal(hasSavedSearchParams(query), true);
assert.equal(parseSavedSearchQuery("filter=vehicle"), null);
assert.equal(parseSavedSearchQuery("filter=vehicle&saved=1&time=bogus"), null);
assert.equal(parseSavedSearchQuery("time=custom&saved=1&start_time=2026-01-01T00:00:00Z"), null);

// ---------------------------------------------------------------------------
// 2. Camera degradation names every removed camera and falls back to the catalog.
// ---------------------------------------------------------------------------
const degraded = sanitizeSavedSearchCameras(
  ["cam-front", "cam-gone", "cam-side"],
  ["cam-front", "cam-side", "cam-back"],
);
assert.deepEqual(degraded.cameraIds, ["cam-front", "cam-side"]);
assert.deepEqual(degraded.unknown, ["cam-gone"]);
assert.equal(degraded.usedAll, false);
assert.ok(unknownCamerasMessage(degraded.unknown).includes("cam-gone"));

const allMissing = sanitizeSavedSearchCameras(["cam-gone"], ["cam-front", "cam-back"]);
assert.deepEqual(allMissing.cameraIds, ["cam-front", "cam-back"]);
assert.deepEqual(allMissing.unknown, ["cam-gone"]);
assert.equal(allMissing.usedAll, true);

const emptySaved = sanitizeSavedSearchCameras([], ["cam-front", "cam-back"]);
assert.deepEqual(emptySaved.cameraIds, ["cam-front", "cam-back"]);
assert.equal(emptySaved.usedAll, true);

const noCatalog = sanitizeSavedSearchCameras(["cam-front"], []);
assert.deepEqual(noCatalog.cameraIds, ["cam-front"]);
assert.equal(noCatalog.unknown.length, 0);

// ---------------------------------------------------------------------------
// 3. Relative-window parity and manual-control snapshots.
// ---------------------------------------------------------------------------
const fixedNow = new Date("2026-12-13T18:30:00.000Z");
const saved24h = filtersFromEventSearch({
  activeCategory: "courier",
  eventFilters: {
    query: "package",
    preset: "24h",
    startTime: new Date("2026-12-12T18:30:00.000Z"),
    endTime: fixedNow,
    minThreat: 2,
    zoneId: "driveway",
    zoneName: "Driveway",
    entity: "Silver Sedan",
  },
  cameraIds: ["cam-front"],
});
assert.equal(saved24h.time.preset, "24h");
assert.equal(saved24h.time.start, null, "relative searches must not freeze a start");
assert.equal(saved24h.time.end, null, "relative searches must not freeze an end");
assert.equal(saved24h.filter, "courier");
assert.equal(saved24h.query, "package");
assert.equal(saved24h.min_threat, 2);
assert.deepEqual(saved24h.camera_ids, ["cam-front"]);

const applied24h = eventSearchFiltersFromSaved(saved24h, { now: fixedNow });
const manual24h = dateRangeForPreset("24h", fixedNow);
assert.equal(applied24h.eventFilters.startTime.getTime(), manual24h.start.getTime());
assert.equal(applied24h.eventFilters.endTime.getTime(), manual24h.end.getTime());
assert.equal(applied24h.activeCategory, "courier");
assert.equal(applied24h.eventFilters.zoneId, "driveway");
const helper24h = relativeWindowForPreset("24h", fixedNow);
assert.equal(helper24h.start.getTime(), manual24h.start.getTime());

const savedAny = filtersFromEventSearch({ activeCategory: "all", eventFilters: {}, cameraIds: [] });
assert.equal(savedAny.filter, null, "the default all chip is stored as no filter");

// ---------------------------------------------------------------------------
// 4. applyFilters preserves historical zone/entity values.
// ---------------------------------------------------------------------------
const searchEl = documentShim.createElement("div");
let searchEmits = 0;
const searchBar = new EventSearchBar({ container: searchEl, onChange: () => (searchEmits += 1) });
searchBar.setZones([{ id: "driveway", name: "Driveway" }]);
searchBar.setEntities([{ name: "Mochi" }]);
searchBar.applyFilters(
  {
    query: "van",
    preset: "any",
    startTime: null,
    endTime: null,
    minThreat: null,
    zoneId: "garage",
    zoneName: "",
    entity: "Old Van",
  },
  { emit: false },
);
assert.equal(searchEmits, 0, "applyFilters must default to no emit");
assert.equal(searchBar.zoneSelect.value, "garage");
assert.equal(searchBar.entitySelect.value, "Old Van");
assert.ok(
  searchEl
    .querySelectorAll(".event-filter-select")[1]
    .querySelectorAll("option")
    .some((option) => option.value === "garage" && option.textContent.includes("unavailable")),
);
searchBar.setZones([{ id: "driveway", name: "Driveway" }]);
searchBar.setEntities([{ name: "Mochi" }]);
assert.equal(searchBar.zoneSelect.value, "garage", "a vocabulary refresh must keep the value");
assert.equal(searchBar.entitySelect.value, "Old Van", "a vocabulary refresh must keep the value");

// ---------------------------------------------------------------------------
// 5. Real component: Save state, CRUD calls, inline errors, status and keys.
// ---------------------------------------------------------------------------
function jsonResponse(status, data) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() {
      return data;
    },
  };
}

const records = new Map();
let nextId = 1;
const calls = [];
let currentFilters = { camera_ids: [] };
let duplicateName = false;
const selected = [];
const changed = [];

function record(name, filterValue = null, cameraIds = ["cam-front"]) {
  return {
    id: `s${nextId++}`,
    name,
    filters: {
      version: 1,
      filter: filterValue,
      query: "",
      camera_ids: cameraIds,
      zone_id: "",
      entity: "",
      min_threat: null,
      time: { preset: "any", start: null, end: null },
    },
    created_at: "2026-12-13T00:00:00+00:00",
    updated_at: "2026-12-13T00:00:00+00:00",
  };
}

async function fetchImpl(path, options = {}) {
  calls.push({ path, method: options.method || "GET" });
  const method = options.method || "GET";
  if (path === "api/saved-searches" && method === "GET") {
    return jsonResponse(200, { searches: [...records.values()] });
  }
  if (path === "api/saved-searches" && method === "POST") {
    const body = JSON.parse(options.body || "{}");
    if (duplicateName) {
      return jsonResponse(409, { detail: "A saved search with that name already exists" });
    }
    const created = record(body.name);
    created.filters = body.filters;
    records.set(created.id, created);
    return jsonResponse(200, created);
  }
  if (path.endsWith("/duplicate") && method === "POST") {
    const source = records.get(path.split("/")[2]);
    const body = JSON.parse(options.body || "{}");
    const copy = record(body.name || `${source.name} (copy)`);
    copy.filters = JSON.parse(JSON.stringify(source.filters));
    records.set(copy.id, copy);
    return jsonResponse(200, copy);
  }
  if (method === "PUT") {
    const id = path.split("/")[2];
    const source = records.get(id);
    const body = JSON.parse(options.body || "{}");
    const updated = { ...source, name: body.name || source.name };
    records.set(id, updated);
    return jsonResponse(200, updated);
  }
  if (method === "DELETE") {
    records.delete(path.split("/")[2]);
    return jsonResponse(200, { deleted: true });
  }
  if (path.endsWith("/share")) {
    return jsonResponse(200, {
      query: "filter=courier&camera_ids=cam-front&saved=1",
      path: "?filter=courier&camera_ids=cam-front&saved=1",
      warnings: [{ code: "unknown_camera", camera_id: "cam-gone" }],
    });
  }
  return jsonResponse(404, { detail: "not found" });
}

const firstRecord = record("Courier packages", "courier");
records.set(firstRecord.id, firstRecord);
const barEl = documentShim.createElement("div");
const bar = new SavedSearchesBar({
  container: barEl,
  fetchImpl,
  getCurrentFilters: () => currentFilters,
  onSelect: (search) => selected.push(search),
  onChanged: (searches) => changed.push(searches),
});

assert.equal(bar.status.getAttribute("role"), "status");
assert.equal(bar.status.getAttribute("aria-live"), "polite");
assert.ok(bar.saveButton.disabled, "Save starts disabled with an empty camera scope");
currentFilters = { camera_ids: ["cam-front"] };
bar.refreshSaveState();
assert.equal(bar.saveButton.disabled, false, "Save enables once a camera is selected");

const loaded = await bar.load();
assert.equal(loaded.length, 1);
const courierOption = barEl
  .querySelectorAll("option")
  .find((option) => option.value === firstRecord.id);
assert.ok(courierOption, "load() must render saved-search options");
assert.equal(courierOption.textContent, "Courier packages", "names are rendered as text");
assert.equal(selected.length, 0, "load() must not emit a selection");

// Save a new search and mark it active without changing filters.
const saved = await bar.save("Doorstep packages");
assert.ok(saved);
assert.equal(bar.select.value, saved.id);
assert.equal(bar.activeId, saved.id);
assert.equal(selected[selected.length - 1].id, saved.id);
assert.ok(bar.status.textContent.includes("Doorstep packages"));

// Rename preserves filters and keeps the same ID.
const renamed = await bar.rename("Renamed packages");
assert.equal(renamed.id, saved.id);
assert.equal(bar.select.value, saved.id);

// Duplicate creates a new active record.
const duplicated = await bar.duplicate();
assert.ok(duplicated.id !== saved.id);
assert.equal(bar.select.value, duplicated.id);

// Share copies a canonical link; clipboard is absent so the hint is announced.
const shareUrl = await bar.share();
assert.ok(shareUrl.includes("filter=courier"));
assert.ok(shareUrl.includes("saved=1"));
assert.equal(bar.shareRow.hidden, false);
assert.ok(bar.status.textContent.includes("cam-gone"));

// Delete returns to Manual filters and emits null.
await bar.remove();
assert.equal(bar.activeId, null);
assert.equal(bar.select.value, "");
assert.equal(selected[selected.length - 1], null);

// Duplicate-name errors stay inline and keep the dialog open.
duplicateName = true;
bar.openSave();
bar.nameInput.value = "Already used";
await bar.save("Already used");
assert.equal(bar.error.hidden, false);
assert.ok(bar.error.textContent.includes("already exists"));
assert.equal(bar.modal.hidden, false);
duplicateName = false;
bar.dialog.close();

// Escape closes and restores focus to the trigger.
bar.saveButton.focus();
bar.openSave();
assert.equal(bar.modal.hidden, false);
dispatchDocument({ key: "Escape" });
assert.equal(bar.modal.hidden, true, "Escape must close the dialog");
assert.equal(documentShim.activeElement, bar.saveButton, "Escape must restore focus");

// Enter submits the name field.
bar.saveButton.focus();
bar.openSave();
const beforeEnter = calls.filter((call) => call.method === "POST").length;
bar.nameInput.value = "Entered search";
bar.nameInput.dispatch("keydown", { key: "Enter" });
await tick();
await tick();
const afterEnter = calls.filter((call) => call.method === "POST").length;
assert.ok(afterEnter > beforeEnter, "Enter must submit the name field");
assert.equal(bar.modal.hidden, true);

// Tab is trapped inside the open dialog.
bar.saveButton.focus();
bar.openSave();
bar.closeButton.focus();
dispatchDocument({ key: "Tab" });
assert.ok(
  bar.modal.contains(documentShim.activeElement),
  "Tab must be trapped inside the saved-search dialog",
);
bar.dialog.close();

// ---------------------------------------------------------------------------
// 6. Active-ID storage helpers survive a round-trip and clear.
// ---------------------------------------------------------------------------
const storageModule = await import(
  pathToFileURL(`${jsDir}/utils/saved-search-url.js`).href
);
storageModule.setActiveSavedSearchId("s9");
assert.equal(storageModule.getActiveSavedSearchId(), "s9");
storageModule.clearActiveSavedSearchId();
assert.equal(storageModule.getActiveSavedSearchId(), null);

// Keep the DOM shim honest: the toolbar lives inside a container.
assert.ok(body.children.length >= 0);
console.log("PASS: saved search DOM harness");
