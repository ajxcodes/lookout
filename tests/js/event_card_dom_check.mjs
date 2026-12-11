// Headless DOM harness for the timeline event card (TR-3).
// Renders the real TimelineList and checks typed badges, humanized category
// labels, alt text, summary tooltip removal, and the archive tier.
// Invoked as:
//   node event_card_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node event_card_dom_check.mjs <js-dir>");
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

const { TimelineList } = await import(
  pathToFileURL(`${jsDir}/components/timeline.js`).href
);

const container = documentShim.createElement("div");
const timeline = new TimelineList({
  container,
  onSelectEvent: () => {},
  onDeleteEvent: () => {},
});

const now = Date.now();
const events = [
  {
    id: "elim",
    camera_id: "side-yard",
    timestamp: new Date(now - 5 * 60 * 1000).toISOString(),
    category: "pet_elimination",
    is_pet_elimination: true,
    threat_level: 0,
    summary: "legacy copy",
    matched_entities: ["Blue Car", "Biscuit"],
    matched_entity_types: { "Blue Car": "vehicle", Biscuit: "pet" },
    metadata: { storage_tier: "archive" },
  },
  {
    id: "elim-vehicle",
    camera_id: "side-yard",
    timestamp: new Date(now - 9 * 60 * 1000).toISOString(),
    category: "pet_elimination",
    is_pet_elimination: true,
    threat_level: 0,
    summary: "legacy copy",
    matched_entities: ["Blue Car"],
    matched_entity_types: { "Blue Car": "vehicle" },
    metadata: {},
  },
  {
    id: "pet",
    camera_id: "side-yard",
    timestamp: new Date(now - 12 * 60 * 1000).toISOString(),
    category: "known_pet",
    is_pet_elimination: false,
    threat_level: 0,
    summary: "Biscuit on the lawn",
    matched_entities: ["Biscuit"],
    matched_entity_types: { Biscuit: "pet" },
    metadata: {},
  },
  {
    id: "false",
    camera_id: "side-yard",
    timestamp: new Date(now - 20 * 60 * 1000).toISOString(),
    category: "false_positive",
    is_pet_elimination: false,
    threat_level: 0,
    summary: "Wind in the shrubs",
    matched_entities: [],
    matched_entity_types: {},
    metadata: {},
  },
];

timeline.setCameras([{ id: "side-yard", name: "Side Yard", enabled: true }]);
timeline.setEvents(events);

const cards = container.querySelectorAll(".event-card");
assert.equal(cards.length, 4, "timeline must render one card per event");
const htmlById = new Map(cards.map((card) => [card.dataset.eventId, card.innerHTML]));

const eliminationHtml = htmlById.get("elim");
assert.ok(eliminationHtml, "elimination card must render");
assert.ok(
  eliminationHtml.includes("🐶 Biscuit"),
  "the pet-typed entity must render a pet badge"
);
assert.ok(
  eliminationHtml.includes("🚗 Blue Car"),
  "the vehicle-typed entity must render a vehicle badge"
);
assert.ok(
  eliminationHtml.includes("Pet elimination detected — Biscuit"),
  "elimination badge must name the pet-typed entity"
);
assert.ok(
  !eliminationHtml.includes("Pet elimination detected — Blue Car"),
  "elimination badge must not name the vehicle"
);
assert.ok(
  eliminationHtml.includes(">Archive<") && !eliminationHtml.includes("(ms)"),
  "archive tier must render without a stray (ms) fragment"
);
assert.ok(
  !/class="event-summary"[^>]*title=/.test(eliminationHtml),
  "the summary must not rely on a hover-only title attribute"
);
assert.ok(
  eliminationHtml.includes(">Pet elimination<"),
  "the category pill must render the human label"
);

// AC6 guard: a vehicle-typed sole match must never be named as the pet. The
// badge must fall back to the neutral copy while still badge-ing the entity.
const vehicleOnlyHtml = htmlById.get("elim-vehicle");
assert.ok(vehicleOnlyHtml, "vehicle-only elimination card must render");
const vehicleOnlyBadge = vehicleOnlyHtml.match(
  /class="entity-badge elimination">([^<]*)</
);
assert.ok(vehicleOnlyBadge, "the vehicle-only card must render an elimination badge");
assert.equal(
  vehicleOnlyBadge[1].trim(),
  "🐾 Pet elimination detected",
  "a vehicle-typed sole match must not be named as the elimination pet"
);
assert.ok(
  !vehicleOnlyBadge[1].includes("Blue Car"),
  "the elimination badge must never contain the vehicle name"
);
assert.ok(
  vehicleOnlyHtml.includes("🚗 Blue Car"),
  "the vehicle-typed entity must still render as a vehicle badge"
);

const petHtml = htmlById.get("pet");
assert.ok(petHtml.includes(">Known pet<"), "known_pet must render as 'Known pet'");
assert.ok(!petHtml.includes("known_pet"), "the raw category token must not leak");

const falseHtml = htmlById.get("false");
assert.ok(
  falseHtml.includes(">False positive<"),
  "false_positive must render as 'False positive'"
);

const alt = eliminationHtml.match(/class="event-thumb"[^>]*alt="([^"]*)"/);
assert.ok(alt, "the thumbnail must carry alt text");
assert.ok(
  alt[1].startsWith("Pet elimination on Side Yard"),
  `alt text must name the category and camera, got ${JSON.stringify(alt[1])}`
);
assert.notEqual(alt[1], "Event poster", "alt text must be event-specific");

const camTag = eliminationHtml.match(/<span class="event-camera-tag"([^>]*)>/);
assert.ok(camTag, "the camera tag must render");
assert.ok(
  camTag[1].includes('title="Side Yard"'),
  "the camera tag must keep the full name in its tooltip"
);
assert.ok(
  !camTag[1].includes("aria-label="),
  "the camera tag must not duplicate its visible text in aria-label"
);

console.log("PASS: event card DOM harness");
