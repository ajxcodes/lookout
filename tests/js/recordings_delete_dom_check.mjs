// Headless DOM harness for the recordings delete/archive flow (#291).
// Invoked as: node recordings_delete_dom_check.mjs <path-to-static/js>

import path from "node:path";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node recordings_delete_dom_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();
globalThis.document = documentShim;
globalThis.window = { sessionStorage: null };

// Capture scheduled polls so the harness can drive progress deterministically.
let scheduled = [];
globalThis.setTimeout = (fn) => {
  scheduled.push(fn);
  return 0;
};
globalThis.clearTimeout = () => {};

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
  ],
  count: 1,
  recording: { supported: true, enabled: true, state: "idle", reason: null },
  coverage: { start: dayStart, end: "2026-12-11T00:00:00-06:00", intervals: [], gaps: [], in_progress: false },
  export: { max_range_seconds: 21600, max_bytes: 4294967296 },
};

const preview = {
  camera_id: "cam1",
  start: "2026-12-10T10:00:00-06:00",
  end: "2026-12-10T10:05:00-06:00",
  include_exports: true,
  segments: { count: 1, bytes: 1536, oldest: null, newest: null },
  exports: { count: 1, bytes: 2048, oldest: null, newest: null },
  event_clips: { count: 1, bytes: 512, protected: true },
  protected: { in_progress_segments: 0, unattributed_exports: 0 },
  totals: { files: 2, bytes: 3584 },
  digest: "sha256:" + "a".repeat(64),
  summary: "cam1: delete 1 segment(s)",
};

const calls = [];
let statusCalls = 0;
const fetchImpl = async (url, options = {}) => {
  calls.push({ url: String(url), options });
  if (String(url).includes("/api/recordings/delete/preview")) {
    return { ok: true, status: 200, json: async () => preview };
  }
  if (String(url).endsWith("/api/recordings/delete") && options.method === "POST") {
    return {
      ok: true,
      status: 202,
      json: async () => ({
        delete_id: "b".repeat(32),
        state: "running",
        total: 2,
        status_url: `/api/recordings/delete/${"b".repeat(32)}`,
      }),
    };
  }
  if (String(url).includes("/api/recordings/delete/")) {
    statusCalls += 1;
    if (statusCalls === 1) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          delete_id: "b".repeat(32),
          state: "running",
          processed: 1,
          total: 2,
          result: null,
          error: null,
        }),
      };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({
        delete_id: "b".repeat(32),
        state: "completed",
        processed: 2,
        total: 2,
        result: {
          mode: "delete",
          deleted: { segments: 1, exports: 1, bytes: 3584 },
          archived: { segments: 0, exports: 0, bytes: 0 },
          skipped: [],
          errors: [],
          event_media_untouched: true,
        },
        error: null,
      }),
    };
  }
  return { ok: true, status: 200, json: async () => payload };
};

const container = documentShim.createElement("div");
const browser = new RecordingsBrowser({ container, fetchImpl });
browser.setCameras([{ id: "cam1", name: "Cam 1" }]);
browser.day = DAY;
await browser.reload();

const confirmBefore = container.querySelector("#recordings-delete-confirm-btn");
if (!confirmBefore || confirmBefore.disabled !== true) {
  throw new Error("confirm must be disabled before preview");
}

const flush = async (count = 6) => {
  for (let index = 0; index < count; index += 1) {
    await new Promise((resolve) => setImmediate(resolve));
  }
};

container.querySelector("#recordings-delete-preview-btn").click();
await flush();

const summary = container.querySelector(".recordings-delete-summary");
if (!summary || !summary.textContent.includes("segment(s)")) {
  throw new Error(`preview summary missing: ${summary && summary.textContent}`);
}
const confirm = container.querySelector("#recordings-delete-confirm-btn");
if (!confirm || confirm.disabled) {
  throw new Error("confirm must enable after preview");
}

confirm.click();
await flush();
const runningStatus = container.querySelector("#recordings-delete-status");
if (!runningStatus || !runningStatus.textContent.includes("Deleting 0 of 2")) {
  throw new Error(`running progress missing: ${runningStatus && runningStatus.textContent}`);
}

const runScheduled = async () => {
  const next = scheduled.shift();
  if (!next) throw new Error("no scheduled delete poll");
  next();
  await flush(8);
};

await runScheduled();
const progressed = container.querySelector("#recordings-delete-status");
if (!progressed || !progressed.textContent.includes("Deleting 1 of 2")) {
  throw new Error(`poll progress missing: ${progressed && progressed.textContent}`);
}

await runScheduled();
const completed = container.querySelector("#recordings-delete-status");
if (!completed || !completed.textContent.includes("Event clips")) {
  throw new Error(`completed result missing event-clip copy: ${completed && completed.textContent}`);
}
if (!completed.textContent.includes("Deleted")) {
  throw new Error(`completed result missing deleted copy: ${completed.textContent}`);
}

const post = calls.find((call) => call.options.method === "POST");
if (!post) throw new Error("delete POST was not issued");
const body = JSON.parse(post.options.body);
if (body.expected_digest !== preview.digest || body.confirm !== true) {
  throw new Error("delete POST missing digest/confirmation");
}

console.log("PASS: recordings delete preview, progress, result, and event-clip protection");
