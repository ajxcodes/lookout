// Deterministic policy check for the focus-view layout module.
//   node tests/js/focus_layout_check.mjs <path-to-static/js>
//
// No DOM and no timers: the module is pure, so the latch is driven with an
// injected clock and the presentation matrix is asserted row by row.

import { pathToFileURL } from "node:url";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node focus_layout_check.mjs <js-dir>");
  process.exit(2);
}

const {
  ACOUSTIC_SILENCE_MS,
  AUDIBILITY_FLOOR_DB,
  isAudible,
  SilenceLatch,
  resolveAcousticPresentation,
} = await import(pathToFileURL(`${jsDir}/utils/focus-layout.js`).href);

const fail = (message) => {
  console.error(`FAIL: ${message}`);
  process.exit(1);
};

const same = (actual, expected) => JSON.stringify(actual) === JSON.stringify(expected);

const eq = (actual, expected, label) => {
  if (!same(actual, expected)) {
    fail(`${label}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
  }
};

eq(AUDIBILITY_FLOOR_DB, -55, "audibility floor");
eq(ACOUSTIC_SILENCE_MS, 1200, "silence release window");

eq(isAudible({ hasSignal: false, db: -20 }), false, "no frames is never audible");
eq(isAudible({ hasSignal: true, db: -55 }), false, "the floor itself is not audible");
eq(isAudible({ hasSignal: true, db: -20 }), true, "above the floor is audible");

const latch = new SilenceLatch();
const trace = (label, observation, nowMs) => {
  const state = latch.observe(observation, nowMs);
  eq(state, latch.state, `${label}: observe must return the latched state`);
  return state;
};

const latchTrace = {
  attack: trace("attack", { hasSignal: true, db: -20 }, 0),
  quietAt10: trace("quietAt10", { hasSignal: true, db: -58 }, 10),
  heldAt1209: trace("heldAt1209", { hasSignal: true, db: -58 }, 1209),
  releasedAt1210: trace("releasedAt1210", { hasSignal: true, db: -58 }, 1210),
  resumedAt1300: trace("resumedAt1300", { hasSignal: true, db: -30 }, 1300),
};

eq(latchTrace.attack, "audible", "immediate attack");
eq(latchTrace.quietAt10, "audible", "release window holds");
eq(latchTrace.heldAt1209, "audible", "release window holds to 1199ms of silence");
eq(latchTrace.releasedAt1210, "silent", "release fires at 1200ms of silence");
eq(latchTrace.resumedAt1300, "audible", "a new signal expands immediately");

// Repeated identical observations are idempotent and never restart the window.
const idem = new SilenceLatch();
idem.observe({ hasSignal: true, db: -20 }, 0);
const firstQuiet = idem.observe({ hasSignal: true, db: -58 }, 100);
const repeatQuiet = idem.observe({ hasSignal: true, db: -58 }, 100);
const stillHeld = idem.observe({ hasSignal: true, db: -58 }, 1299);
const released = idem.observe({ hasSignal: true, db: -58 }, 1300);
eq(firstQuiet, "audible", "first quiet frame keeps the state");
eq(repeatQuiet, "audible", "repeated quiet frame keeps the state");
eq(stillHeld, "audible", "window measured from the first quiet frame");
eq(released, "silent", "window release at exactly 1200ms");

const reset = new SilenceLatch();
reset.observe({ hasSignal: true, db: -20 }, 0);
eq(reset.reset(), "silent", "reset clears the latch");
const afterReset = reset.observe({ hasSignal: false, db: 0 }, 10);
eq(afterReset, "silent", "a reset latch stays silent without signal");

const MATRIX = [
  { mode: "below", userOverridden: false, audible: false },
  { mode: "below", userOverridden: false, audible: true },
  { mode: "overlay", userOverridden: true, audible: false },
  { mode: "below", userOverridden: true, audible: false },
  { mode: "hidden", userOverridden: false, audible: true },
  { mode: "hidden", userOverridden: true, audible: true },
  { mode: "bogus", userOverridden: false, audible: true },
];

const EXPECTED = [
  { mode: "below", collapsed: true, reason: "silence" },
  { mode: "below", collapsed: false, reason: "signal" },
  { mode: "overlay", collapsed: false, reason: "user" },
  { mode: "below", collapsed: false, reason: "user" },
  { mode: "hidden", collapsed: true, reason: "mode" },
  { mode: "hidden", collapsed: true, reason: "mode" },
  { mode: "below", collapsed: false, reason: "signal" },
];

const matrix = MATRIX.map((input, index) => {
  const output = resolveAcousticPresentation(input);
  if (!same(output, EXPECTED[index])) {
    fail(`matrix row ${index}: expected ${JSON.stringify(EXPECTED[index])}, got ${JSON.stringify(output)}`);
  }
  return { input, output };
});

const result = {
  floorDb: AUDIBILITY_FLOOR_DB,
  silenceMs: ACOUSTIC_SILENCE_MS,
  latch: latchTrace,
  afterReset,
  idempotent: { firstQuiet, repeatQuiet, stillHeld, released },
  matrix,
};

console.log(`RESULT=${JSON.stringify(result)}`);
console.log("PASS: focus layout policy");
process.exit(0);
