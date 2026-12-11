// Deterministic policy check for the Live Grid auto-fit module.
//   node tests/js/grid_fit_check.mjs <path-to-static/js>
//
// No DOM, no timers: the module is pure, so the documented fit matrix is
// asserted directly and the whole result is printed as one RESULT= JSON line.

import { pathToFileURL } from "node:url";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node grid_fit_check.mjs <js-dir>");
  process.exit(2);
}

const {
  GRID_DENSITY_COLUMNS,
  GRID_GAP,
  GRID_MAX_COLUMNS,
  GRID_MAX_STAGE_ASPECT,
  GRID_MIN_STAGE_HEIGHT,
  GRID_MIN_STAGE_WIDTH,
  GRID_MIN_STAGE_ASPECT,
  GRID_MOBILE_BREAKPOINT,
  GRID_PREFERRED_STAGE_ASPECT,
  GRID_TILE_CHROME_HEIGHT,
  computeGridFit,
} = await import(pathToFileURL(`${jsDir}/utils/grid-fit.js`).href);

const fail = (message) => {
  console.error(`FAIL: ${message}`);
  process.exit(1);
};

const eq = (actual, expected, label) => {
  if (JSON.stringify(actual) !== JSON.stringify(expected)) {
    fail(`${label}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
  }
};

const shape = (fit) => ({
  columns: fit.columns,
  rows: fit.rows,
  stageWidth: fit.stageWidth,
  stageHeight: fit.stageHeight,
  fitted: fit.fitted,
  scrolls: fit.scrolls,
});

// Documented matrix (plan section 3): gap 16, chrome 78.
const CASES = [
  ["5@914x562", { width: 914, height: 562, count: 5 }, { columns: 3, rows: 2, stageWidth: 294, stageHeight: 195, fitted: true, scrolls: false }],
  ["5@1110x662", { width: 1110, height: 662, count: 5 }, { columns: 3, rows: 2, stageWidth: 359, stageHeight: 245, fitted: true, scrolls: false }],
  ["5@1459x662", { width: 1459, height: 662, count: 5 }, { columns: 3, rows: 2, stageWidth: 475, stageHeight: 245, fitted: true, scrolls: false }],
  ["5@666x662", { width: 666, height: 662, count: 5 }, { columns: 2, rows: 3, stageWidth: 325, stageHeight: 158, fitted: false, scrolls: true }],
  ["5@1439x662", { width: 1439, height: 662, count: 5 }, { columns: 3, rows: 2, stageWidth: 469, stageHeight: 245, fitted: true, scrolls: false }],
  ["5@1440x662", { width: 1440, height: 662, count: 5 }, { columns: 3, rows: 2, stageWidth: 469, stageHeight: 245, fitted: true, scrolls: false }],
  ["6@1110x662", { width: 1110, height: 662, count: 6 }, { columns: 3, rows: 2, stageWidth: 359, stageHeight: 245, fitted: true, scrolls: false }],
  ["8@1459x662", { width: 1459, height: 662, count: 8 }, { columns: 4, rows: 2, stageWidth: 352, stageHeight: 245, fitted: true, scrolls: false }],
  ["8@1110x662", { width: 1110, height: 662, count: 8 }, { columns: 3, rows: 3, stageWidth: 359, stageHeight: 158, fitted: false, scrolls: true }],
  ["12@914x562", { width: 914, height: 562, count: 12 }, { columns: 3, rows: 4, stageWidth: 294, stageHeight: 158, fitted: false, scrolls: true }],
  ["12@1459x662", { width: 1459, height: 662, count: 12 }, { columns: 4, rows: 3, stageWidth: 352, stageHeight: 158, fitted: false, scrolls: true }],
  ["20@1110x662", { width: 1110, height: 662, count: 20 }, { columns: 3, rows: 7, stageWidth: 359, stageHeight: 158, fitted: false, scrolls: true }],
  ["20@666x662", { width: 666, height: 662, count: 20 }, { columns: 2, rows: 10, stageWidth: 325, stageHeight: 158, fitted: false, scrolls: true }],
  ["5@1110x900:locked=2", { width: 1110, height: 900, count: 5, lockedColumns: 2 }, { columns: 2, rows: 3, stageWidth: 547, stageHeight: 211, fitted: true, scrolls: false }],
  ["5@1110x662:locked=4", { width: 1110, height: 662, count: 5, lockedColumns: 4 }, { columns: 4, rows: 2, stageWidth: 265, stageHeight: 158, fitted: false, scrolls: true }],
  ["5@1110x662:forceScroll", { width: 1110, height: 662, count: 5, forceScroll: true }, { columns: 3, rows: 2, stageWidth: 359, stageHeight: 158, fitted: false, scrolls: true }],
  ["5@358x500:locked=2:forceScroll", { width: 358, height: 500, count: 5, lockedColumns: 2, forceScroll: true }, { columns: 2, rows: 3, stageWidth: 171, stageHeight: 158, fitted: false, scrolls: true }],
  ["5@0x0", { width: 0, height: 0, count: 5 }, { columns: 1, rows: 5, stageWidth: 0, stageHeight: 158, fitted: false, scrolls: true }],
  ["0@1110x662", { width: 1110, height: 662, count: 0 }, { columns: 0, rows: 0, stageWidth: 0, stageHeight: 0, fitted: false, scrolls: false }],
];

eq(GRID_MIN_STAGE_WIDTH, 280, "minimum stage width");
eq(GRID_MIN_STAGE_HEIGHT, 158, "minimum stage height");
eq(GRID_MAX_STAGE_ASPECT, 2.4, "maximum preferred aspect");
eq(GRID_MIN_STAGE_ASPECT, 1.0, "minimum preferred aspect");
eq(GRID_TILE_CHROME_HEIGHT, 78, "documented chrome reserve");
eq(GRID_GAP, 16, "grid gap");
eq(GRID_MOBILE_BREAKPOINT, 960, "mobile breakpoint");
eq(GRID_MAX_COLUMNS, 6, "maximum columns");
eq(GRID_PREFERRED_STAGE_ASPECT, 16 / 9, "preferred stage aspect");

const matrix = {};
for (const [key, input, expected] of CASES) {
  const actual = shape(computeGridFit(input));
  eq(actual, expected, key);
  matrix[key] = actual;
}

// Every fitted auto row must clear the documented floor. An explicit density
// lock may exceed the preferred aspect window (it is the user's choice) and is
// therefore only held to the floor.
for (const [key, fit] of Object.entries(matrix)) {
  if (!fit.fitted) continue;
  if (fit.stageWidth < GRID_MIN_STAGE_WIDTH || fit.stageHeight < GRID_MIN_STAGE_HEIGHT) {
    fail(`${key}: fitted stage ${fit.stageWidth}x${fit.stageHeight} is below the floor`);
  }
  if (!key.includes("locked=") && fit.stageWidth / fit.stageHeight > GRID_MAX_STAGE_ASPECT) {
    fail(`${key}: auto-fitted stage aspect exceeds ${GRID_MAX_STAGE_ASPECT}`);
  }
}

console.log(
  `RESULT=${JSON.stringify({
    constants: {
      GRID_MIN_STAGE_WIDTH,
      GRID_MIN_STAGE_HEIGHT,
      GRID_PREFERRED_STAGE_ASPECT,
      GRID_MIN_STAGE_ASPECT,
      GRID_MAX_STAGE_ASPECT,
      GRID_TILE_CHROME_HEIGHT,
      GRID_GAP,
      GRID_MOBILE_BREAKPOINT,
      GRID_MAX_COLUMNS,
      GRID_DENSITY_COLUMNS,
    },
    matrix,
  })}`
);
