// Headless DOM harness for the synchronized multi-camera review.
// Invoked as: node multi_camera_review_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node multi_camera_review_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();
globalThis.document = documentShim;
globalThis.window = { innerWidth: 1280 };

const { MultiCameraReview } = await import(
  pathToFileURL(path.join(jsDir, "components", "multi-camera-review.js")).href
);
const { PlayerController } = await import(
  pathToFileURL(path.join(jsDir, "components", "player-controller.js")).href
);

const BASE = Date.UTC(2026, 11, 12, 16, 0, 0);
const minutes = (value) => BASE + value * 60 * 1000;
const iso = (value) => new Date(minutes(value)).toISOString();

function makeEl(tag, { id = "", className = "" } = {}) {
  const el = documentShim.createElement(tag);
  if (id) el.id = id;
  if (className) el.className = className;
  return el;
}

function makeVideo() {
  const video = documentShim.createElement("video");
  video.paused = true;
  video.ended = false;
  video.currentTime = 0;
  video.duration = NaN;
  video.readyState = 0;
  video.playbackRate = 1;
  video.loop = false;
  video.muted = true;
  video.volume = 1;
  video.src = "";
  video.srcObject = null;
  video.play = () => {
    video.paused = false;
    return Promise.resolve();
  };
  video.pause = () => {
    video.paused = true;
  };
  video.load = () => {};
  return video;
}

function buildRoot() {
  const root = makeEl("div", { id: "multi-camera-modal" });
  const setup = makeEl("section", { id: "multi-camera-setup", className: "multi-camera-setup" });
  setup.appendChild(makeEl("div", { id: "multi-camera-picker", className: "multi-camera-picker" }));
  setup.appendChild(makeEl("input", { id: "multi-camera-at" }));
  setup.appendChild(makeEl("button", { id: "multi-camera-start" }));
  setup.appendChild(makeEl("p", { id: "multi-camera-setup-status" }));
  root.appendChild(setup);

  const review = makeEl("section", { id: "multi-camera-review", className: "multi-camera-review" });
  review.appendChild(makeEl("button", { id: "multi-camera-play" }));
  review.appendChild(makeEl("button", { id: "multi-camera-prev" }));
  review.appendChild(makeEl("button", { id: "multi-camera-next" }));
  review.appendChild(makeEl("span", { id: "multi-camera-clock" }));
  review.appendChild(makeEl("select", { id: "multi-camera-audio" }));
  review.appendChild(makeEl("div", { id: "multi-camera-scrub" }));
  review.appendChild(makeEl("div", { id: "multi-camera-scrub-playhead" }));
  review.appendChild(makeEl("div", { id: "multi-camera-lanes" }));
  review.appendChild(makeEl("div", { id: "multi-camera-tabs" }));
  review.appendChild(makeEl("div", { id: "multi-camera-panes" }));
  root.appendChild(review);

  root.appendChild(makeEl("button", { id: "multi-camera-close" }));
  return root;
}

const segment = (camera, name, start, end) => ({
  camera_id: camera,
  path: `continuous/${camera}/${name}`,
  media_uri: `/media/continuous/${camera}/${name}`,
  start: iso(start),
  end: iso(end),
  duration: (end - start) * 60,
});

const payload = {
  date: "2026-12-12",
  day_start: iso(0),
  day_end: iso(24 * 60),
  range: { start: iso(0), end: iso(4) },
  overlap: { start: iso(0), end: iso(2) },
  initial_position: iso(0),
  cameras: [
    {
      camera_id: "cam-a",
      name: "Front door",
      supported: true,
      enabled: true,
      state: "idle",
      reason: null,
      segments: [segment("cam-a", "a-1.mp4", 0, 4)],
      events: [],
      clock: { skew_seconds: 0, skew_source: "measured" },
    },
    {
      camera_id: "cam-b",
      name: "Backyard",
      supported: true,
      enabled: true,
      state: "idle",
      reason: null,
      segments: [segment("cam-b", "b-1.mp4", 0, 2), segment("cam-b", "b-2.mp4", 3, 4)],
      events: [],
      clock: { skew_seconds: 2, skew_source: "measured" },
    },
    {
      camera_id: "cam-c",
      name: "Laneway",
      supported: false,
      enabled: false,
      state: "unsupported",
      reason: "Ring continuous recording is unsupported",
      segments: [],
      events: [],
      clock: { skew_seconds: 0, skew_source: "unmeasured" },
    },
  ],
};

const calls = [];
const fetchImpl = async (url) => {
  calls.push(String(url));
  return { ok: true, status: 200, json: async () => payload };
};

const store = new Map();
const storage = {
  getItem: (key) => (store.has(key) ? store.get(key) : null),
  setItem: (key, value) => store.set(key, String(value)),
};
const timers = { setInterval: () => 1, clearInterval: () => {} };
let closeCalls = 0;

const root = buildRoot();
const review = new MultiCameraReview({
  root,
  fetchImpl,
  storage,
  timers,
  now: () => BASE,
  hostNow: () => 0,
  videoFactory: makeVideo,
  createController: ({ video, container, surface }) =>
    new PlayerController({ video, container, surface, dialogOpen: () => false }),
  onClose: () => {
    closeCalls += 1;
  },
});

// --- picker / open ---------------------------------------------------------
review.setCameras([
  { id: "cam-a", name: "Front door" },
  { id: "cam-b", name: "Backyard" },
  { id: "cam-c", name: "Laneway" },
]);
assert.equal(root.querySelectorAll(".multi-camera-option").length, 3);
review.open({ cameraIds: ["cam-a", "cam-b"], at: iso(1) });
assert.equal(review.getSelectedCameraIds().length, 2);
assert.equal(root.querySelector("#multi-camera-setup").hidden, false);
assert.equal(root.querySelector("#multi-camera-review").hidden, true);
assert.match(root.querySelector("#multi-camera-at").value, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/);
console.log("PASS: open renders the 2-4 camera picker and prefills the start time");

