// Pure time-math harness for the recordings browser helpers.
// Invoked as: node recordings_utils_check.mjs <path-to-static/js>

import path from "node:path";
import { pathToFileURL } from "node:url";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node recordings_utils_check.mjs <js-dir>");
  process.exit(2);
}

const moduleUrl = pathToFileURL(
  path.join(jsDir, "utils", "recordings.js"),
).href;
const {
  formatBytes,
  normalizeSegments,
  segmentAtTime,
  uncoveredRanges,
} = await import(moduleUrl);

const day = "2026-12-11";
const spans = normalizeSegments([
  {
    path: "continuous/cam1/a.mp4",
    media_uri: "/media/continuous/cam1/a.mp4",
    start: `${day}T10:00:00-06:00`,
    end: `${day}T10:01:00-06:00`,
    size: 1536,
  },
  {
    path: "continuous/cam1/b.mp4",
    media_uri: "/media/continuous/cam1/b.mp4",
    start: `${day}T10:03:00-06:00`,
    end: `${day}T10:04:00-06:00`,
    size: 2048,
  },
  { start: "not-a-date", end: "also-bad", media_uri: "/media/x.mp4" },
]);

if (spans.length !== 2) throw new Error(`malformed segments were not ignored: ${spans.length}`);

const instant = Date.parse(`${day}T10:00:30-06:00`);
const match = segmentAtTime(spans, instant);
if (!match || !match.media_uri.endsWith("a.mp4")) {
  throw new Error("segmentAtTime did not return the containing span");
}

const holes = uncoveredRanges(
  spans,
  Date.parse(`${day}T10:00:00-06:00`),
  Date.parse(`${day}T10:04:00-06:00`),
);
if (holes.length !== 1 || holes[0].startMs !== instant + 30 * 1000) {
  throw new Error(`unexpected uncovered ranges: ${JSON.stringify(holes)}`);
}

if (formatBytes(1536) !== "1.5 KB") {
  throw new Error(`formatBytes(1536) returned ${formatBytes(1536)}`);
}

console.log("PASS: recordings helpers are defensive and time-aware");
