// Headless contract harness for the phone live-state vocabulary (#271).
//
// Proves the four reducer states project onto exactly three public stream
// states, and that the tile clock chip is a time-only value while the full
// date/time survives as the chip title. No DOM and no network are required.
//
// Invoked as:
//   node phone_state_contract_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node phone_state_contract_check.mjs <js-dir>");
  process.exit(2);
}

const { STREAM_STATES, streamStateForTileState } = await import(
  pathToFileURL(`${jsDir}/utils/live-tile-state.js`).href
);
const { formatClockTime, formatClockTitle } = await import(
  pathToFileURL(`${jsDir}/utils/timezone.js`).href
);

// One authoritative stream state per card.
assert.deepEqual([...STREAM_STATES], ["live", "reconnecting", "offline"]);
assert.equal(streamStateForTileState("live"), "live");
assert.equal(streamStateForTileState("connecting"), "reconnecting");
assert.equal(streamStateForTileState("snapshotFallback"), "reconnecting");
assert.equal(streamStateForTileState("unavailable"), "offline");
assert.equal(streamStateForTileState("unknown-state"), "reconnecting");

// The chip shows a LIVE-free time; the full date lives in the title.
const instant = new Date(Date.UTC(2026, 11, 11, 17, 2, 56));
const time = formatClockTime(instant);
const title = formatClockTitle(instant);
assert.match(time, /^\d{2}:\d{2}:\d{2}$/);
assert.match(title, /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/);
assert.ok(!/LIVE/i.test(time), "the clock chip must never carry a state word");

console.log(
  "RESULT=" +
    JSON.stringify({
      states: [...STREAM_STATES],
      live: streamStateForTileState("live"),
      snapshotFallback: streamStateForTileState("snapshotFallback"),
      unavailable: streamStateForTileState("unavailable"),
      time,
      title,
    })
);
console.log("PASS: phone stream-state and clock vocabulary");
