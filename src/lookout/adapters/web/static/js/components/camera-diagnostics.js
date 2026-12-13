/**
 * Per-camera diagnostics card: aggregation view model plus read-only checks.
 *
 * The renderer builds DOM with createElement/textContent only, so server values
 * (and any free text) cannot become markup. Every URL it calls is read-only
 * except the existing notification-target test POST, which never touches
 * camera configuration.
 */

export const DIAGNOSTIC_STATES = [
  "ok",
  "failing",
  "unhealthy",
  "degraded",
  "unsupported",
  "unknown",
];

const NOT_REPORTED = "not reported";

const STATE_LABELS = {
  ok: "Ok",
  failing: "Failing",
  unhealthy: "Unhealthy",
  degraded: "Degraded",
  unsupported: "Unsupported",
  unknown: "Unknown",
};

const ACTION_LABELS = {
  snapshot: "Snapshot",
  stream: "Live stream",
  audio: "Audio capability",
  notification: "Notification test",
  logs: "Logs",
};

const REDACTED_URL = "[redacted-url]";
const URL_PATTERN = /[A-Za-z][A-Za-z0-9+.-]*:\/\/[^\s"'<>]+/g;
const USERINFO_PATTERN = /(?<![\w/])([^\s/@:]+):([^\s/@]+)@/g;
const SENSITIVE_KV_PATTERN =
  /\b(token|access_token|refresh_token|api_key|password|passwd|secret|sig|uid|enr)\s*[=:]\s*([^\s,&"']+)/gi;
const IPV4_PATTERN = /\b(?:\d{1,3}\.){3}\d{1,3}\b/g;

/** Mirror the server scrub so the client never renders a raw secret either. */
export function redactDiagnosticText(value) {
  if (value === null || value === undefined) return "";
  let text = String(value);
  text = text.replace(/Bearer\s+\S+/gi, "Bearer [redacted]");
  text = text.replace(URL_PATTERN, REDACTED_URL);
  text = text.replace(USERINFO_PATTERN, "[redacted]@");
  text = text.replace(SENSITIVE_KV_PATTERN, (_match, name) => `${name}=[redacted]`);
  text = text.replace(IPV4_PATTERN, "[redacted]");
  return text.slice(0, 500);
}

function section(diag, key) {
  const value = diag ? diag[key] : null;
  return value && typeof value === "object" ? value : null;
}

function available(value) {
  return Boolean(value && value.available === true);
}

function display(value, fallback = NOT_REPORTED) {
  if (value === null || value === undefined || value === "") return fallback;
  return String(value);
}

function formatAge(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value < 0) return NOT_REPORTED;
  if (value < 60) return `${Math.round(value)}s ago`;
  if (value < 3600) return `${Math.floor(value / 60)}m ago`;
  if (value < 86400) return `${Math.floor(value / 3600)}h ago`;
  return `${Math.floor(value / 86400)}d ago`;
}

function row(key, label, value, isAvailable, raw, extra = {}) {
  return {
    key,
    label,
    value,
    available: Boolean(isAvailable),
    raw: raw === undefined || raw === null ? null : raw,
    detail: extra.detail || null,
    error: Boolean(extra.error),
  };
}

/** The same precedence as the server, used only when the summary is absent. */
export function diagnosticsState(diag) {
  const camera = (diag && diag.camera) || {};
  const recorder = section(diag, "recorder");
  const buffer = section(diag, "buffer");
  const sampling = section(diag, "sampling");
  const detection = section(diag, "detection");
  const rtsp = section(diag, "rtsp");
  const stream = section(diag, "stream");
  const audio = section(diag, "audio");
  const events = section(diag, "events");

  if (
    recorder &&
    (recorder.supported === false || recorder.state === "unsupported")
  ) {
    return "unsupported";
  }
  if (sampling && sampling.available && sampling.status === "failing") {
    return "failing";
  }
  if (recorder && (recorder.state === "unhealthy" || recorder.state === "failed")) {
    return "unhealthy";
  }
  if (
    (stream && stream.available && stream.status !== null && stream.status !== "ok") ||
    (rtsp && rtsp.available && rtsp.rtsp_bound === false) ||
    (buffer && buffer.available && buffer.pressure === true) ||
    (events && events.available && (events.silent === true || (stream && stream.backoff_active === true))) ||
    (recorder &&
      recorder.available &&
      recorder.supported !== false &&
      recorder.enabled !== false &&
      (recorder.state === "stopped" || recorder.state === "starting"))
  ) {
    return "degraded";
  }
  const disabled = camera.enabled === false || (recorder && recorder.state === "disabled");
  const everyUnavailable = ![
    recorder,
    buffer,
    sampling,
    detection,
    rtsp,
    stream,
    audio,
    events,
  ].some(available);
  if (disabled || everyUnavailable) return "unknown";
  return "ok";
}

function resolvedState(diag) {
  const summary = diag && diag.summary;
  if (summary && DIAGNOSTIC_STATES.includes(summary.state)) return summary.state;
  return diagnosticsState(diag);
}

/** Build the presentation model the renderer consumes (and tests inspect). */
export function buildDiagnosticsViewModel(diag) {
  const camera = (diag && diag.camera) || {};
  const recorder = section(diag, "recorder");
  const buffer = section(diag, "buffer");
  const sampling = section(diag, "sampling");
  const detection = section(diag, "detection");
  const rtsp = section(diag, "rtsp");
  const stream = section(diag, "stream");
  const audio = section(diag, "audio");
  const events = section(diag, "events");
  const notifications = section(diag, "notifications");
  const state = resolvedState(diag);

  const recorderAvailable = available(recorder);
  const bufferAvailable = available(buffer);
  const samplingAvailable = available(sampling);
  const detectionAvailable = available(detection);
  const rtspAvailable = available(rtsp);
  const streamAvailable = available(stream);
  const eventsAvailable = available(events);
  const audioPresent = Boolean(audio);

  const rows = [];
  rows.push(
    row(
      "recorder",
      "Recorder",
      recorderAvailable
        ? `${display(recorder.state)}${recorder.running === true ? " · running" : ""}`
        : NOT_REPORTED,
      recorderAvailable,
      recorder ? recorder.state : null,
    ),
  );

  let segmentValue = NOT_REPORTED;
  if (recorderAvailable) {
    if (recorder.last_segment) {
      segmentValue = String(recorder.last_segment);
      if (
        recorder.last_segment_age_seconds !== null &&
        recorder.last_segment_age_seconds !== undefined
      ) {
        segmentValue += ` · ${formatAge(recorder.last_segment_age_seconds)}`;
      }
    } else {
      segmentValue = "no segments yet";
    }
  }
  rows.push(
    row(
      "last-segment",
      "Last segment",
      segmentValue,
      recorderAvailable,
      recorder ? recorder.last_segment : null,
    ),
  );

  rows.push(
    row(
      "buffer",
      "Buffer",
      bufferAvailable
        ? `${display(buffer.frames)} frames · ${display(buffer.seconds)}s${
            buffer.pressure === true ? " · pressure" : ""
          }`
        : NOT_REPORTED,
      bufferAvailable,
      buffer ? buffer.frames : null,
    ),
  );

  let frameAge = NOT_REPORTED;
  if (bufferAvailable) {
    frameAge =
      buffer.latest_age_seconds === null || buffer.latest_age_seconds === undefined
        ? "no frames yet"
        : `${buffer.latest_age_seconds}s ago`;
  }
  rows.push(
    row(
      "buffer-frame-age",
      "Latest frame",
      frameAge,
      bufferAvailable,
      buffer ? buffer.latest_age_seconds : null,
    ),
  );

  rows.push(
    row(
      "sampling",
      "Sampling",
      samplingAvailable ? display(sampling.status) : NOT_REPORTED,
      samplingAvailable,
      sampling ? sampling.status : null,
      { error: samplingAvailable && sampling.status === "failing" },
    ),
  );
  rows.push(
    row(
      "sampling-error",
      "Last sampling error",
      samplingAvailable ? display(sampling.last_error, "no errors") : NOT_REPORTED,
      samplingAvailable,
      sampling ? sampling.last_error : null,
    ),
  );
  rows.push(
    row(
      "sampling-error-at",
      "Sampling error at",
      samplingAvailable ? display(sampling.last_error_at, "no errors") : NOT_REPORTED,
      samplingAvailable,
      sampling ? sampling.last_error_at : null,
    ),
  );
  rows.push(
    row(
      "sampling-recovery",
      "Sampling recovered at",
      samplingAvailable ? display(sampling.recovered_at, "not recovered") : NOT_REPORTED,
      samplingAvailable,
      sampling ? sampling.recovered_at : null,
    ),
  );

  rows.push(
    row(
      "stream",
      "Stream",
      streamAvailable ? display(stream.status) : NOT_REPORTED,
      streamAvailable,
      stream ? stream.status : null,
      { detail: stream && stream.error ? redactDiagnosticText(stream.error) : null },
    ),
  );

  let rtspValue = NOT_REPORTED;
  if (rtspAvailable) {
    const port = display(rtsp.rtsp_port);
    const bound =
      rtsp.rtsp_bound === true ? "bound" : rtsp.rtsp_bound === false ? "not bound" : "bind unknown";
    rtspValue = `${port} · ${bound}`;
  }
  rows.push(
    row("rtsp", "RTSP", rtspValue, rtspAvailable, rtsp ? rtsp.rtsp_port : null),
  );

  rows.push(
    row(
      "detection",
      "Detection",
      detectionAvailable
        ? `${display(detection.mode)} · ${display(detection.candidates)} candidates · ${display(
            detection.deduped,
          )} deduped`
        : NOT_REPORTED,
      detectionAvailable,
      detection ? detection.candidates : null,
    ),
  );

  let audioValue = NOT_REPORTED;
  if (audioPresent) {
    audioValue =
      audio.available === true
        ? "available"
        : `unavailable · ${display(audio.reason, "unknown")}`;
  }
  rows.push(
    row("audio", "Audio", audioValue, audioPresent, audio ? audio.available : null),
  );

  let eventValue = NOT_REPORTED;
  if (eventsAvailable) {
    eventValue = events.last_event_at
      ? `${formatAge(events.last_event_age_seconds)} · health snapshot`
      : "no events yet";
  }
  rows.push(
    row(
      "event-age",
      "Last event",
      eventValue,
      eventsAvailable,
      events ? events.last_event_age_seconds : null,
      { detail: "health snapshot" },
    ),
  );

  let notificationValue = NOT_REPORTED;
  if (notifications) {
    notificationValue = notifications.configured
      ? notifications.ok === false
        ? "degraded"
        : "ok"
      : "not configured";
  }
  rows.push(
    row(
      "notifications",
      "Notifications",
      notificationValue,
      Boolean(notifications) && notifications.available !== false,
      notifications ? notifications.configured : null,
    ),
  );

  return {
    camera: {
      id: display(camera.id, ""),
      name: display(camera.name, display(camera.id, "")),
      provider: camera.provider || null,
      enabled: camera.enabled !== false,
    },
    state,
    statusLabel: STATE_LABELS[state] || "Unknown",
    rows,
    targets: Array.isArray(notifications && notifications.targets)
      ? notifications.targets
      : [],
    logs: diag && diag.logs && typeof diag.logs === "object" ? diag.logs : { url: null },
  };
}

function applyStateTone(badge, state) {
  if (state === "ok") badge.classList.add("is-ok");
  else if (state === "failing") badge.classList.add("is-failing");
  else if (state === "unhealthy") badge.classList.add("is-unhealthy");
  else if (state === "degraded") badge.classList.add("is-degraded");
  else if (state === "unsupported") badge.classList.add("is-unsupported");
  else badge.classList.add("is-unknown");
}

function renderEmpty(container) {
  const empty = document.createElement("div");
  empty.className = "camera-diagnostics-empty";
  empty.textContent = "No cameras configured.";
  container.appendChild(empty);
}

function renderCard(container, diag, onTest) {
  const view = buildDiagnosticsViewModel(diag);
  const card = document.createElement("div");
  card.className = "camera-diagnostics-card";
  card.dataset.diagnosticsCamera = view.camera.id;

  const header = document.createElement("div");
  header.className = "camera-diagnostics-header";
  const title = document.createElement("div");
  title.className = "camera-diagnostics-title";
  title.textContent = redactDiagnosticText(view.camera.name);
  const badge = document.createElement("span");
  badge.className = "camera-diagnostics-badge";
  applyStateTone(badge, view.state);
  badge.dataset.diagnosticsState = view.state;
  badge.textContent = view.state;
  badge.setAttribute("title", view.statusLabel);
  badge.setAttribute("aria-label", view.statusLabel);
  header.appendChild(title);
  header.appendChild(badge);
  card.appendChild(header);

  const summaryDetail = diag && diag.summary ? diag.summary.detail : null;
  const detail = document.createElement("div");
  detail.className = "camera-diagnostics-detail";
  detail.textContent = summaryDetail ? redactDiagnosticText(summaryDetail) : view.statusLabel;
  card.appendChild(detail);

  const grid = document.createElement("div");
  grid.className = "camera-diagnostics-grid";
  for (const item of view.rows) {
    const field = document.createElement("div");
    field.className = "camera-diagnostics-field";
    field.dataset.diagnosticsField = item.key;
    field.dataset.diagnosticsAvailable = String(item.available);
    if (item.error) field.classList.add("is-error");
    const label = document.createElement("span");
    label.className = "camera-diagnostics-label";
    label.textContent = item.label;
    const value = document.createElement("span");
    value.className = "camera-diagnostics-value";
    value.textContent = redactDiagnosticText(item.value);
    value.dataset.diagnosticsValue = String(item.value);
    value.dataset.diagnosticsRaw =
      item.raw === null || item.raw === undefined ? "" : String(item.raw);
    field.appendChild(label);
    field.appendChild(value);
    grid.appendChild(field);
  }
  card.appendChild(grid);

  const actions = document.createElement("div");
  actions.className = "camera-diagnostics-actions";
  const targetsWrap = document.createElement("span");
  targetsWrap.className = "camera-diagnostics-targets";
  const select = document.createElement("select");
  select.dataset.diagnosticsTarget = "true";
  for (const target of view.targets) {
    const option = document.createElement("option");
    option.value = target.name || "";
    option.textContent = target.name || "unnamed";
    select.appendChild(option);
  }
  select.value = view.targets.length ? view.targets[0].name || "" : "";
  targetsWrap.appendChild(select);
  actions.appendChild(targetsWrap);

  const result = document.createElement("div");
  result.className = "camera-diagnostics-result";
  result.dataset.diagnosticsResult = "true";
  result.setAttribute("role", "status");
  result.setAttribute("aria-live", "polite");

  const logs = document.createElement("pre");
  logs.className = "camera-diagnostics-logs";
  logs.dataset.diagnosticsLogs = "true";

  const specs = [
    ["snapshot", "Fetch snapshot"],
    ["stream", "Probe live stream"],
    ["audio", "Re-check audio"],
    ["notification", "Test notification"],
    ["logs", "View logs"],
  ];
  for (const [kind, text] of specs) {
    const button = document.createElement("button");
    button.className = "btn btn-sm";
    button.type = "button";
    button.dataset.diagnosticTest = kind;
    button.textContent = text;
    button.addEventListener("click", async () => {
      if (typeof onTest !== "function") return;
      try {
        await onTest(kind, {
          cameraId: view.camera.id,
          targetName: select.value || "",
          logsUrl: view.logs ? view.logs.url : null,
          card,
          resultEl: result,
          logsEl: logs,
        });
      } catch (err) {
        result.textContent = redactDiagnosticText(err && err.message ? err.message : err);
        result.dataset.diagnosticsResultState = "error";
      }
    });
    actions.appendChild(button);
  }
  card.appendChild(actions);
  card.appendChild(result);
  card.appendChild(logs);
  container.appendChild(card);
}

/**
 * Append one card per camera (or a single empty card). The container itself is
 * never cleared here; callers own the list lifecycle.
 */
export function renderCameraDiagnostics(container, diag, { onTest } = {}) {
  if (!container) return;
  if (Array.isArray(diag)) {
    if (diag.length === 0) {
      renderEmpty(container);
      return;
    }
    for (const item of diag) renderCard(container, item, onTest);
    return;
  }
  if (!diag) {
    renderEmpty(container);
    return;
  }
  if (Array.isArray(diag.cameras)) {
    if (diag.cameras.length === 0) {
      renderEmpty(container);
      return;
    }
    for (const item of diag.cameras) renderCard(container, item, onTest);
    return;
  }
  renderCard(container, diag, onTest);
}

/** Run exactly one read-only diagnostic request and report the real result. */
export async function runDiagnosticAction(
  kind,
  { cameraId, targetName, logsUrl, fetchImpl } = {},
) {
  const doFetch = fetchImpl || (typeof fetch === "function" ? fetch : null);
  const label = ACTION_LABELS[kind] || "Diagnostic";
  if (!doFetch) return { ok: false, label, detail: "fetch unavailable" };
  const base = `/api/cameras/${encodeURIComponent(String(cameraId || ""))}`;
  try {
    if (kind === "snapshot") {
      const res = await doFetch(`${base}/snapshot`);
      let bytes = 0;
      if (res && typeof res.blob === "function") {
        const blob = await res.blob();
        bytes = blob && blob.size ? Number(blob.size) : 0;
      } else if (res && res.headers && typeof res.headers.get === "function") {
        bytes = Number(res.headers.get("content-length") || 0);
      }
      return {
        ok: Boolean(res && res.ok),
        label,
        detail: `HTTP ${res ? res.status : 0} · ${bytes} bytes`,
      };
    }
    if (kind === "stream") {
      const res = await doFetch(`${base}/live/diagnostics`);
      const data = await res.json();
      const health = (data && data.stream_health) || {};
      const codecs = Array.isArray(data && data.codecs) ? data.codecs : [];
      return {
        ok: Boolean(res.ok),
        label,
        detail: `${health.status || "unknown"} · codecs ${
          codecs.length ? codecs.join(", ") : "none"
        }${data && data.h264 ? " · h264" : ""}`,
      };
    }
    if (kind === "audio") {
      const res = await doFetch("/api/settings/audio");
      const data = await res.json();
      const status = (data && data.status) || {};
      return {
        ok: Boolean(res.ok),
        label,
        detail: `available=${status.available === true}${
          status.reason ? ` · ${status.reason}` : ""
        }`,
      };
    }
    if (kind === "notification") {
      if (!targetName) {
        return { ok: false, label, detail: "No target configured" };
      }
      const res = await doFetch(
        `/api/settings/notification-targets/${encodeURIComponent(targetName)}/test`,
        { method: "POST" },
      );
      const data = await res.json();
      return {
        ok: Boolean(res.ok) && data.sent === true,
        label,
        detail: `sent=${data.sent === true} · HTTP ${data.status_code ?? res.status}`,
      };
    }
    if (kind === "logs") {
      const url = logsUrl || `${base}/diagnostics/logs`;
      const res = await doFetch(url);
      const data = await res.json();
      const entries = Array.isArray(data && data.entries) ? data.entries : [];
      return {
        ok: Boolean(res.ok),
        label,
        detail: `${entries.length} entr${entries.length === 1 ? "y" : "ies"}`,
        entries,
      };
    }
    return { ok: false, label, detail: `Unknown check: ${kind}` };
  } catch (err) {
    return {
      ok: false,
      label,
      detail: redactDiagnosticText(err && err.message ? err.message : err),
    };
  }
}
