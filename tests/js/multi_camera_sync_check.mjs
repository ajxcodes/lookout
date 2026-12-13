// Pure synchronization-model harness for the multi-camera review.
// Invoked as: node multi_camera_sync_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import path from "node:path";
import { pathToFileURL } from "node:url";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node multi_camera_sync_check.mjs <js-dir>");
  process.exit(2);
}

const sync = await import(
  pathToFileURL(path.join(jsDir, "utils", "multi-camera-sync.js")).href
);
const {
  MULTI_CAMERA_MAX,
  MULTI_CAMERA_MIN,
  SYNC_DRIFT_TOLERANCE_SECONDS,
  SYNC_LAYOUT_BREAKPOINT,
  SYNC_PAGE_STEP_SECONDS,
  buildPaneSources,
  laneModel,
  localDayKey,
  paneCameraTime,
  planSync,
  resolvePaneCamera,
  reviewLayout,
  sharedRange,
  sourceAtTime,
  statusLabel,
} = sync;

const BASE = Date.UTC(2026, 11, 12, 16, 0, 0); // 10:00 local(-06:00)
const minutes = (value) => BASE + value * 60 * 1000;
const iso = (value) => new Date(minutes(value)).toISOString();

const media = (camera, name) => `/media/continuous/${camera}/${name}`;
const segment = (camera, name, start, end) => ({
  camera_id: camera,
  path: `continuous/${camera}/${name}`,
  media_uri: media(camera, name),
  start: iso(start),
  end: iso(end),
  duration: (end - start) * 60,
});
const clip = (id, camera, start, seconds) => ({
  id,
  timestamp: iso(start),
  duration_seconds: seconds,
  media_uri: `/media/${camera}/${id}.mp4`,
});

assert.equal(MULTI_CAMERA_MIN, 2);
assert.equal(MULTI_CAMERA_MAX, 4);
assert.equal(SYNC_DRIFT_TOLERANCE_SECONDS, 0.35);
assert.equal(SYNC_PAGE_STEP_SECONDS, 60);
assert.equal(SYNC_LAYOUT_BREAKPOINT, 960);

// --- buildPaneSources ------------------------------------------------------
const segmentSource = segment("cam-a", "a-1.mp4", 0, 4);
const sources = buildPaneSources({
  segments: [segmentSource],
  events: [
    clip("evt-ok", "cam-a", 1, 30),
    { id: "evt-no-uri", timestamp: iso(2), duration_seconds: 30 },
    { id: "evt-zero", timestamp: iso(2), duration_seconds: 0, media_uri: "/media/x.mp4" },
  ],
});
assert.equal(sources.length, 2, "invalid event clips are dropped");
assert.equal(sources[0].kind, "segment");
assert.equal(sources[1].kind, "event");
assert.ok(sources[1].key.startsWith("event:"));
assert.equal(sources[1].endMs - sources[1].startMs, 30000);
assert.equal(sources[0].durationSeconds, 240);
console.log("PASS: buildPaneSources normalises segments/clips and drops invalid rows");

// --- sourceAtTime: continuous wins over a covering clip --------------------
const overlapping = buildPaneSources({
  segments: [segment("cam-a", "a-1.mp4", 0, 4)],
  events: [clip("evt-1", "cam-a", 1, 30)],
});
assert.equal(sourceAtTime(overlapping, minutes(1) + 5000).kind, "segment");
assert.equal(sourceAtTime(overlapping, minutes(4) + 1000), null);
assert.equal(sourceAtTime([], minutes(1)), null);
console.log("PASS: sourceAtTime prefers continuous media over covering event clips");

// --- paneCameraTime --------------------------------------------------------
assert.equal(paneCameraTime(minutes(1), { skewSeconds: 4, offsetSeconds: 1 }), minutes(1) + 5000);
assert.equal(paneCameraTime(minutes(1), { skewSeconds: -2 }), minutes(1) - 2000);
assert.equal(paneCameraTime(minutes(1), {}), minutes(1));
console.log("PASS: paneCameraTime applies skew and manual offsets in whole seconds");

// --- resolvePaneCamera statuses -------------------------------------------
const continuous = buildPaneSources({ segments: [segment("cam-a", "a-1.mp4", 0, 4)] });
const playing = resolvePaneCamera({ instantMs: minutes(1), sources: continuous });
assert.equal(playing.status, "playing");
assert.equal(playing.mediaSeconds, 60);
assert.equal(playing.effectiveMs, minutes(1));
assert.equal(playing.gap, null);

const gapSources = buildPaneSources({
  segments: [
    segment("cam-b", "b-1.mp4", 0, 2),
    segment("cam-b", "b-2.mp4", 3, 4),
  ],
});
const range = { startMs: minutes(0), endMs: minutes(4) };
const gap = resolvePaneCamera({ instantMs: minutes(2.5), sources: gapSources, range });
assert.equal(gap.status, "gap");
assert.equal(gap.gap.startMs, minutes(2));
assert.equal(gap.gap.endMs, minutes(3));

