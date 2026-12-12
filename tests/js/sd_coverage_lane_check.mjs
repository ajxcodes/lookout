// Headless DOM harness for the interactive continuous coverage lane.
// Invoked as: node sd_coverage_lane_check.mjs <path-to-static/js>

import path from "node:path";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node sd_coverage_lane_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();
globalThis.document = documentShim;
globalThis.window = {};

const moduleUrl = pathToFileURL(
  path.join(jsDir, "components", "scrubber.js"),
).href;
const { TimelineScrubber } = await import(moduleUrl);

const container = documentShim.createElement("div");
const selected = [];
const misses = [];
const scrubber = new TimelineScrubber({ container, onTimeSelect: () => {} });
scrubber.onSegmentSelect = (segment) => selected.push(segment);
scrubber.onCoverageMiss = (instant) => misses.push(instant);
scrubber.setEvents([], {});

const day = "2026-12-11";
const segment = (name, start, end) => ({
  camera_id: "cam1",
  path: `continuous/cam1/${name}`,
  media_uri: `/media/continuous/cam1/${name}`,
  size: 1000,
  start: `${day}T${start}-06:00`,
  end: `${day}T${end}-06:00`,
  duration: 3600,
  in_progress: false,
});

scrubber.setCoverage({
  supported: true,
  source: "continuous",
  cameraId: "cam1",
  cameraName: "Cam 1",
  day,
  start: `${day}T00:00:00-06:00`,
  end: `${day}T23:59:59-06:00`,
  intervals: [
    { start: `${day}T00:00:00-06:00`, end: `${day}T06:00:00-06:00` },
    { start: `${day}T12:00:00-06:00`, end: `${day}T13:00:00-06:00` },
  ],
  gaps: [],
  segments: [
    segment("2026-12-11_00-00-00.mp4", "00:00:00", "06:00:00"),
    segment("2026-12-11_12-00-00.mp4", "12:00:00", "13:00:00"),
  ],
  inProgress: false,
});

const track = container.querySelector(".sd-coverage-track");
if (!track) throw new Error("coverage lane track did not render");
if (track.getAttribute("role") !== "slider") throw new Error("track is not a slider");
if (String(track.tabIndex) !== "0") throw new Error("track is not focusable");
track.getBoundingClientRect = () => ({ left: 0, width: 2400, top: 0, height: 10 });

scrubber.setCoverageFraction(0.51);
const firstValue = Number(track.getAttribute("aria-valuenow"));
if (!Number.isFinite(firstValue)) throw new Error("aria-valuenow missing");

track.dispatch("keydown", { key: "ArrowRight" });
const advanced = Number(track.getAttribute("aria-valuenow"));
if (!(advanced > firstValue)) {
  throw new Error(`ArrowRight did not advance the playhead: ${firstValue} -> ${advanced}`);
}

track.dispatch("keydown", { key: "Enter" });
if (selected.length !== 1 || !selected[0].media_uri.includes("12-00-00")) {
  throw new Error("Enter did not open the containing segment");
}

selected.length = 0;
track.dispatch("click", { clientX: 1800 });
const status = container.querySelector(".sd-coverage-status");
if (!status || !status.textContent.includes("No recording at")) {
  throw new Error("uncovered click did not announce No recording");
}
if (!String(track.getAttribute("aria-valuetext")).includes("no recording")) {
  throw new Error("aria-valuetext did not include no recording");
}
if (selected.length !== 0) throw new Error("uncovered click opened a segment");

track.dispatch("keydown", { key: "End" });
track.dispatch("keydown", { key: "Enter" });
if (selected.length !== 0 || misses.length === 0) {
  throw new Error("uncovered keyboard activation did not report a miss");
}

console.log("PASS: coverage lane is keyboard operable and reports uncovered time");
