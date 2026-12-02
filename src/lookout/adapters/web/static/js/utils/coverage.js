/**
 * Pure helpers for the read-only SD coverage lane.
 *
 * Intervals arrive as `{start, end}` ISO strings from the API. Every helper
 * tolerates missing/invalid values so a malformed response cannot break the
 * existing scrubber.
 */

const DEFAULT_BUCKETS = 48;

function toMillis(value) {
  const ms = new Date(value).getTime();
  return Number.isFinite(ms) ? ms : NaN;
}

/**
 * Return the recorded fraction (0..1) of each bucket across [startMs, endMs].
 */
export function coverageBuckets(intervals, startMs, endMs, bucketCount) {
  const count =
    Number.isFinite(bucketCount) && bucketCount > 0
      ? Math.floor(bucketCount)
      : DEFAULT_BUCKETS;
  const buckets = new Array(count).fill(0);
  const span = endMs - startMs;
  if (!Number.isFinite(span) || span <= 0) return buckets;

  const bucketMs = span / count;
  (Array.isArray(intervals) ? intervals : []).forEach((interval) => {
    if (!interval) return;
    const start = toMillis(interval.start);
    const end = toMillis(interval.end);
    if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return;

    const clippedStart = Math.max(start, startMs);
    const clippedEnd = Math.min(end, endMs);
    if (clippedEnd <= clippedStart) return;

    for (let index = 0; index < count; index += 1) {
      const bucketStart = startMs + index * bucketMs;
      const bucketEnd = bucketStart + bucketMs;
      const overlap =
        Math.min(clippedEnd, bucketEnd) - Math.max(clippedStart, bucketStart);
      if (overlap > 0) {
        buckets[index] = Math.min(1, buckets[index] + overlap / bucketMs);
      }
    }
  });
  return buckets;
}

/** Total recorded seconds across the supplied intervals. */
export function coverageSeconds(intervals) {
  let total = 0;
  (Array.isArray(intervals) ? intervals : []).forEach((interval) => {
    if (!interval) return;
    const start = toMillis(interval.start);
    const end = toMillis(interval.end);
    if (Number.isFinite(start) && Number.isFinite(end) && end > start) {
      total += (end - start) / 1000;
    }
  });
  return total;
}

/** Human summary: "2 h 15 m", "45 m", or "No recordings". */
export function formatCoverageDuration(seconds) {
  const total =
    Number.isFinite(seconds) && seconds > 0 ? Math.floor(seconds) : 0;
  if (total <= 0) return "No recordings";
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  if (hours > 0 && minutes > 0) return `${hours} h ${minutes} m`;
  if (hours > 0) return `${hours} h`;
  return `${minutes} m`;
}
