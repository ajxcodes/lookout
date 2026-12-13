/**
 * Pure helpers for the continuous-recordings browser.
 *
 * Every helper tolerates missing or malformed fields so a partial API payload
 * can never break the viewer.
 */

const MINUTE = 60 * 1000;

function toMillis(value) {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  const ms = new Date(value).getTime();
  return Number.isFinite(ms) ? ms : NaN;
}

function isoTimestamp(ms) {
  return new Date(ms).toISOString();
}

function normaliseSegment(raw) {
  if (!raw || typeof raw !== "object") return null;
  const startMs = toMillis(raw.start);
  const endMs = toMillis(raw.end);
  if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs <= startMs) {
    return null;
  }
  const path = typeof raw.path === "string" ? raw.path : "";
  const mediaUri =
    typeof raw.media_uri === "string" && raw.media_uri
      ? raw.media_uri
      : path
        ? `/media/${path}`
        : "";
  if (!mediaUri) return null;
  return {
    camera_id: typeof raw.camera_id === "string" ? raw.camera_id : "",
    path,
    media_uri: mediaUri,
    size: Number.isFinite(Number(raw.size)) ? Number(raw.size) : 0,
    in_progress: Boolean(raw.in_progress),
    start: typeof raw.start === "string" ? raw.start : isoTimestamp(startMs),
    end: typeof raw.end === "string" ? raw.end : isoTimestamp(endMs),
    startMs,
    endMs,
    duration: (endMs - startMs) / 1000,
  };
}

/** Normalise an API envelope (or a bare array) into sorted, defensive spans. */
export function normalizeSegments(payload) {
  const rows = Array.isArray(payload)
    ? payload
    : payload && Array.isArray(payload.segments)
      ? payload.segments
      : [];
  return rows
    .map(normaliseSegment)
    .filter(Boolean)
    .sort((a, b) => a.startMs - b.startMs || a.path.localeCompare(b.path));
}

/** Return the span containing `ms`, or null. */
export function segmentAtTime(segments, ms) {
  if (!Number.isFinite(ms)) return null;
  const spans = normalizeSegments(segments);
  return (
    spans.find((span) => span.startMs <= ms && ms < span.endMs) || null
  );
}

/** Return holes between the first and last span, ignoring tiny rounding gaps. */
export function gapsBetween(segments, minGapMs = 1000) {
  const spans = normalizeSegments(segments);
  const gaps = [];
  for (let index = 1; index < spans.length; index += 1) {
    const previous = spans[index - 1];
    const current = spans[index];
    const startMs = Math.max(previous.endMs, spans[index - 1].startMs);
    const endMs = current.startMs;
    if (endMs - startMs >= minGapMs) {
      gaps.push({ startMs, endMs, start: isoTimestamp(startMs), end: isoTimestamp(endMs) });
    }
  }
  return gaps;
}

/** Merge spans into non-overlapping coverage intervals. */
export function coverageIntervals(segments) {
  const spans = normalizeSegments(segments);
  const merged = [];
  spans.forEach((span) => {
    const last = merged[merged.length - 1];
    if (last && span.startMs <= last.endMs) {
      if (span.endMs > last.endMs) last.endMs = span.endMs;
      return;
    }
    merged.push({ startMs: span.startMs, endMs: span.endMs });
  });
  return merged.map((interval) => ({
    startMs: interval.startMs,
    endMs: interval.endMs,
    start: isoTimestamp(interval.startMs),
    end: isoTimestamp(interval.endMs),
  }));
}

/** Return uncovered ranges inside [startMs, endMs]. */
export function uncoveredRanges(segments, startMs, endMs, toleranceMs = 500) {
  if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs <= startMs) {
    return [];
  }
  const intervals = coverageIntervals(segments);
  const holes = [];
  let cursor = startMs;
  for (const interval of intervals) {
    if (interval.endMs <= cursor) continue;
    if (interval.startMs >= endMs) break;
    if (interval.startMs > cursor + toleranceMs) {
      holes.push({ startMs: cursor, endMs: interval.startMs });
    }
    cursor = Math.max(cursor, interval.endMs);
    if (cursor >= endMs - toleranceMs) break;
  }
  if (cursor < endMs - toleranceMs) holes.push({ startMs: cursor, endMs });
  return holes.map((hole) => ({
    startMs: hole.startMs,
    endMs: hole.endMs,
    start: isoTimestamp(hole.startMs),
    end: isoTimestamp(hole.endMs),
  }));
}

