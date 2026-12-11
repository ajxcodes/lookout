// Headless DOM harness for cursor pagination and server-histogram scrubber density.
// Invoked as:
//   node event_pagination_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node event_pagination_dom_check.mjs <js-dir>");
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

function makeEvent(index) {
  return {
    id: `evt-${String(index).padStart(3, "0")}`,
    camera_id: "cam-1",
    timestamp: new Date(Date.UTC(2026, 11, 9, 12, 0, index)).toISOString(),
    category: "vehicle",
    threat_level: 1,
    summary: `event ${index}`,
    metadata: {},
    matched_entities: [],
  };
}

// TR-11: loadMore renders local chunks first, then requests the next cursor
// page exactly once; appendEvents merges by id.
const { TimelineList } = await import(
  pathToFileURL(`${jsDir}/components/timeline.js`).href
);

const timelineEl = documentShim.createElement("div");
const timeline = new TimelineList({
  container: timelineEl,
  onSelectEvent() {},
  onDeleteEvent() {},
});

let requests = 0;
timeline.setOnRequestMore(() => {
  requests += 1;
});
timeline.setHasMore(true);
timeline.setEvents(Array.from({ length: 60 }, (_, index) => makeEvent(index)));
assert.equal(timeline.visibleCount, 25, "setEvents must reset the visible window");

timeline.loadMore();
assert.equal(requests, 0, "the first local chunk must not request a page");
assert.equal(timeline.visibleCount, 50);

timeline.loadMore();
assert.equal(requests, 0, "the second local chunk must not request a page");
assert.equal(timeline.visibleCount, 60);

timeline.loadMore();
assert.equal(requests, 1, "the end of the loaded window requests exactly one page");

timeline.setEvents(Array.from({ length: 60 }, (_, index) => makeEvent(index)));
timeline.appendEvents([
  makeEvent(59),
  makeEvent(60),
  makeEvent(61),
  makeEvent(62),
  makeEvent(63),
]);
assert.equal(timeline.events.length, 64, "an appended page adds only its new rows");
assert.equal(new Set(timeline.events.map((event) => event.id)).size, 64);

// TR-12: scrubber density comes from server histogram buckets.
const { TimelineScrubber } = await import(
  pathToFileURL(`${jsDir}/components/scrubber.js`).href
);

const scrubberEl = documentShim.createElement("div");
const scrubber = new TimelineScrubber({
  container: scrubberEl,
  onTimeSelect() {},
});

const windowStart = new Date(Date.UTC(2026, 11, 8, 12, 0, 0));
const windowEnd = new Date(Date.UTC(2026, 11, 9, 12, 0, 0));
const bucketMs = (windowEnd.getTime() - windowStart.getTime()) / 48;
const buckets = Array.from({ length: 48 }, (_, index) => ({
  start: new Date(windowStart.getTime() + index * bucketMs).toISOString(),
  end: new Date(windowStart.getTime() + (index + 1) * bucketMs).toISOString(),
  count: index === 7 ? 7 : 0,
}));

scrubber.setEvents(Array.from({ length: 10 }, (_, index) => makeEvent(index)), {
  total: 620,
  histogram: {
    start: windowStart.toISOString(),
    end: windowEnd.toISOString(),
    bucket_seconds: bucketMs / 1000,
    total: 620,
    buckets,
  },
});

const header = scrubberEl.querySelector(".scrubber-header");
assert.ok(header, "scrubber must render its header");
assert.ok(
  header.innerHTML.includes("10 of 620 events"),
  "header must compare loaded rows with the filtered server total"
);

const segments = scrubberEl.querySelectorAll(".heat-segment");
assert.equal(segments.length, 48, "one segment per histogram bucket");
assert.equal(segments[7].title, "7 event(s)");
assert.equal(segments[0].style.backgroundColor, "transparent");

console.log("PASS: event pagination DOM harness");