const headGap = resolvePaneCamera({
  instantMs: minutes(-1),
  sources: gapSources,
  range: { startMs: minutes(-2), endMs: minutes(4) },
});
assert.equal(headGap.status, "gap");
assert.equal(headGap.gap.startMs, minutes(-2));
assert.equal(headGap.gap.endMs, minutes(0));

assert.equal(resolvePaneCamera({ instantMs: minutes(1), sources: [] }).status, "empty");
assert.equal(
  resolvePaneCamera({ instantMs: minutes(1), sources: [], enabled: false }).status,
  "disabled",
);
assert.equal(
  resolvePaneCamera({ instantMs: minutes(1), sources: [], supported: false }).status,
  "unsupported",
);
console.log("PASS: resolvePaneCamera reports playing/gap/empty/disabled/unsupported");

// --- planSync actions ------------------------------------------------------
const resolved = resolvePaneCamera({ instantMs: minutes(1), sources: continuous });
assert.equal(planSync(resolved, { loadedKey: null }).action, "swap");
assert.equal(planSync(resolved, { loadedKey: resolved.source.key, actualSeconds: 60 }).action, "hold");
assert.equal(
  planSync(resolved, { loadedKey: resolved.source.key, actualSeconds: 40 }).action,
  "seek",
);
assert.equal(
  planSync(resolved, { loadedKey: resolved.source.key, actualSeconds: null }).action,
  "seek",
  "unreadable actualSeconds forces a seek",
);
assert.equal(
  planSync(resolved, { loadedKey: resolved.source.key, pendingSeek: true }).action,
  "hold",
);
assert.equal(
  planSync(
    { ...resolved, status: "gap", source: null, mediaSeconds: null },
    { loadedKey: resolved.source.key },
  ).action,
  "pause",
);
console.log("PASS: planSync chooses swap/seek/hold/pause from resolved state");

// --- sharedRange -----------------------------------------------------------
const rangeA = { sources: continuous };
const rangeB = {
  sources: buildPaneSources({ segments: [segment("cam-b", "b-1.mp4", 2, 6)] }),
};
const shared = sharedRange([rangeA, rangeB]);
assert.equal(shared.startMs, minutes(0));
assert.equal(shared.endMs, minutes(6));
assert.equal(sharedRange([{ segments: [], events: [] }]), null);
assert.equal(sharedRange([]), null);
console.log("PASS: sharedRange unions every camera with media and ignores empty ones");

// --- laneModel -------------------------------------------------------------
const lane = laneModel(
  {
    camera_id: "cam-b",
    name: "Backyard",
    status: "playing",
    segments: [
      segment("cam-b", "b-1.mp4", 0, 2),
      segment("cam-b", "b-2.mp4", 3, 4),
    ],
  },
  { startMs: minutes(0), endMs: minutes(4), buckets: 4 },
);
assert.equal(lane.cameraId, "cam-b");
assert.equal(lane.name, "Backyard");
assert.equal(lane.buckets.length, 4);
assert.ok(lane.buckets.some((value) => value > 0));
assert.equal(lane.recordedSeconds, 180);
assert.ok(lane.gapCount >= 1);
console.log("PASS: laneModel exposes coverage buckets, recorded seconds, and holes");

// --- reviewLayout ----------------------------------------------------------
assert.deepEqual(reviewLayout({ count: 3, viewportWidth: 390 }), {
  layout: "single",
  columns: 1,
  activeIndex: 0,
});
assert.deepEqual(reviewLayout({ count: 3, viewportWidth: 1280 }), {
  layout: "grid",
  columns: 3,
  activeIndex: 0,
});
assert.equal(reviewLayout({ count: 5, viewportWidth: 1280 }).columns, 4);
assert.equal(reviewLayout({ count: 3, viewportWidth: 1280, activeIndex: 9 }).activeIndex, 2);
assert.equal(reviewLayout({ count: 3, viewportWidth: 390, activeIndex: -4 }).activeIndex, 0);
console.log("PASS: reviewLayout switches phone single-pane and desktop grid");

// --- statusLabel / localDayKey --------------------------------------------
assert.equal(statusLabel("playing"), "Recording");
assert.match(statusLabel("gap", { instantMs: minutes(1) }), /^No recording at \d{2}:\d{2}:\d{2}$/);
assert.equal(statusLabel("empty"), "No recordings for this day");
assert.equal(statusLabel("disabled"), "Continuous recording is off for this camera");
assert.equal(
  statusLabel("unsupported"),
  "Continuous recording isn't supported for this camera",
);
assert.equal(localDayKey(new Date(2026, 11, 12, 15, 4, 5).getTime()), "2026-12-12");
console.log("PASS: statusLabel copy and localDayKey are defined");

console.log("PASS: multi-camera sync model");
