// Headless harness for the shared empty-state model (TR-4).
// Drives the real TimelineList through every state and checks the Live Grid
// shares the same precedence and words.
// Invoked as:
//   node empty_state_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node empty_state_dom_check.mjs <js-dir>");
  process.exit(2);
}

function memoryStorage() {
  const map = new Map();
  return {
    getItem(key) {
      return map.has(key) ? map.get(key) : null;
    },
    setItem(key, value) {
      map.set(key, String(value));
    },
    removeItem(key) {
      map.delete(key);
    },
  };
}

const { documentShim } = createDom();
globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost" },
  addEventListener() {},
  removeEventListener() {},
  sessionStorage: memoryStorage(),
  localStorage: memoryStorage(),
};
globalThis.localStorage = globalThis.window.localStorage;

const { TimelineList } = await import(
  pathToFileURL(`${jsDir}/components/timeline.js`).href
);
const { EMPTY_STATE_MESSAGES, resolveEmptyState } = await import(
  pathToFileURL(`${jsDir}/components/empty-state.js`).href
);

const container = documentShim.createElement("div");
const timeline = new TimelineList({
  container,
  onSelectEvent: () => {},
  onDeleteEvent: () => {},
});

const message = () => {
  const el = container.querySelector(".timeline-empty-message");
  assert.ok(el, "timeline must render an empty message");
  return el.textContent;
};

assert.deepEqual(EMPTY_STATE_MESSAGES, {
  loading: "Loading cameras…",
  no_cameras: "No cameras configured — add a camera in Settings to see events",
  all_disabled: "All cameras are disabled — enable one in Settings to see events",
  none_selected: "No cameras selected — choose a camera in the Cameras menu to see events",
  no_events: "No events yet — events will appear here after motion is detected",
});

// 1. Loading: cameras have not been fetched yet.
timeline.setFilterContext({ label: "All", cameraCount: 0, enabledCameraCount: 0 });
assert.equal(message(), "Loading cameras…");

// 2. No cameras configured.
timeline.setCameras([]);
timeline.setFilterContext({ label: "All", cameraCount: 0, enabledCameraCount: 0 });
assert.equal(
  message(),
  "No cameras configured — add a camera in Settings to see events"
);

// 3. All cameras disabled.
timeline.setCameras([{ id: "a", name: "A", enabled: false }]);
timeline.setFilterContext({ label: "All", cameraCount: 1, enabledCameraCount: 0 });
assert.equal(
  message(),
  "All cameras are disabled — enable one in Settings to see events"
);

// 4. None selected (grid scope).
timeline.setCameras([{ id: "a", name: "A", enabled: true }]);
timeline.setFilterContext({ label: "All", cameraCount: 1, enabledCameraCount: 1, selectedCameraCount: 0 });
assert.equal(
  message(),
  "No cameras selected — choose a camera in the Cameras menu to see events"
);

// 5. No events yet.
timeline.setFilterContext({ label: "All", cameraCount: 1, enabledCameraCount: 1, selectedCameraCount: 1 });
assert.equal(
  message(),
  "No events yet — events will appear here after motion is detected"
);

// 6. Filter miss.
timeline.setFilterContext({
  label: "Wildlife",
  cameraCount: 1,
  enabledCameraCount: 1,
  selectedCameraCount: 1,
});
assert.equal(message(), "No wildlife events in the selected cameras");

// The Live Grid resolves the same states with the same precedence.
assert.equal(
  resolveEmptyState({
    surface: "grid",
    camerasLoaded: false,
  }).message,
  "Loading cameras…"
);
assert.equal(
  resolveEmptyState({
    surface: "grid",
    camerasLoaded: true,
    cameraCount: 0,
    enabledCameraCount: 0,
  }).message,
  "No cameras configured — add a camera in Settings to see events"
);
assert.equal(
  resolveEmptyState({
    surface: "grid",
    camerasLoaded: true,
    cameraCount: 2,
    enabledCameraCount: 0,
  }).message,
  "All cameras are disabled — enable one in Settings to see events"
);
assert.equal(
  resolveEmptyState({
    surface: "grid",
    camerasLoaded: true,
    cameraCount: 2,
    enabledCameraCount: 2,
    selectedCameraCount: 0,
  }).message,
  "No cameras selected — choose a camera in the Cameras menu to see events"
);
assert.equal(
  resolveEmptyState({
    surface: "grid",
    camerasLoaded: true,
    cameraCount: 2,
    enabledCameraCount: 2,
    selectedCameraCount: 1,
  }),
  null
);

console.log("PASS: empty state DOM harness");
