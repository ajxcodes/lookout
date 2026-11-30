// Pure bucket-math harness for the read-only SD coverage lane.
// Invoked as: node sd_coverage_check.mjs <path-to-static/js>

import path from "node:path";
import { pathToFileURL } from "node:url";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node sd_coverage_check.mjs <js-dir>");
  process.exit(2);
}

const moduleUrl = pathToFileURL(
  path.join(jsDir, "utils", "coverage.js"),
).href;
const { coverageBuckets, coverageSeconds, formatCoverageDuration } =
  await import(moduleUrl);

const start = Date.parse("2026-11-26T00:00:00Z");
const end = start + 24 * 60 * 60 * 1000;
const hour = [
  { start: "2026-11-26T00:00:00Z", end: "2026-11-26T01:00:00Z" },
];
const halfHour = [
  { start: "2026-11-26T00:00:00Z", end: "2026-11-26T00:30:00Z" },
];

const full = coverageBuckets(hour, start, end, 24);
const half = coverageBuckets(halfHour, start, end, 24);

console.log(
  `COVERAGE_RESULT=${JSON.stringify({
    buckets: full.length,
    first: full[0],
    second: full[1],
    half: half[0],
    seconds: coverageSeconds(hour),
    duration: formatCoverageDuration(8100),
    zero: formatCoverageDuration(0),
  })}`,
);
