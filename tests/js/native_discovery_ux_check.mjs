// Headless UX harness for the redesigned native-discovery panel.
// Exercises the initial disabled state, per-device + select-all selection,
// loading/empty/error/success states, and the restart instruction.
//   node native_discovery_ux_check.mjs <absolute-path-to-static/js>

import { pathToFileURL } from "node:url";
import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node native_discovery_ux_check.mjs <js-dir>");
  process.exit(2);
}

const { body, documentShim } = createDom();

globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost", search: "", href: "" },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  addEventListener() {},
  document: documentShim,
};
globalThis.localStorage = globalThis.window.localStorage;

const mount = new El("div");
mount.id = "native-discovery-panel";
body.appendChild(mount);

const statusPayload = {
  status: "ok",
  wyze_configured: true,
  ring_configured: true,
  bad_configured: true,
  wyze_native_ingestion: false,
  ring_native_ingestion: false,
  bad_native_ingestion: false,
};

const camera = (id, name) => ({
  id,
  name,
  model: "doorbell_2",
  family: "doorbell",
  online: true,
  connection_status: "online",
  provider: "ring",
  adopted: false,
  icon: "🚪",
  icon_custom: null,
});

const ringCatalog = [camera("ring-dev-1", "Front Door"), camera("ring-dev-2", "Back Yard")];

let adoptCount = 0;
const makeResponse = (payload, ok = true, status = 200) => ({
  ok,
  status,
  json: async () => payload,
});

globalThis.fetch = async (url, options = {}) => {
  let parsedBody = {};
  try {
    parsedBody = options.body ? JSON.parse(options.body) : {};
  } catch (_err) {
    parsedBody = {};
  }
  if (url.endsWith("/api/native/status")) return makeResponse(statusPayload);
  if (url.endsWith("/api/native/discover")) {
    if (parsedBody.provider === "bad") {
      return makeResponse({ detail: "provider exploded" }, false, 502);
    }
    if (parsedBody.provider === "wyze") {
      return makeResponse({ status: "ok", provider: "wyze", devices: [], cameras: [] });
    }
    return makeResponse({ status: "ok", provider: "ring", devices: [], cameras: ringCatalog });
  }
  if (url.endsWith("/api/native/adopt")) {
    adoptCount += 1;
    const restartRequired = adoptCount > 1;
    return makeResponse({
      status: "adopted",
      provider: "ring",
      adopted: [{ camera_id: "front-door", native_device_id: "ring-dev-1" }],
      cameras: [],
      restart_required: restartRequired,
      activation: {
        stream_manager_running: !restartRequired,
        event_poller_running: !restartRequired,
        restart_required: restartRequired,
        detail: restartRequired ? "go2rtc is unavailable" : null,
      },
    });
  }
  return makeResponse({ detail: `unexpected ${url}` }, false, 404);
};

const { NativeDiscoveryPanel } = await import(
  pathToFileURL(`${jsDir}/components/native-discovery.js`).href
);

const panel = new NativeDiscoveryPanel({ container: mount, providers: ["ring", "wyze", "bad"] });
await panel.refresh();

const section = (provider) => mount.querySelector(`#native-discovery-${provider}`);
const statusText = (provider) =>
  mount.querySelector(`#native-discovery-status-${provider}`)?.textContent || "";
const adoptButton = (provider) => mount.querySelector(`#btn-native-adopt-${provider}`);
const selectAll = (provider) => mount.querySelector(`#native-select-all-${provider}`);
const boxes = (provider) => mount.querySelectorAll(`.native-device-select`);

const initial = {
  adoptDisabled: adoptButton("ring").disabled,
  selectAllChecked: Boolean(selectAll("ring").checked),
  state: section("ring").dataset.state,
};

// --- Selection ------------------------------------------------------------
const ringPending = panel.discover("ring");
const loading = { state: section("ring").dataset.state };
await ringPending;

const first = boxes("ring")[0];
first.checked = true;
first.dispatch("change");
const selection = {
  adoptDisabled: adoptButton("ring").disabled,
  selectAllIndeterminate: Boolean(selectAll("ring").indeterminate),
};

const all = selectAll("ring");
all.checked = true;
all.dispatch("change");
const selectedBoxes = boxes("ring").filter((box) => box.checked);
const selectAllResult = {
  allChecked: Boolean(all.checked),
  count: selectedBoxes.length,
  countText: mount.querySelector(".native-selection-count")?.textContent || "",
};

// --- Adoption outcomes ----------------------------------------------------
await panel.adopt("ring");
const adopted = { state: section("ring").dataset.state, text: statusText("ring") };

const restartFirst = boxes("ring")[0];
restartFirst.checked = true;
restartFirst.dispatch("change");
await panel.adopt("ring");
const restart = { state: section("ring").dataset.state, text: statusText("ring") };

// --- Empty / error --------------------------------------------------------
await panel.discover("wyze");
const empty = { state: section("wyze").dataset.state, text: statusText("wyze") };

await panel.discover("bad");
const error = { state: section("bad").dataset.state, text: statusText("bad") };

const result = {
  initial,
  loading,
  selection,
  selectAll: selectAllResult,
  adopted,
  restart,
  empty,
  error,
};

console.log(`DOM_RESULT=${JSON.stringify(result)}`);
