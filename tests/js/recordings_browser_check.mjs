// Headless DOM harness for the continuous-recordings browser.
// Invoked as: node recordings_browser_check.mjs <path-to-static/js>

import path from "node:path";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node recordings_browser_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();
globalThis.document = documentShim;
globalThis.window = { sessionStorage: null };

const moduleUrl = pathToFileURL(
  path.join(jsDir, "components", "recordings-browser.js"),
).href;
const { RecordingsBrowser } = await import(moduleUrl);

const DAY = "2026-12-10";
const dayStart = "2026-12-10T00:00:00-06:00";
const segment = (name, start, end, size) => ({
  camera_id: "cam1",
  path: `continuous/cam1/${name}`,
  media_uri: `/media/continuous/cam1/${name}`,
  size,
  start,
  end,
  duration: (new Date(end) - new Date(start)) / 1000,
  in_progress: false,
});

const payload = {
  camera_id: "cam1",
  date: DAY,
  day_start: dayStart,
  day_end: "2026-12-11T00:00:00-06:00",
  segments: [
    segment(
      `${DAY}_10-00-00.mp4`,
      "2026-12-10T10:00:00-06:00",
      "2026-12-10T10:01:00-06:00",
      1536,
    ),
    segment(
      `${DAY}_10-01-00.mp4`,
      "2026-12-10T10:01:00-06:00",
      "2026-12-10T10:02:00-06:00",
      2048,
    ),
    segment(
      `${DAY}_10-03-00.mp4`,
      "2026-12-10T10:03:00-06:00",
      "2026-12-10T10:04:00-06:00",
      1024,
    ),
  ],
  count: 3,
  recording: { supported: true, enabled: true, state: "idle", reason: null },
  coverage: {
    start: dayStart,
    end: "2026-12-11T00:00:00-06:00",
    intervals: [],
    gaps: [],
    in_progress: false,
  },
  export: { max_range_seconds: 21600, max_bytes: 4294967296 },
};

const calls = [];
const fetchImpl = async (url) => {
  calls.push(url);
  if (String(url).includes("/api/recordings/exports")) {
    return {
      ok: true,
      status: 202,
      json: async () => ({
        export_id: "0".repeat(32),
        state: "running",
        status_url: `/api/recordings/exports/${"0".repeat(32)}`,
        download_url: null,
        media_uri: null,
      }),
    };
  }
  return { ok: true, status: 200, json: async () => payload };
};

const container = documentShim.createElement("div");
const selected = [];
const coverage = [];
const browser = new RecordingsBrowser({
  container,
  fetchImpl,
  onSelectSegment: (item) => selected.push(item),
  onCoverageChange: (value) => coverage.push(value),
});

browser.setCameras([{ id: "cam1", name: "Cam 1" }]);
browser.day = DAY;
await browser.reload();

const segments = container.querySelectorAll(".recording-segment");
const gaps = container.querySelectorAll(".recording-gap");
if (segments.length !== 3) throw new Error(`expected 3 segments, got ${segments.length}`);
if (gaps.length !== 1) throw new Error(`expected 1 gap, got ${gaps.length}`);

segments[2].click();
if (selected.length !== 1 || !selected[0].path.includes("10-03-00")) {
  throw new Error("segment click did not call onSelectSegment");
}

browser.applyExportStatus({ state: "running" });
const runningText = container.querySelector(".recordings-export-status").textContent;
if (!runningText.includes("Preparing export")) {
  throw new Error(`unexpected running status: ${runningText}`);
}

browser.applyExportStatus({
  state: "ready",
  download_url: "/api/recordings/exports/abc/download",
  filename: "cam1_export.mp4",
  media_uri: "/media/exports/abc.mp4",
});
const download = container.querySelector(".recordings-export-download");
if (!download || !String(download.href).includes("/api/recordings/exports/abc/download")) {
  throw new Error("ready export did not render a download link");
}

browser.applyExportStatus({ state: "expired" });
const expiredText = container.querySelector(".recordings-export-status").textContent;
if (!expiredText.includes("expired")) {
  throw new Error(`unexpected expired status: ${expiredText}`);
}

if (!coverage.some((value) => value && value.segments && value.segments.length === 3)) {
  throw new Error("onCoverageChange never received the segment payload");
}

console.log("PASS: recordings browser rendered 3 segments, 1 gap, and export states");
