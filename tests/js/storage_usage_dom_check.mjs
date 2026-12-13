// Headless DOM harness for the Storage per-camera usage/override surface (#291).
// Invoked as: node storage_usage_dom_check.mjs <path-to-static/js>

import path from "node:path";
import { pathToFileURL } from "node:url";
import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node storage_usage_dom_check.mjs <js-dir>");
  process.exit(2);
}

const { body, documentShim } = createDom();
globalThis.document = documentShim;
globalThis.window = {
  location: { pathname: "/", search: "", href: "http://localhost/", protocol: "http:", host: "localhost" },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  addEventListener() {},
  document: documentShim,
};
globalThis.localStorage = globalThis.window.localStorage;

function buildModal() {
  const modal = new El("div");
  modal.id = "settings-modal";
  body.appendChild(modal);

  const forecast = new El("p");
  forecast.id = "storage-forecast";
  forecast.className = "storage-forecast";
  modal.appendChild(forecast);

  const table = new El("table");
  table.id = "storage-camera-usage";
  table.className = "storage-camera-table";
  const tbody = new El("tbody");
  table.appendChild(tbody);
  modal.appendChild(table);

  const select = new El("select");
  select.id = "storage-override-camera";
  modal.appendChild(select);

  for (const id of [
    "storage-override-continuous-days",
    "storage-override-export-hours",
    "storage-override-max-gb",
    "storage-override-max-segments",
    "storage-override-max-exports",
    "storage-override-max-event-clips",
  ]) {
    const input = new El("input");
    input.id = id;
    modal.appendChild(input);
  }

  const save = new El("button");
  save.id = "save-camera-retention-btn";
  modal.appendChild(save);

  const feedback = new El("div");
  feedback.id = "camera-retention-feedback";
  modal.appendChild(feedback);
  return modal;
}

const { SettingsModal } = await import(
  pathToFileURL(`${jsDir}/components/settings-modal.js`).href
);

const usage = {
  camera_id: "cam1",
  camera_name: "Cam 1",
  classes: {
    continuous: { count: 5, bytes: 1500, oldest_at: null, newest_at: null },
    exports: { count: 1, bytes: 250, oldest_at: null, newest_at: null },
    event_clips: { count: 1, bytes: 700, oldest_at: null, newest_at: null },
  },
  total_bytes: 2450,
  file_count: 7,
  managed_bytes: 1750,
  oldest_at: null,
  newest_at: null,
  over_quota: true,
  over_quota_classes: ["continuous"],
  limits: {
    continuous_retention_days: 2,
    export_retention_hours: 1,
    max_storage_gb: null,
    max_segments: 2,
    max_exports: null,
    max_event_clips: null,
    overridden: ["continuous_retention_days", "max_segments"],
  },
  forecast: { retention_days: 2, projected_bytes: 1024, state: "ok" },
  generated_at: null,
};

let captured = null;
const fetchImpl = async (url, options = {}) => {
  captured = { url: String(url), options };
  return { ok: true, status: 200, json: async () => ({}) };
};

const modalEl = buildModal();
const settings = new SettingsModal({ modalBackdrop: modalEl, fetchImpl });
settings.renderCameraUsage({ cameras: [usage], unattributed_exports: { count: 0, bytes: 0 } });

const rows = modalEl.querySelectorAll(".storage-camera-row");
if (rows.length !== 1) throw new Error(`expected 1 usage row, got ${rows.length}`);
if (!rows[0].textContent.includes("Cam 1") || !rows[0].textContent.includes("5")) {
  throw new Error(`usage row missing camera/count: ${rows[0].textContent}`);
}
const badges = modalEl.querySelectorAll(".storage-usage-badge");
if (badges.length !== 1 || !badges[0].textContent.includes("Over quota")) {
  throw new Error("over-quota badge missing");
}
const forecast = modalEl.querySelector("#storage-forecast");
if (!forecast.textContent.includes("Retention 2 day(s)")) {
  throw new Error(`forecast copy missing: ${forecast.textContent}`);
}

// Blank override fields must be sent as explicit nulls (clearing inheritance).
settings.modal.querySelector("#storage-override-max-segments").value = "5";
globalThis.fetch = async (url) => ({
  ok: true,
  status: 200,
  json: async () => {
    if (String(url).includes("/api/storage/cameras")) {
      return { cameras: [usage] };
    }
    return {};
  },
});
await settings.saveCameraRetention();

if (!captured || !captured.url.includes("/api/storage/cameras/cam1")) {
  throw new Error("camera retention PATCH was not issued");
}
const sent = JSON.parse(captured.options.body);
if (sent.max_segments !== 5) throw new Error(`max_segments not sent: ${JSON.stringify(sent)}`);
if (sent.export_retention_hours !== null) {
  throw new Error(`blank fields must be explicit null: ${JSON.stringify(sent)}`);
}
if (sent.max_storage_gb !== null || sent.max_exports !== null || sent.max_event_clips !== null) {
  throw new Error(`blank fields must be explicit null: ${JSON.stringify(sent)}`);
}

console.log("PASS: storage usage rows, forecast, over-quota badge, and explicit null overrides");
