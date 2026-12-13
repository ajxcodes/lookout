/**
 * Pure synchronization model for the multi-camera review.
 *
 * Wall-clock in, per-camera media time out. Nothing here touches the DOM, the
 * network, or a timer, so the headless harness can drive the exact functions
 * the browser runs. Coverage lanes reuse `coverageBuckets` and
 * `uncoveredRanges` instead of re-deriving interval math.
 */
import { coverageBuckets } from "./coverage.js";
import { uncoveredRanges } from "./recordings.js";
import { formatClockTime } from "./timezone.js";

export const MULTI_CAMERA_MIN = 2;
export const MULTI_CAMERA_MAX = 4;
export const SYNC_DRIFT_TOLERANCE_SECONDS = 0.35;
export const SYNC_PAGE_STEP_SECONDS = 60;
export const SYNC_LAYOUT_BREAKPOINT = 960;

const DEFAULT_BUCKETS = 48;

function toMillis(value) {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  const ms = new Date(value).getTime();
  return Number.isFinite(ms) ? ms : NaN;
}

function finiteOr(value, fallback) {
  const number = Number(value);
  return Number.isFinite(number) ? number : fallback;
}

/** Normalise the API's segments/events into ordered pane playback sources. */
export function buildPaneSources({ segments = [], events = [] } = {}) {
  const sources = [];
  (Array.isArray(segments) ? segments : []).forEach((row) => {
    if (!row || typeof row !== "object") return;
    const mediaUri = typeof row.media_uri === "string" ? row.media_uri : "";
    const startMs = toMillis(row.start);
    const endMs = toMillis(row.end);
    if (!mediaUri || !Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs <= startMs) {
      return;
    }
    const declared = Number(row.duration);
    const durationSeconds =
      Number.isFinite(declared) && declared > 0 ? declared : (endMs - startMs) / 1000;
    sources.push({
      key: `segment:${mediaUri}:${startMs}`,
      kind: "segment",
      startMs,
      endMs,
      mediaUri,
      durationSeconds,
    });
  });
  (Array.isArray(events) ? events : []).forEach((clip) => {
    if (!clip || typeof clip !== "object") return;
    const mediaUri = typeof clip.media_uri === "string" ? clip.media_uri : "";
    const startMs = toMillis(clip.timestamp);
    const durationSeconds = Number(clip.duration_seconds);
    if (
      !mediaUri ||
      !Number.isFinite(startMs) ||
      !Number.isFinite(durationSeconds) ||
      durationSeconds <= 0
    ) {
      return;
    }
    sources.push({
      key: `event:${mediaUri}:${startMs}`,
      kind: "event",
      startMs,
      endMs: startMs + durationSeconds * 1000,
      mediaUri,
      durationSeconds,
    });
  });
  sources.sort((a, b) => a.startMs - b.startMs || a.key.localeCompare(b.key));
  return sources;
}

/** The covering source, continuous first so a clip never masks a segment. */
export function sourceAtTime(sources, instantMs) {
  if (!Array.isArray(sources) || !Number.isFinite(instantMs)) return null;
  const covers = (source) =>
    source && source.startMs <= instantMs && instantMs < source.endMs;
  const continuous = sources.find((source) => source && source.kind === "segment" && covers(source));
  if (continuous) return continuous;
  return sources.find((source) => source && source.kind === "event" && covers(source)) || null;
}

/** Shared wall clock -> this camera's clock, including skew and manual offset. */
export function paneCameraTime(instantMs, { skewSeconds = 0, offsetSeconds = 0 } = {}) {
  return Number(instantMs) + (finiteOr(skewSeconds, 0) + finiteOr(offsetSeconds, 0)) * 1000;
}

function mergedSourceIntervals(sources) {
  const sorted = [...sources].sort((a, b) => a.startMs - b.startMs);
  const merged = [];
  sorted.forEach((source) => {
    const last = merged[merged.length - 1];
    if (last && source.startMs <= last.endMs) {
      if (source.endMs > last.endMs) last.endMs = source.endMs;
      return;
    }
    merged.push({ startMs: source.startMs, endMs: source.endMs });
  });
  return merged;
}

function clippedHole(startMs, endMs, range) {
  let start = startMs;
  let end = endMs;
  if (range && Number.isFinite(Number(range.startMs))) {
    start = Math.max(start, Number(range.startMs));
  }
  if (range && Number.isFinite(Number(range.endMs))) {
    end = Math.min(end, Number(range.endMs));
  }
  return end > start ? { startMs: start, endMs: end } : null;
}

function surroundingHole(intervals, instantMs, range) {
  if (!intervals.length) return null;
  let previousEnd =
    range && Number.isFinite(Number(range.startMs))
      ? Number(range.startMs)
      : intervals[0].startMs;
  for (const interval of intervals) {
    if (instantMs < interval.startMs) {
      return clippedHole(previousEnd, interval.startMs, range);
    }
    if (instantMs < interval.endMs) return null;
    previousEnd = Math.max(previousEnd, interval.endMs);
  }
  const end =
    range && Number.isFinite(Number(range.endMs)) ? Number(range.endMs) : previousEnd;
  return clippedHole(previousEnd, end, range);
}

