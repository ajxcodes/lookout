// Headless contract harness for the capability-driven scrubber lane (#271).
//
// A camera without continuous recording must read as an events timeline and
// must not paint a continuous coverage lane; switching back to a continuous
// provider restores both. Runs the real TimelineScrubber against the shared
// DOM shim.
//
// Invoked as:
//   node phone_scrubber_lane_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node phone_scrubber_lane_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();
globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost" },
  addEventListener() {},
  removeEventListener() {},
};

const { TimelineScrubber } = await import(
  pathToFileURL(`${jsDir}/components/scrubber.js`).href
);

const windowStart = new Date(Date.UTC(2026, 11, 10, 12, 0, 0));
const windowEnd = new Date(Date.UTC(2026, 11, 11, 12, 0, 0));
const bucketMs = (windowEnd.getTime() - windowStart.getTime()) / 48;
const buckets = Array.from({ length: 48 }, (_, index) => ({
  start: new Date(windowStart.getTime() + index * bucketMs).toISOString(),
  end: new Date(windowStart.getTime() + (index + 1) * bucketMs).toISOString(),
  count: index % 6 === 0 ? index + 1 : 0,
}));
const histogram = {
  start: windowStart.toISOString(),
  end: windowEnd.toISOString(),
  bucket_seconds: bucketMs / 1000,
  total: 120,
  buckets,
};

const container = documentShim.createElement("div");
const scrubber = new TimelineScrubber({ container, onTimeSelect() {} });

function headerText() {
  const header = container.querySelector(".scrubber-header");
  assert.ok(header, "scrubber must render its header");
  return header.innerHTML;
}

function laneMode() {
  return container.querySelector(".timeline-scrubber").dataset.laneMode;
}

scrubber.setEvents(
  Array.from({ length: 6 }, (_, index) => ({
    id: `evt-${index}`,
    camera_id: "backyard",
    timestamp: new Date(windowStart.getTime() + index * 3600_000).toISOString(),
    summary: `event ${index}`,
  })),
  { total: 120, histogram }
);
assert.ok(
  headerText().includes("24-Hour Continuous Scrubber"),
  "a fresh scrubber keeps the continuous label"
);
assert.equal(laneMode(), "continuous");

scrubber.setCoverage({
  supported: true,
  source: "continuous",
  cameraName: "Backyard",
  day: "2026-12-11",
  start: windowStart.toISOString(),
  end: windowEnd.toISOString(),
  intervals: [{ start: windowStart.toISOString(), end: windowEnd.toISOString() }],
});
assert.ok(
  container.querySelector(".sd-coverage-lane"),
  "continuous mode renders the coverage lane"
);

scrubber.setLaneMode({ mode: "events" });
assert.ok(headerText().includes("Events Timeline"), "events mode relabels the lane");
assert.equal(laneMode(), "events");
assert.equal(
  container.querySelector(".sd-coverage-lane"),
  null,
  "events mode must suppress the continuous coverage lane"
);

scrubber.setLaneMode({ mode: "continuous" });
assert.ok(
  headerText().includes("24-Hour Continuous Scrubber"),
  "continuous mode restores the label"
);
assert.equal(laneMode(), "continuous");
assert.ok(
  container.querySelector(".sd-coverage-lane"),
  "continuous mode restores the coverage lane"
);

console.log(
  "RESULT=" +
    JSON.stringify({
      eventsLabel: "Events Timeline",
      continuousLabel: "24-Hour Continuous Scrubber",
      eventsLaneHidden: true,
      continuousLaneRestored: true,
    })
);
console.log("PASS: scrubber lane follows the recording capability");
