// DOM harness for the AI degradation banner, per-camera switcher health, and
// the truthful local/offline provenance chip.
// Invoked as:
//   node tests/js/ai_health_surface_dom_check.mjs <absolute-path-to-static/js>

import { pathToFileURL } from "node:url";

import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node ai_health_surface_dom_check.mjs <js-dir>");
  process.exit(2);
}

const dynamicImport = (rel) =>
  import(pathToFileURL(`${jsDir}/${rel}`).href).catch((err) => {
    console.error(`failed to import ${rel}:`, err);
    process.exit(1);
  });

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

function makeStorage() {
  const map = new Map();
  return {
    map,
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

async function main() {
  const { documentShim, body } = createDom();
  globalThis.document = documentShim;
  globalThis.window = globalThis.window || { addEventListener() {} };
  if (!globalThis.window.addEventListener) globalThis.window.addEventListener = () => {};

  const { AiHealthBanner } = await dynamicImport("components/ai-health.js");
  const { CameraSwitcher } = await dynamicImport("components/switcher.js");
  const { TelemetryRenderer } = await dynamicImport("components/telemetry.js");

  // ---- Banner: healthy -> degraded -> dismissed -> new signature -> recovery
  const banner = documentShim.createElement("div");
  banner.id = "ai-degraded-banner";
  const text = documentShim.createElement("span");
  const dismiss = documentShim.createElement("button");
  body.appendChild(banner);

  const storage = makeStorage();
  const ui = new AiHealthBanner({
    banner,
    text,
    dismissButton: dismiss,
    storage,
  });

  const healthy = {
    status: "ok",
    checks: {
      ai: {
        degraded: false,
        degraded_tiers: [],
        mode: "auto",
        serving_tier: "ollama",
        message: null,
      },
    },
  };
  const degraded = {
    status: "degraded",
    checks: {
      ai: {
        degraded: true,
        degraded_tiers: ["ollama", "gemini"],
        mode: "auto",
        serving_tier: "offline",
        message: "AI degraded — using offline heuristics",
      },
    },
  };
  const newSignature = {
    status: "degraded",
    checks: {
      ai: {
        degraded: true,
        degraded_tiers: ["ollama"],
        mode: "auto",
        serving_tier: "local_edge",
        message: "AI degraded — using offline heuristics",
      },
    },
  };

  ui.update(healthy);
  assert(banner.hidden === true, "healthy payload must hide the banner");

  ui.update(degraded);
  assert(banner.hidden === false, "degraded payload must show the banner");
  assert(text.textContent.includes("AI degraded"), "banner must surface the payload message");

  ui.dismiss();
  assert(banner.hidden === true, "dismiss must hide the banner");
  assert(storage.map.size === 1, "dismiss must store the degradation signature");

  ui.update(degraded);
  assert(banner.hidden === true, "dismissed signature must stay hidden");

  ui.update(newSignature);
  assert(banner.hidden === false, "a changed failure set must re-show the banner");

  ui.update(healthy);
  assert(banner.hidden === true, "recovery must hide the banner");
  assert(storage.map.size === 0, "recovery must clear the stored dismissal");

  // ---- Switcher: per-camera health dot and last-event age
  const container = documentShim.createElement("nav");
  body.appendChild(container);
  const switcher = new CameraSwitcher({ container });
  switcher.setCameras([
    {
      id: "door",
      name: "Door",
      enabled: true,
      health: {
        last_event_age_seconds: 300,
        consecutive_failures: 2,
        retry_after_seconds: 30,
        backoff_active: true,
        silent: true,
        status: "degraded",
      },
    },
    {
      id: "silent",
      name: "Silent",
      enabled: true,
      health: { last_event_age_seconds: 7200, silent: true, status: "ok" },
    },
    {
      id: "degraded",
      name: "Degraded",
      enabled: true,
      health: { last_event_age_seconds: 259200, status: "degraded" },
    },
    {
      id: "ok",
      name: "Okay",
      enabled: true,
      health: { last_event_age_seconds: 0, status: "ok" },
    },
    { id: "unknown", name: "Unknown", enabled: true },
  ]);

  const dots = container.querySelectorAll(".cam-health");
  assert(dots.length === 4, `expected 4 health dots, got ${dots.length}`);
  assert(dots[0].dataset.health === "backoff", "backoff must win over silence");
  assert(dots[0].title.includes("5m ago"), "age must render in the dot title");
  assert(dots[1].dataset.health === "silent", "silence must win over an ok status");
  assert(dots[1].title.includes("2h ago"), "age must render in the dot title");
  assert(dots[2].dataset.health === "degraded", "non-ok status must render degraded");
  assert(dots[2].title.includes("3d ago"), "age must render in the dot title");
  assert(dots[3].dataset.health === "ok", "healthy camera must render ok");

  // Compact chips carry only the dot; the visible age lives in the menu rows.
  const menuList = documentShim.getElementById("cameras-menu-list");
  const menuHealth = menuList.querySelectorAll(".cam-health");
  assert(menuHealth.length === 4, `expected 4 menu health cells, got ${menuHealth.length}`);
  assert(
    menuHealth[0].textContent.includes("5m ago"),
    "the menu row must render the age as visible text"
  );

  // ---- Truthful provenance chip
  const unavailable = TelemetryRenderer.getProvenanceBadge([
    {
      provider: "local_edge",
      model_name: "yolov8n-onnx",
      abstain_reason: "model_not_found",
    },
  ]);
  assert(
    unavailable.includes("Local (unavailable: model_not_found)"),
    "unavailable local tier must not render as a healthy Local chip",
  );
  assert(!unavailable.includes("provenance-chip ollama"), "unavailable local must not use ollama");

  const noDetections = TelemetryRenderer.getProvenanceBadge([
    { provider: "local_edge", model_name: "yolov8n-onnx", abstain_reason: "no_detections" },
  ]);
  assert(noDetections.includes("Local (no detections)"), "no_detections must render truthfully");

  const offline = TelemetryRenderer.getProvenanceBadge([
    { provider: "offline_fallback", model_name: "media-metadata-fallback" },
  ]);
  assert(offline.includes("Offline heuristics"), "offline fallback must render as heuristics");

  console.log("OK banner recovery hidden; switcher dots ok; truthful chip ok");
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
