// Headless contract harness for the shared PlayerController.
// Invoked as: node tests/js/player_controller_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node player_controller_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();
globalThis.document = documentShim;

const { PlayerController, SEEK_RESOLUTION } = await import(
  pathToFileURL(path.join(jsDir, "components", "player-controller.js")).href
);
const { buildSegmentSource, downloadFilename, formatClock } = await import(
  pathToFileURL(path.join(jsDir, "utils", "playback-source.js")).href
);

function makeVideo() {
  const video = documentShim.createElement("video");
  video.paused = true;
  video.ended = false;
  video.currentTime = 0;
  video.duration = 30;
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

function keyEvent(key, target) {
  return {
    key,
    target,
    defaultPrevented: false,
    prevented: false,
    preventDefault() {
      this.prevented = true;
      this.defaultPrevented = true;
    },
  };
}

const video = makeVideo();
const container = documentShim.createElement("div");
const surface = documentShim.createElement("div");
const seekGroup = documentShim.createElement("div");
const seekInput = documentShim.createElement("input");
const timeLabel = documentShim.createElement("span");
seekInput.value = "0";

const controller = new PlayerController({
  video,
  container,
  surface,
  seekGroup,
  seekInput,
  timeLabel,
  dialogOpen: () => false,
});

// The slider geometry is owned by the controller and matches its constant, so
// the `#player-seek` markup cannot drift from the seek math.
assert.equal(SEEK_RESOLUTION, 1000);
assert.equal(String(seekInput.max), String(SEEK_RESOLUTION));
assert.equal(String(seekInput.min), "0");
assert.equal(String(seekInput.step), "1");

// --- Mode + source-kind contract ------------------------------------------
assert.equal(controller.setMode("event"), "event");
assert.equal(controller.setMode("event"), "event");
assert.equal(container.dataset.mode, "event");
assert.equal(surface.dataset.mode, "event");
assert.equal(controller.setSourceKind("segment"), "segment");
assert.equal(container.dataset.sourceKind, "segment");
assert.equal(surface.dataset.sourceKind, "segment");
assert.equal(controller.setSourceKind("story"), "story");
assert.equal(controller.setMode("live"), "live");
assert.equal(container.dataset.mode, "live");
assert.equal(surface.dataset.mode, "live");
assert.equal(container.dataset.sourceKind, "live");
assert.equal(seekInput.value, "0", "live mode resets the seek UI");

// --- Seek math -------------------------------------------------------------
controller.setMode("event");
controller.setSourceKind("event");
controller.setSeekable(true);
video.duration = 30;
video.currentTime = 1;
assert.equal(controller.seekBy(-3), 0, "seekBy(-3) clamps to the start");
video.currentTime = 29;
assert.equal(controller.seekBy(5), 30, "seekBy(5) clamps to the duration");
assert.equal(controller.seekFraction(0.5), 15, "seekFraction(0.5) sets half");
video.currentTime = 12;
controller.handleNavigationKey(keyEvent("Home", surface));
assert.equal(video.currentTime, 0, "Home seeks to the start");
controller.handleNavigationKey(keyEvent("End", surface));
assert.equal(video.currentTime, 30, "End seeks to the end");

// --- Volume clamps ---------------------------------------------------------
video.volume = 0.95;
assert.equal(controller.nudgeVolume(0.1), 1);
video.volume = 0.2;
assert.equal(controller.nudgeVolume(-1), 0);

// --- Speed / loop / mute ---------------------------------------------------
video.playbackRate = 1;
assert.equal(controller.setSpeed(1.5), true);
assert.equal(video.playbackRate, 1.5);
assert.equal(controller.toggleLoop(), true);
assert.equal(video.loop, true);
assert.equal(controller.toggleLoop(), false);
assert.equal(video.loop, false);
video.muted = false;
assert.equal(controller.toggleMuted(), true);
assert.equal(video.muted, true);
assert.equal(controller.setVolume(2), 1);
assert.equal(controller.setVolume(-1), 0);

// --- Download target + segment filename -----------------------------------
const segment = {
  camera_id: "cam1",
  path: "continuous/cam1/2026-12-10_12-00-00.mp4",
  media_uri: "/media/continuous/cam1/2026-12-10_12-00-00.mp4",
  start: "2026-12-10T12:00:00-06:00",
  duration: 3600,
};
const source = buildSegmentSource(segment, [{ id: "cam1", name: "Cam 1" }]);
assert.equal(source.kind, "segment");
assert.ok(source.mediaItem.media_uri.includes("12-00-00"));
assert.equal(formatClock(5), "0:05");
assert.equal(formatClock(65), "1:05");
assert.equal(formatClock(3909), "1:05:09");
const filename = downloadFilename(source.mediaItem);
assert.equal(filename, "cam1_2026-12-10T12-00-00-06-00.mp4");

const anchors = [];
const originalCreate = documentShim.createElement.bind(documentShim);
documentShim.createElement = (tag) => {
  const el = originalCreate(tag);
  if (String(tag).toLowerCase() === "a") anchors.push(el);
  return el;
};
controller.setDownloadTarget("http://example.test/segment.mp4", filename);
assert.equal(controller.download(), true);
assert.equal(anchors.length, 1);
assert.equal(anchors[0].href, "http://example.test/segment.mp4");
assert.equal(anchors[0].download, filename);

// --- Snapshot / live guards ------------------------------------------------
controller.setSeekable(false);
assert.equal(seekGroup.hidden, true, "setSeekable(false) hides the seek group");
assert.equal(seekInput.disabled, true, "setSeekable(false) disables the range input");
assert.equal(controller.setSpeed(2), false);
assert.equal(controller.download(), false);
assert.equal(controller.seekBy(5), null);
controller.setSeekable(true);
assert.equal(seekGroup.hidden, false);
assert.equal(seekInput.disabled, false, "setSeekable(true) re-enables the range input");

controller.setMode("live");
const liveTime = (video.currentTime = 10);
assert.equal(controller.seekBy(5), null, "live media is not seekable");
assert.equal(video.currentTime, liveTime);
assert.equal(controller.setSpeed(2), false);
assert.equal(controller.download(), false);
video.volume = 0.5;
controller.handleNavigationKey(keyEvent("ArrowUp", surface));
assert.equal(video.volume, 0.6, "volume keys stay live in live mode");
controller.handleNavigationKey(keyEvent("ArrowDown", surface));
assert.ok(Math.abs(video.volume - 0.5) < 1e-9);

// --- Keyboard map ----------------------------------------------------------
controller.setMode("event");
controller.setSeekable(true);
video.duration = 30;
video.currentTime = 10;
const right = keyEvent("ArrowRight", surface);
controller.handleNavigationKey(right);
assert.equal(video.currentTime, 15, "ArrowRight seeks +5");
assert.equal(right.prevented, true);

const inputTarget = documentShim.createElement("input");
video.currentTime = 10;
const inputKey = keyEvent("ArrowRight", inputTarget);
controller.handleNavigationKey(inputKey);
assert.equal(video.currentTime, 10, "INPUT targets keep their own keys");
assert.equal(inputKey.prevented, false);

controller.dialogOpen = () => true;
video.currentTime = 10;
const dialogKey = keyEvent("ArrowLeft", surface);
controller.handleNavigationKey(dialogKey);
assert.equal(video.currentTime, 10, "an open dialog owns its keys");
assert.equal(dialogKey.prevented, false);
controller.dialogOpen = () => false;

video.currentTime = 10;
const tabKey = keyEvent("Tab", surface);
const volumeBefore = video.volume;
controller.handleNavigationKey(tabKey);
assert.equal(video.currentTime, 10, "Tab is never intercepted");
assert.equal(video.volume, volumeBefore);
assert.equal(tabKey.prevented, false);

// --- Listener lifecycle ----------------------------------------------------
assert.equal(video.listeners.timeupdate.length, 1, "listeners bind exactly once");
controller.destroy();
assert.equal(video.listeners.timeupdate.length, 0, "destroy removes the listeners");
assert.equal(seekInput.listeners.input.length, 0, "destroy removes seek listeners");

console.log(
  "PASS: player controller mode/kind contract, seek math, seek visibility/disabled state, "
    + "volume, speed/loop/mute, segment download, keyboard map, no Tab handling, "
    + "single listener binding",
);