/** Resolve one camera's pane state for a shared instant. */
export function resolvePaneCamera({
  instantMs,
  sources = [],
  supported = true,
  enabled = true,
  reason = null,
  skewSeconds = 0,
  offsetSeconds = 0,
  range = null,
} = {}) {
  const effectiveMs = paneCameraTime(instantMs, { skewSeconds, offsetSeconds });
  const list = Array.isArray(sources) ? sources : [];
  const base = {
    status: "empty",
    source: null,
    mediaSeconds: null,
    effectiveMs,
    gap: null,
    reason: reason || null,
  };
  if (supported === false) return { ...base, status: "unsupported" };
  if (!list.length) {
    return { ...base, status: enabled === false ? "disabled" : "empty" };
  }
  if (!Number.isFinite(Number(instantMs))) return { ...base, status: "gap" };
  const source = sourceAtTime(list, effectiveMs);
  if (source) {
    return {
      ...base,
      status: "playing",
      source,
      mediaSeconds: (effectiveMs - source.startMs) / 1000,
      gap: null,
    };
  }
  return {
    ...base,
    status: "gap",
    gap: surroundingHole(mergedSourceIntervals(list), effectiveMs, range),
  };
}

/** Decide what the shared tick should do to one pane. */
export function planSync(
  resolved,
  {
    loadedKey = null,
    actualSeconds = null,
    pendingSeek = false,
    driftToleranceSeconds = SYNC_DRIFT_TOLERANCE_SECONDS,
  } = {},
) {
  const mediaSeconds =
    resolved && Number.isFinite(Number(resolved.mediaSeconds))
      ? Number(resolved.mediaSeconds)
      : null;
  if (!resolved || resolved.status !== "playing" || !resolved.source) {
    return { action: "pause", mediaSeconds };
  }
  if (resolved.source.key !== loadedKey) return { action: "swap", mediaSeconds };
  if (pendingSeek) return { action: "hold", mediaSeconds };
  const actual = Number(actualSeconds);
  if (!Number.isFinite(actual)) return { action: "seek", mediaSeconds };
  if (Math.abs(actual - mediaSeconds) > Number(driftToleranceSeconds)) {
    return { action: "seek", mediaSeconds };
  }
  return { action: "hold", mediaSeconds };
}

/** Union of every camera's sources, used as the shared scrubber range. */
export function sharedRange(cameras) {
  const list = Array.isArray(cameras) ? cameras : [];
  let startMs = Infinity;
  let endMs = -Infinity;
  list.forEach((camera) => {
    const sources =
      camera && Array.isArray(camera.sources) ? camera.sources : buildPaneSources(camera || {});
    sources.forEach((source) => {
      if (!Number.isFinite(source.startMs) || !Number.isFinite(source.endMs)) return;
      startMs = Math.min(startMs, source.startMs);
      endMs = Math.max(endMs, source.endMs);
    });
  });
  return endMs > startMs ? { startMs, endMs } : null;
}

/** Per-camera coverage lane model: buckets, recorded time, and hole count. */
export function laneModel(camera, { startMs, endMs, buckets = DEFAULT_BUCKETS } = {}) {
  const item = camera || {};
  const segments = Array.isArray(item.segments) ? item.segments : [];
  const from = Number(startMs);
  const to = Number(endMs);
  const usable = Number.isFinite(from) && Number.isFinite(to) && to > from;
  const intervals = segments
    .map((row) => (row ? { start: row.start, end: row.end } : null))
    .filter(Boolean);
  const bucketValues = usable ? coverageBuckets(intervals, from, to, buckets) : [];
  const holes = usable ? uncoveredRanges(segments, from, to) : [];
  let recordedSeconds = 0;
  segments.forEach((row) => {
    if (!row) return;
    const segmentStart = toMillis(row.start);
    const segmentEnd = toMillis(row.end);
    if (
      !Number.isFinite(segmentStart) ||
      !Number.isFinite(segmentEnd) ||
      segmentEnd <= segmentStart
    ) {
      return;
    }
    const clippedStart = usable ? Math.max(segmentStart, from) : segmentStart;
    const clippedEnd = usable ? Math.min(segmentEnd, to) : segmentEnd;
    if (clippedEnd > clippedStart) recordedSeconds += (clippedEnd - clippedStart) / 1000;
  });
  return {
    cameraId: String(item.camera_id || item.cameraId || ""),
    name: String(item.name || item.camera_id || item.cameraId || "Camera"),
    status: String(item.status || item.state || "empty"),
    buckets: bucketValues,
    recordedSeconds,
    gapCount: segments.length ? holes.length : 0,
  };
}

/** Desktop grid vs. phone single-pane layout for the selected pane count. */
export function reviewLayout({
  count = 0,
  viewportWidth = 0,
  activeIndex = 0,
  breakpoint = SYNC_LAYOUT_BREAKPOINT,
} = {}) {
  const total = Math.max(0, Math.floor(finiteOr(count, 0)));
  const width = Number(viewportWidth);
  const single = !Number.isFinite(width) || width <= Number(breakpoint);
  const columns = single ? 1 : Math.min(4, Math.max(1, total));
  const lastIndex = Math.max(0, total - 1);
  const index = Math.min(lastIndex, Math.max(0, Math.floor(finiteOr(activeIndex, 0))));
  return { layout: single ? "single" : "grid", columns, activeIndex: index };
}

/** Operator-facing pane copy for every resolved state. */
export function statusLabel(status, { instantMs } = {}) {
  switch (status) {
    case "playing":
      return "Recording";
    case "gap": {
      const ms = Number(instantMs);
      return Number.isFinite(ms)
        ? `No recording at ${formatClockTime(new Date(ms))}`
        : "No recording at this time";
    }
    case "empty":
      return "No recordings for this day";
    case "disabled":
      return "Continuous recording is off for this camera";
    case "unsupported":
      return "Continuous recording isn't supported for this camera";
    default:
      return "";
  }
}

/** Browser-local `YYYY-MM-DD` for a chosen start time. */
export function localDayKey(instantMs) {
  const value = toMillis(instantMs);
  const date = new Date(Number.isFinite(value) ? value : instantMs);
  if (Number.isNaN(date.getTime())) return "";
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}
