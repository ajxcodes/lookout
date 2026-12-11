// Headless harness for the advanced event search bar and filtered empty state.
// Invoked as:
//   node event_search_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node event_search_dom_check.mjs <js-dir>");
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

const { EventSearchBar, dateRangeForPreset } = await import(
  pathToFileURL(`${jsDir}/components/event-search.js`).href
);
const { TimelineList } = await import(
  pathToFileURL(`${jsDir}/components/timeline.js`).href
);

// 1. Date maths: one-hour preset is exactly an hour; "Today" spans a full day.
const hour = dateRangeForPreset("hour");
assert.equal(hour.end.getTime() - hour.start.getTime(), 3600000);
const day = dateRangeForPreset("day");
assert.equal(day.end.getTime() - day.start.getTime(), 86400000);

// 2. The real component emits the debounced query and keeps typed selections.
const container = documentShim.createElement("div");
container.className = "event-search-bar";
const emitted = [];
const search = new EventSearchBar({
  container,
  onChange: (filters) => emitted.push(filters),
});

search.setZones([{ id: "driveway", name: "Front Yard" }]);
search.setEntities([{ id: "pet-mochi", name: "Mochi", emoji: "🐕" }]);

const input = container.querySelector(".event-search-input");
assert.ok(input, "search input must render");
input.value = "courier";
input.dispatch("input");
await new Promise((resolve) => setTimeout(resolve, 350));
assert.ok(emitted.length >= 1, "debounced query must emit a change");
assert.equal(emitted[emitted.length - 1].query, "courier");

const presetButton = (key) =>
  container.querySelectorAll(".event-date-btn").find((button) => button.dataset.preset === key);
const hourButton = presetButton("hour");
assert.ok(hourButton, "date preset buttons must render");
hourButton.click();
assert.equal(hourButton.getAttribute("aria-pressed"), "true");
assert.ok(hourButton.classList.contains("active"));

const selects = container.querySelectorAll(".event-filter-select");
assert.equal(selects.length, 3, "threat, zone and entity selects must render");
const [threatSelect, zoneSelect, entitySelect] = selects;
threatSelect.value = "2";
threatSelect.dispatch("change");
zoneSelect.value = "driveway";
zoneSelect.dispatch("change");
entitySelect.value = "Mochi";
entitySelect.dispatch("change");

const filters = search.getFilters();
assert.equal(filters.query, "courier");
assert.equal(filters.preset, "hour");
assert.equal(filters.minThreat, 2);
assert.equal(filters.zoneId, "driveway");
assert.equal(filters.entity, "Mochi");
assert.ok(filters.startTime && filters.endTime, "the preset must resolve a window");

assert.deepEqual(search.activeFilterLabels(), [
  "Search: courier",
  "Date: Last hour",
  "Threat: Medium+",
  "Zone: Front Yard",
  "Entity: Mochi",
]);

// 3. Reset clears every advanced filter and emits the default predicate.
search.reset();
const resetFilters = search.getFilters();
assert.equal(resetFilters.query, "");
assert.equal(resetFilters.preset, "any");
assert.equal(resetFilters.minThreat, null);
assert.equal(resetFilters.zoneId, "");
assert.equal(resetFilters.entity, "");
assert.deepEqual(search.activeFilterLabels(), []);

// 4. The empty timeline renders the active-filter chips plus a working Reset.
const timelineEl = documentShim.createElement("div");
const timeline = new TimelineList({
  container: timelineEl,
  onSelectEvent: () => {},
  onDeleteEvent: () => {},
});
timeline.setCameras([{ id: "cam-front", name: "Front Door", enabled: true }]);
timeline.setEvents([]);

const activeFilters = [
  "Search: courier",
  "Date: Last hour",
  "Threat: Medium+",
  "Zone: Front Yard",
  "Entity: Mochi",
];
let resetCalls = 0;
timeline.setFilterContext({
  label: "All",
  cameraCount: 1,
  enabledCameraCount: 1,
  selectedCameraCount: 1,
  activeFilters,
  onResetFilters: () => {
    resetCalls += 1;
  },
});

const emptyMessage = timelineEl.querySelector(".timeline-empty-message");
assert.ok(emptyMessage, "empty timeline must render the empty message");
assert.equal(emptyMessage.textContent, "No events match the active filters");

const chips = timelineEl
  .querySelectorAll(".timeline-empty-filter-chip")
  .map((chip) => chip.textContent);
assert.deepEqual(chips, activeFilters);

const resetButton = timelineEl.querySelector(".timeline-empty-reset");
assert.ok(resetButton, "empty timeline must render a reset button");
resetButton.click();
assert.equal(resetCalls, 1, "reset button must invoke the callback");

console.log("PASS: event search DOM harness");
