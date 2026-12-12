// DOM harness for the per-camera diagnostics panel (#288).
// Invoked as:
//   node tests/js/camera_diagnostics_dom_check.mjs <absolute-path-to-static/js>

import { pathToFileURL } from "node:url";

import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node camera_diagnostics_dom_check.mjs <js-dir>");
  process.exit(2);
}

const { body, documentShim } = createDom();
globalThis.document = documentShim;
globalThis.window = globalThis.window || { addEventListener() {} };

const {
  DIAGNOSTIC_STATES,
  buildDiagnosticsViewModel,
  redactDiagnosticText,
  renderCameraDiagnostics,
  runDiagnosticAction,
} = await import(
  pathToFileURL(`${jsDir}/components/camera-diagnostics.js`).href
).catch((err) => {
  console.error("failed to import camera-diagnostics.js:", err);
  process.exit(1);
});

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

const STAMP = "2026-12-12T18:00:00+00:00";

function healthyDiag(overrides = {}) {
  return {
    camera: { id: "cam1", name: "Front", provider: null, enabled: true },
    generated_at: STAMP,
    summary: { state: "ok", label: "Ok", detail: null },
    recorder: {
      available: true,
      state: "recording",
      running: true,
      healthy: true,
      supported: true,
      unsupported_reason: null,
      enabled: true,
      last_error: null,
      failure_reason: null,
      last_segment: "12-00-00.mp4",
      last_segment_at: STAMP,
      last_segment_age_seconds: 60,
      segments_written: 4,
      bytes_written: 1024,
      restart_count: 0,
      backoff_seconds: 1,
    },
    buffer: {
      available: true,
      frames: 12,
      seconds: 45,
      bytes: 2048,
      max_seconds: 45,
      max_bytes: 1048576,
      capacity_used_percent: 0.2,
      pressure: false,
      latest_age_seconds: 1.2,
      dropped_age: 0,
      dropped_pressure: 0,
    },
    sampling: {
      available: true,
      status: "ok",
      detail: "sampling healthy",
      errors: 0,
      consecutive_failures: 0,
      interval_seconds: 6,
      last_error: null,
      last_error_at: null,
      last_successful_sample_at: STAMP,
      recovered_at: null,
    },
    detection: {
      available: true,
      enabled: true,
      mode: "local",
      running: true,
      candidates: 4,
      deduped: 1,
      dropped_busy: 0,
      ai_runs: 2,
      ai_classified: 2,
      recorded: 1,
      threshold: 0.015,
      min_frames: 1,
      cooldown_seconds: 30,
      last_motion_at: STAMP,
      last_ai_at: null,
      last_recorded_at: null,
    },
    rtsp: {
      available: true,
      requested_rtsp_port: 8554,
      rtsp_port: 8554,
      rtsp_port_source: "configured",
      rtsp_bound: true,
      rtsp_port_conflict: false,
      last_bind_error: null,
      rtsp_url: "rtsp://127.0.0.1:8554",
    },
    stream: {
      available: true,
      status: "ok",
      classification: "unknown",
      error: null,
      consecutive_failures: 0,
      retry_after_seconds: 0,
      backoff_active: false,
      source_scheme: "rtsp",
    },
    audio: {
      available: true,
      enabled: true,
      record_audio: true,
      reason: null,
      model_path: "models/yamnet.onnx",
      class_map_path: "models/yamnet_class_map.csv",
    },
    events: {
      available: true,
      last_event_at: STAMP,
      last_event_age_seconds: 120,
      silent: false,
      silence_age_seconds: 120,
      threshold_seconds: 14400,
    },
    notifications: {
      available: true,
      configured: true,
      ok: true,
      reasons: [],
      targets: [
        {
          name: "phone",
          target_type: "ntfy",
          enabled: true,
          destination: "https://ntfy.sh/<redacted>",
          last_success_at: null,
          last_failure_at: null,
          last_error: null,
        },
      ],
    },
    logs: { url: "/api/cameras/cam1/diagnostics/logs", since: null },
    ...overrides,
  };
}

function newContainer() {
  const container = new El("div");
  body.appendChild(container);
  return container;
}

function cardFor(container) {
  return container.querySelector('[data-diagnostics-camera="cam1"]');
}

function fieldValue(card, key) {
  const field = card.querySelector(`[data-diagnostics-field="${key}"]`);
  assert(field, `missing field ${key}`);
  const value = field.querySelector("[data-diagnostics-value]");
  return value ? value.textContent : "";
}

function fieldRaw(card, key) {
  const field = card.querySelector(`[data-diagnostics-field="${key}"]`);
  const value = field.querySelector("[data-diagnostics-value]");
  return value ? value.dataset.diagnosticsRaw : undefined;
}

function badgeFor(card) {
  return card.querySelector("[data-diagnostics-state]");
}

