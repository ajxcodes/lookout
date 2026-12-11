// Headless DOM harness for the scrubber loading/error/empty state machine
// (#237). Runs the real TimelineScrubber against the shared DOM shim and proves
// a pending or failed first page can never paint a false "0 events".
// Invoked as:
//   node scrubber_loading_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node scrubber_loading_dom_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();
globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost" },
  addEventListener() {},
  removeEventListener() {},
};
globalThis.localStorage = {
  getItem: () => null,
  setItem() {},
  removeItem() {},
};

const { TimelineScrubber } = await import(
  pathToFileURL(`${jsDir}/components/scrubber.js`).href
);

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

const windowStart = new Date(Date.UTC(2026, 11, 8, 12, 0, 0));
const windowEnd = new Date(Date.UTC(2026, 11, 9, 12, 0, 0));
const bucketMs = (windowEnd.getTime() - windowStart.getTime()) / 48;
const buckets = Array.from({ length: 48 }, (_, index) => ({
  start: new Date(windowStart.getTime() + index * bucketMs).toISOString(),
  end: new Date(windowStart.getTime() + (index + 1) * bucketMs).toISOString(),
  count: index === 7 ? 7 : 0,
}));
const histogram = {
  start: windowStart.toISOString(),
  end: windowEnd.toISOString(),
  bucket_seconds: bucketMs / 1000,
  total: 620,
  buckets,
};

const container = documentShim.createElement("div");
const scrubber = new TimelineScrubber({ container, onTimeSelect() {} });

function headerHtml() {
  const header = container.querySelector(".scrubber-header");
  assert.ok(header, "scrubber must render its header");
  return header.innerHTML;
}

function track() {
  return container.querySelector(".scrubber-track-container");
}

const result = {};

// 1. A fresh scrubber has no data. The focus-view startup path calls
//    setCoverage(null); the normalized value is unchanged, so it must not
//    paint anything at all (in particular no "0 events").
scrubber.setCoverage(null);
result.fresh = {
  empty: container.children.length === 0 && container.innerHTML === "",
  hasZero: container.innerHTML.includes("0 events"),
};
assert.equal(result.fresh.empty, true, "setCoverage(null) must not render before data");
assert.equal(result.fresh.hasZero, false, "a fresh scrubber must never show 0 events");

// 2. The first-page request starts: the header announces loading and the track
//    is a shimmering, non-interactive skeleton.
scrubber.setLoading(true);
const loadingTrack = track();
result.loading = {
  label: headerHtml(),
  role: loadingTrack ? loadingTrack.getAttribute("role") : null,
  disabled: loadingTrack ? loadingTrack.getAttribute("aria-disabled") : null,
  busy: loadingTrack ? loadingTrack.getAttribute("aria-busy") : null,
  ariaLabel: loadingTrack ? loadingTrack.getAttribute("aria-label") : null,
  segments: container.querySelectorAll(".heat-segment").length,
  hasZero: headerHtml().includes("0 events"),
  hasSliderNow: loadingTrack ? loadingTrack.getAttribute("aria-valuenow") : null,
  hasSliderMax: loadingTrack ? loadingTrack.getAttribute("aria-valuemax") : null,
};
assert.ok(result.loading.label.includes("Loading events…"), "loading label expected");
assert.equal(result.loading.role, "progressbar", "pending track is an indeterminate progressbar");
assert.equal(result.loading.disabled, "true", "pending track is aria-disabled");
assert.equal(result.loading.busy, "true", "pending track must be aria-busy");
assert.equal(result.loading.ariaLabel, "Loading event timeline");
assert.equal(result.loading.segments, 48, "skeleton draws one segment per bucket");
assert.equal(result.loading.hasZero, false, "pending load must never show 0 events");
assert.equal(result.loading.hasSliderNow, null, "pending progressbar carries no slider value");
assert.equal(result.loading.hasSliderMax, null, "pending track installs no slider range");

// 3. The aggregates settle: the real count replaces the skeleton and the
//    interactive track is installed again.
scrubber.clearLoading();
scrubber.setEvents(Array.from({ length: 10 }, (_, index) => makeEvent(index)), {
  total: 620,
  histogram,
});
const countTrack = track();
result.count = {
  label: headerHtml(),
  busy: countTrack ? countTrack.getAttribute("aria-busy") : null,
  segments: container.querySelectorAll(".heat-segment").length,
  hasSliderMax: countTrack ? countTrack.getAttribute("aria-valuemax") : null,
};
assert.ok(result.count.label.includes("10 of 620 events"), "real count expected");
assert.equal(result.count.busy, null, "settled track must not stay aria-busy");
assert.equal(result.count.segments, 48, "histogram still drives 48 segments");
assert.equal(result.count.hasSliderMax, "100", "settled track is interactive");

// 4. A failed first page renders an error label, never a zero.
scrubber.setError("Events unavailable");
result.error = {
  label: headerHtml(),
  hasZero: headerHtml().includes("0 events"),
  role: track() ? track().getAttribute("role") : null,
  disabled: track() ? track().getAttribute("aria-disabled") : null,
  ariaLabel: track() ? track().getAttribute("aria-label") : null,
};
assert.ok(result.error.label.includes("Events unavailable"), "error label expected");
assert.equal(result.error.hasZero, false, "failed load must never show 0 events");
assert.equal(result.error.role, "progressbar", "error track is not a slider either");
assert.equal(result.error.disabled, "true", "error track is aria-disabled");
assert.equal(result.error.ariaLabel, "Event timeline unavailable");

// 5. An explicit empty reason (no camera selected) is not a zero either.
scrubber.setEmpty("No cameras selected");
result.empty = { label: headerHtml(), hasZero: headerHtml().includes("0 events") };
assert.ok(result.empty.label.includes("No cameras selected"), "empty reason expected");
assert.equal(result.empty.hasZero, false, "scope-empty reason must not read as 0 events");

// 6. A completed empty response is honest: "0 events" is allowed here.
scrubber.setEvents([], { total: 0, loading: false });
result.honestZero = { label: headerHtml(), busy: track() ? track().getAttribute("aria-busy") : null };
assert.ok(result.honestZero.label.includes("0 events"), "a settled empty response may say 0 events");
assert.equal(result.honestZero.busy, null);

console.log("RESULT=" + JSON.stringify(result));
console.log("PASS: scrubber loading state DOM harness");