// --- start: one pane per camera, all muted --------------------------------
const started = await review.start({ cameraIds: ["cam-a", "cam-b", "cam-c"], at: iso(1) });
assert.equal(started, true);
assert.equal(calls.length, 1);
assert.match(calls[0], /camera_id=cam-a/);
assert.match(calls[0], /camera_id=cam-b/);
assert.match(calls[0], /camera_id=cam-c/);
assert.match(calls[0], /date=2026-12-12/);

const panes = root.querySelectorAll(".multi-camera-pane");
assert.equal(panes.length, 3);
assert.equal(review.panes.length, 3);
review.panes.forEach((entry) => {
  assert.equal(entry.video.muted, true, `${entry.cameraId} starts muted`);
  assert.equal(entry.controller.mode, "event");
  assert.equal(entry.controller.sourceKind, "segment");
});
assert.equal(review.panes[0].status, "playing");
assert.equal(review.panes[1].status, "playing");
assert.equal(review.panes[2].status, "unsupported");
assert.equal(panes[0].dataset.state, "playing");
assert.equal(panes[2].dataset.state, "unsupported");
assert.equal(
  panes[2].querySelectorAll(".multi-camera-status")[0].textContent,
  "Continuous recording isn't supported for this camera",
);
console.log("PASS: start mounts three panes, mutes every video, and states unsupported");

// --- shared seek: both supported panes move to the same wall clock --------
review.setPosition(minutes(1));
review.tick();
assert.equal(review.panes[0].element.dataset.mediaSeconds, "60");
assert.equal(review.panes[1].element.dataset.mediaSeconds, "62");
assert.equal(review.panes[0].status, "playing");
console.log("PASS: seeking moves both cameras to their own media offset (skew preserved)");

// --- gap on one camera never blocks the other -----------------------------
review.setPosition(minutes(2.5));
review.tick();
assert.equal(review.panes[0].status, "playing");
assert.equal(review.panes[1].status, "gap");
assert.equal(review.panes[1].element.dataset.state, "gap");
assert.match(
  review.panes[1].statusEl.textContent,
  /^No recording at \d{2}:\d{2}:\d{2}$/,
);
assert.equal(review.panes[0].element.dataset.mediaSeconds, "150");
console.log("PASS: a gap pane reports its hole while the other keeps playing");

// --- drift correction ------------------------------------------------------
review.panes[0].video.currentTime = 100;
review.panes[0].pendingSeek = false;
review.tick();
assert.ok(
  Math.abs(Number(review.panes[0].video.currentTime) - 150) < 0.001,
  "drifted pane is re-seeked to the shared instant",
);
console.log("PASS: drift beyond tolerance is corrected with a seek");

// --- per-camera offset + persistence --------------------------------------
const offset = review.nudgeOffset("cam-a", 2);
assert.equal(offset, 2);
assert.equal(review.panes[0].element.dataset.mediaSeconds, "152");
assert.match(review.panes[0].offsetEl.textContent, /offset \+2\.0s/);
assert.match(review.panes[0].offsetEl.textContent, /skew \+0\.0s/);
assert.equal(store.get("lookout_multicam_offset_cam-a"), "2");
console.log("PASS: manual camera offsets shift media time and persist");

// --- audio: at most one source --------------------------------------------
review.setAudioCamera("cam-b");
const unmuted = review.panes.filter((entry) => entry.video.muted === false);
assert.equal(unmuted.length, 1);
assert.equal(unmuted[0].cameraId, "cam-b");
review.setAudioCamera(null);
assert.equal(review.panes.filter((entry) => entry.video.muted === false).length, 0);
assert.equal(root.querySelector("#multi-camera-audio").value, "");
console.log("PASS: audio is muted by default and exactly one source can be unmuted");

// --- phone single pane / desktop grid -------------------------------------
review.setLayout(390);
assert.equal(root.querySelector("#multi-camera-panes").dataset.layout, "single");
assert.equal(root.querySelectorAll(".multi-camera-tab").length, 3);
assert.equal(review.panes[0].element.classList.contains("is-active"), true);
assert.equal(review.panes[1].element.classList.contains("is-active"), false);
review.setActivePane(1);
assert.equal(review.panes[1].element.classList.contains("is-active"), true);
const tabs = root.querySelectorAll(".multi-camera-tab");
assert.equal(tabs[1].getAttribute("aria-selected"), "true");
assert.equal(tabs[0].getAttribute("tabindex"), "-1");
tabs[1].dispatch("keydown", { key: "ArrowRight" });
assert.equal(review.activeIndex, 2);
review.setLayout(1280);
assert.equal(root.querySelector("#multi-camera-panes").dataset.layout, "grid");
console.log("PASS: phone switches one pane at a time; desktop renders the grid");

// --- teardown --------------------------------------------------------------
review.close();
assert.equal(closeCalls, 1);
review.panes.forEach((entry) => {
  assert.equal(entry.video.paused, true, `${entry.cameraId} paused on close`);
  assert.equal(entry.video.muted, true, `${entry.cameraId} muted on close`);
  assert.equal(entry.video.src, undefined, `${entry.cameraId} source cleared on close`);
});
assert.equal(root.querySelector("#multi-camera-review").hidden, true);
assert.equal(root.querySelector("#multi-camera-setup").hidden, false);
console.log("PASS: close pauses, mutes, clears sources, and returns to setup");

console.log("PASS: multi-camera review DOM harness");