// ---- healthy: ok ----------------------------------------------------------
const healthyContainer = newContainer();
renderCameraDiagnostics(healthyContainer, healthyDiag());
const healthyCard = cardFor(healthyContainer);
assert(healthyCard, "healthy card must render");
assert(badgeFor(healthyCard).textContent === "ok", "healthy badge must read ok");
assert(fieldValue(healthyCard, "recorder") === "recording · running", fieldValue(healthyCard, "recorder"));
assert(fieldValue(healthyCard, "last-segment").startsWith("12-00-00.mp4"), "segment must render");
assert(fieldValue(healthyCard, "buffer") === "12 frames · 45s", fieldValue(healthyCard, "buffer"));
assert(fieldValue(healthyCard, "buffer-frame-age") === "1.2s ago", "frame age must render");
assert(fieldValue(healthyCard, "sampling") === "ok", "healthy sampling must read ok");
assert(fieldValue(healthyCard, "rtsp") === "8554 · bound", fieldValue(healthyCard, "rtsp"));
assert(fieldValue(healthyCard, "detection").includes("4 candidates"), "candidates must render");
assert(fieldValue(healthyCard, "audio") === "available", fieldValue(healthyCard, "audio"));
assert(fieldValue(healthyCard, "event-age").includes("2m ago"), "event age must render");
assert(fieldRaw(healthyCard, "buffer") === "12", "raw buffer value must be numeric");

// ---- failing: error class/time and recovery timestamp ---------------------
const failingContainer = newContainer();
renderCameraDiagnostics(
  failingContainer,
  healthyDiag({
    summary: { state: "failing", label: "Failing", detail: "3 consecutive capture error(s)" },
    sampling: {
      ...healthyDiag().sampling,
      status: "failing",
      errors: 3,
      consecutive_failures: 3,
      last_error: "MediaCaptureError",
      last_error_at: STAMP,
      last_successful_sample_at: null,
      recovered_at: null,
    },
  }),
);
const failingCard = cardFor(failingContainer);
assert(badgeFor(failingCard).textContent === "failing", "failing badge must read failing");
assert(fieldValue(failingCard, "sampling") === "failing", "sampling must read failing");
assert(
  failingCard
    .querySelector('[data-diagnostics-field="sampling"]')
    .classList.contains("is-error"),
  "failing sampling field must carry is-error",
);
assert(fieldValue(failingCard, "sampling-error") === "MediaCaptureError", "error class");
assert(fieldValue(failingCard, "sampling-error-at") === STAMP, "error timestamp");
assert(fieldValue(failingCard, "sampling-recovery") === "not recovered", "no recovery yet");

// ---- recovered: recovery timestamp is visible ----------------------------
const recoveredContainer = newContainer();
renderCameraDiagnostics(
  recoveredContainer,
  healthyDiag({
    sampling: {
      ...healthyDiag().sampling,
      status: "ok",
      last_error: "MediaCaptureError",
      last_error_at: STAMP,
      recovered_at: STAMP,
    },
  }),
);
const recoveredCard = cardFor(recoveredContainer);
assert(badgeFor(recoveredCard).textContent === "ok", "recovered camera must read ok");
assert(fieldValue(recoveredCard, "sampling-recovery") === STAMP, "recovery timestamp");

// ---- unsupported ----------------------------------------------------------
const unsupportedContainer = newContainer();
renderCameraDiagnostics(
  unsupportedContainer,
  healthyDiag({
    summary: { state: "unsupported", label: "Unsupported", detail: null },
    recorder: {
      ...healthyDiag().recorder,
      supported: false,
      state: "unsupported",
      running: false,
      healthy: false,
      unsupported_reason: "provider_unsupported",
    },
  }),
);
assert(
  badgeFor(cardFor(unsupportedContainer)).textContent === "unsupported",
  "unsupported badge",
);
assert(
  fieldValue(cardFor(unsupportedContainer), "recorder") === "unsupported",
  "unsupported recorder value",
);

// ---- audio unavailable keeps the healthy recorder summary ok -------------
const audioContainer = newContainer();
renderCameraDiagnostics(
  audioContainer,
  healthyDiag({
    summary: { state: "ok", label: "Ok", detail: null },
    audio: {
      available: false,
      enabled: true,
      record_audio: true,
      reason: "model_format_unsupported",
      model_path: "models/yamnet.tflite",
      class_map_path: "models/yamnet_class_map.csv",
    },
  }),
);
const audioCard = cardFor(audioContainer);
assert(badgeFor(audioCard).textContent === "ok", "audio gap must not fail the camera");
assert(
  fieldValue(audioCard, "audio") === "unavailable · model_format_unsupported",
  fieldValue(audioCard, "audio"),
);