/** "1.5 KB", "512 B", "2.0 MB". */
export function formatBytes(bytes) {
  const value = Number(bytes);
  if (!Number.isFinite(value) || value <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let size = value;
  let index = 0;
  while (size >= 1024 && index < units.length - 1) {
    size /= 1024;
    index += 1;
  }
  if (index === 0) return `${Math.round(size)} B`;
  return `${size.toFixed(1)} ${units[index]}`;
}

/** "0:05", "1:05", or "1:05:09". */
export function formatDuration(seconds) {
  const total = Number.isFinite(Number(seconds)) ? Math.max(0, Math.floor(Number(seconds))) : 0;
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const pad = (value) => String(value).padStart(2, "0");
  if (hours > 0) return `${hours}:${pad(minutes)}:${pad(secs)}`;
  return `${minutes}:${pad(secs)}`;
}

/** Build an ISO timestamp from a day-start ISO and an HH:MM[:SS] input. */
export function timeToIso(dayStartIso, hhmmss) {
  const dayStart = toMillis(dayStartIso);
  if (!Number.isFinite(dayStart) || typeof hhmmss !== "string") return null;
  const match = hhmmss.trim().match(/^(\d{1,2}):(\d{2})(?::(\d{2}))?$/);
  if (!match) return null;
  const hours = Number(match[1]);
  const minutes = Number(match[2]);
  const seconds = Number(match[3] || 0);
  if (hours > 23 || minutes > 59 || seconds > 59) return null;
  return isoTimestamp(dayStart + hours * 3600000 + minutes * MINUTE + seconds * 1000);
}

/** Validate a requested export range against the configured cap. */
export function validateExportRange({ startMs, endMs, maxRangeSeconds }) {
  if (!Number.isFinite(startMs) || !Number.isFinite(endMs)) {
    return { ok: false, reason: "Choose a valid start and end time" };
  }
  if (endMs <= startMs) {
    return { ok: false, reason: "Export end must be after start" };
  }
  const seconds = (endMs - startMs) / 1000;
  const cap = Number(maxRangeSeconds);
  if (Number.isFinite(cap) && cap > 0 && seconds > cap) {
    return {
      ok: false,
      reason: `Export range exceeds the ${cap} s cap`,
    };
  }
  return { ok: true, reason: "", seconds };
}

/** Summarize a delete preview plan with protected event-clip copy. */
export function summarizeDeletePlan(plan) {
  if (!plan || typeof plan !== "object") {
    return { text: "Nothing selected", segments: 0, exports: 0, eventClips: 0 };
  }
  const segments = plan.segments && typeof plan.segments === "object" ? plan.segments : {};
  const exports = plan.exports && typeof plan.exports === "object" ? plan.exports : {};
  const eventClips = plan.event_clips && typeof plan.event_clips === "object" ? plan.event_clips : {};
  const segmentCount = Number(segments.count) || 0;
  const exportCount = Number(exports.count) || 0;
  const eventCount = Number(eventClips.count) || 0;
  const totalBytes = Number((plan.totals && plan.totals.bytes) || 0);
  const text = `${segmentCount} segment(s) · ${formatBytes(
    Number(segments.bytes) || 0,
  )}, ${exportCount} export(s) · ${formatBytes(
    Number(exports.bytes) || 0,
  )} — ${eventCount} Event clip(s) protected`;
  return {
    text,
    segments: segmentCount,
    exports: exportCount,
    eventClips: eventCount,
    bytes: totalBytes,
  };
}

/** Describe a retention forecast in operator-facing copy. */
export function formatRetentionForecast(forecast) {
  if (!forecast || typeof forecast !== "object") {
    return "Retention forecast unavailable";
  }
  const days = Number(forecast.retention_days);
  const state = typeof forecast.state === "string" ? forecast.state : "insufficient_data";
  if (state === "insufficient_data") {
    return `Retention ${Number.isFinite(days) ? `${days} day(s)` : "unknown"} · needs more media to forecast`;
  }
  const projected = formatBytes(Number(forecast.projected_bytes) || 0);
  if (state === "over_quota") {
    return `Retention ${days} day(s) · currently over quota (projected ${projected})`;
  }
  if (state === "quota_limited") {
    return `Retention ${days} day(s) · quota-limited (projected ${projected})`;
  }
  return `Retention ${days} day(s) · projected ${projected}`;
}
