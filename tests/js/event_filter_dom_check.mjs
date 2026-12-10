// Headless DOM harness for the viewer filter chips, counts, and empty state.
// Invoked as:
//   node event_filter_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node event_filter_dom_check.mjs <js-dir>");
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
  location: { protocol: "http:", host: "localhost" },
  addEventListener() {},
  removeEventListener() {},
  sessionStorage: memoryStorage(),
  localStorage: memoryStorage(),
};
globalThis.localStorage = globalThis.window.localStorage;

// 1. Chip taxonomy: 17 canonical tokens in display order.
const EXPECTED_CHIPS = [
  ["all", "All"],
  ["all_events", "All events"],
  ["doorbell", "Doorbell"],
  ["person", "Person"],
  ["resident", "Residents"],
  ["vehicle", "Vehicles"],
  ["courier", "Couriers"],
  ["food", "Food"],
  ["package", "Packages"],
  ["pet", "Pets"],
  ["known_pet", "Known pet"],
  ["pet_elimination", "Pet Elimination"],
  ["wildlife", "Wildlife"],
  ["threat", "Threats"],
  ["audio", "Audio"],
  ["manual_capture", "Manual"],
  ["ignored", "Ignored"],
];

const { CategoryFilter } = await import(
  pathToFileURL(`${jsDir}/components/filters.js`).href
);

const filterBar = documentShim.createElement("div");
const changes = [];
const filters = new CategoryFilter({
  container: filterBar,
  onFilterChange: (id) => changes.push(id),
});

const chips = filterBar.querySelectorAll(".filter-chip");
assert.equal(chips.length, 17, "chip bar must render the full 17-chip taxonomy");
assert.deepEqual(
  chips.map((chip) => chip.dataset.cat),
  EXPECTED_CHIPS.map(([id]) => id),
  "chip ids must be canonical filter tokens in display order"
);
assert.deepEqual(
  chips.map((chip) => chip.querySelector(".filter-label").textContent),
  EXPECTED_CHIPS.map(([, label]) => label),
  "chip labels must match the design table"
);
assert.equal(filters.getActiveLabel(), "All");

// 2. Counts: a numeric count renders a .filter-count badge only on that chip.
const chipById = (id) =>
  filterBar.querySelectorAll(".filter-chip").find((chip) => chip.dataset.cat === id);

filters.setCounts({ vehicle: 4 });
const vehicleBadge = chipById("vehicle").querySelector(".filter-count");
assert.ok(vehicleBadge, "Vehicles chip must render a count badge");
assert.equal(vehicleBadge.textContent, "4");
assert.equal(
  chipById("person").querySelector(".filter-count"),
  null,
  "chips without a numeric count must not render a badge"
);

// 3. Clicking a chip calls onFilterChange with the canonical token.
chipById("wildlife").click();
assert.deepEqual(changes, ["wildlife"]);
assert.equal(filters.getActiveLabel(), "Wildlife");
assert.ok(
  chipById("wildlife").classList.contains("active"),
  "clicked chip must become active"
);

// 4. Empty state: filter-specific copy and the camera-selection branch.
const { TimelineList } = await import(
  pathToFileURL(`${jsDir}/components/timeline.js`).href
);
const timelineEl = documentShim.createElement("div");
const timeline = new TimelineList({
  container: timelineEl,
  onSelectEvent: () => {},
  onDeleteEvent: () => {},
});

timeline.setCameras([{ id: "front-door", name: "Front Door", enabled: true }]);
timeline.setEvents([]);
timeline.setFilterContext({
  label: "Wildlife",
  cameraCount: 1,
  enabledCameraCount: 1,
  selectedCameraCount: 1,
});
const wildlifeEmpty = timelineEl.querySelector(".timeline-empty-message");
assert.ok(wildlifeEmpty, "empty timeline must render the empty message");
assert.equal(wildlifeEmpty.textContent, "No wildlife events in the selected cameras");

timeline.setFilterContext({
  label: "All",
  cameraCount: 1,
  enabledCameraCount: 1,
  selectedCameraCount: 0,
});
const cameraEmpty = timelineEl.querySelector(".timeline-empty-message");
assert.equal(
  cameraEmpty.textContent,
  "No cameras selected — choose a camera in the Cameras menu to see events"
);

timeline.setFilterContext({
  label: "Ignored",
  cameraCount: 1,
  enabledCameraCount: 1,
  selectedCameraCount: 1,
});
assert.equal(
  timelineEl.querySelector(".timeline-empty-message").textContent,
  "No ignored events — nothing has been marked as a false positive"
);

console.log("PASS: event filter DOM harness");