// ---- missing sampling never renders ok -----------------------------------
const missingContainer = newContainer();
renderCameraDiagnostics(
  missingContainer,
  healthyDiag({
    summary: { state: "unknown", label: "Unknown", detail: null },
    sampling: {
      available: false,
      status: null,
      detail: null,
      errors: null,
      consecutive_failures: null,
      interval_seconds: null,
      last_error: null,
      last_error_at: null,
      last_successful_sample_at: null,
      recovered_at: null,
    },
  }),
);
const missingCard = cardFor(missingContainer);
assert(fieldValue(missingCard, "sampling") === "not reported", "missing sampling is not reported");
assert(fieldValue(missingCard, "sampling") !== "ok", "missing sampling must never read ok");
assert(
  missingCard
    .querySelector('[data-diagnostics-field="sampling"]')
    .dataset.diagnosticsAvailable === "false",
  "missing sampling must be unavailable",
);

// ---- redaction -----------------------------------------------------------
const SECRET = "rtsp://user:pass@10.0.0.5/live?token=SECRET";
const redactedContainer = newContainer();
renderCameraDiagnostics(
  redactedContainer,
  healthyDiag({
    summary: { state: "failing", label: "Failing", detail: `capture failed ${SECRET}` },
    sampling: {
      ...healthyDiag().sampling,
      status: "failing",
      last_error: "MediaCaptureError",
      last_error_at: STAMP,
    },
  }),
);
const rendered = redactedContainer.textContent;
for (const secret of ["SECRET", "pass@", "10.0.0.5"]) {
  assert(!rendered.includes(secret), `${secret} must be redacted`);
}
assert(redactDiagnosticText("Bearer SECRET") === "Bearer [redacted]", "bearer scrub");
assert(
  redactDiagnosticText(SECRET).includes("[redacted-url]"),
  "full URL must be replaced",
);

// ---- runDiagnosticAction: real results, exact requests -------------------
const calls = [];
async function fetchImpl(url, options = {}) {
  calls.push({ url, method: options.method || "GET" });
  if (url.endsWith("/snapshot")) {
    return { ok: true, status: 200, blob: async () => ({ size: 1234 }) };
  }
  if (url.endsWith("/live/diagnostics")) {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        stream_health: { status: "ok" },
        codecs: ["H264"],
        h264: true,
      }),
    };
  }
  if (url === "/api/settings/audio") {
    return {
      ok: true,
      status: 200,
      json: async () => ({ status: { available: false, reason: "model_format_unsupported" } }),
    };
  }
  if (url.includes("/notification-targets/")) {
    return { ok: true, status: 200, json: async () => ({ sent: true, status_code: 200 }) };
  }
  if (url.endsWith("/diagnostics/logs")) {
    return {
      ok: true,
      status: 200,
      json: async () => ({ entries: [{ message: "cam1 ok" }] }),
    };
  }
  throw new Error(`unexpected url ${url}`);
}

const snapshot = await runDiagnosticAction("snapshot", {
  cameraId: "cam1",
  fetchImpl,
});
const stream = await runDiagnosticAction("stream", { cameraId: "cam1", fetchImpl });
const audio = await runDiagnosticAction("audio", { cameraId: "cam1", fetchImpl });
const notification = await runDiagnosticAction("notification", {
  cameraId: "cam1",
  targetName: "phone",
  fetchImpl,
});
const logs = await runDiagnosticAction("logs", {
  cameraId: "cam1",
  logsUrl: "/api/cameras/cam1/diagnostics/logs",
  fetchImpl,
});

assert(calls.length === 5, `expected 5 requests, got ${calls.length}`);
assert(calls[0].url === "/api/cameras/cam1/snapshot", calls[0].url);
assert(calls[1].url === "/api/cameras/cam1/live/diagnostics", calls[1].url);
assert(calls[2].url === "/api/settings/audio", calls[2].url);
assert(
  calls[3].url === "/api/settings/notification-targets/phone/test" &&
    calls[3].method === "POST",
  JSON.stringify(calls[3]),
);
assert(calls[4].url === "/api/cameras/cam1/diagnostics/logs", calls[4].url);
assert(snapshot.ok && snapshot.detail.includes("1234 bytes"), snapshot.detail);
assert(stream.ok && stream.detail.includes("ok"), stream.detail);
assert(audio.ok && audio.detail.includes("model_format_unsupported"), audio.detail);
assert(notification.ok && notification.detail.includes("sent=true"), notification.detail);
assert(logs.ok && Array.isArray(logs.entries) && logs.entries.length === 1, "logs entries");

const beforeNoTarget = calls.length;
const noTarget = await runDiagnosticAction("notification", {
  cameraId: "cam1",
  targetName: "",
  fetchImpl,
});
assert(noTarget.ok === false && noTarget.detail === "No target configured", noTarget.detail);
assert(calls.length === beforeNoTarget, "no target must not issue a request");

assert(DIAGNOSTIC_STATES.includes("unknown"), "state contract");
assert(buildDiagnosticsViewModel(healthyDiag()).state === "ok", "view model state");

console.log("PASS: healthy/failing/recovered/unsupported/audio/missing/redaction/actions");
