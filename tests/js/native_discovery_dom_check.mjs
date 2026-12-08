// Headless DOM harness for the real shared native-discovery component.
// Stubs /api/native/status, /api/native/discover, and /api/native/adopt, then
// exercises refresh, discovery row rendering, selection, adoption, the
// no-restart message, the restart message, and the draft merge. Invoked as:
//   node native_discovery_dom_check.mjs <absolute-path-to-static/js>

import { pathToFileURL } from "node:url";
import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node native_discovery_dom_check.mjs <js-dir>");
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
  wyze_configured: false,
  ring_configured: true,
  wyze_native_ingestion: false,
  ring_native_ingestion: false,
};

const catalogEntry = {
  id: "ring-dev-1",
  name: "Front Door",
  model: "doorbell_2",
  family: "doorbell",
  online: true,
  connection_status: "online",
  provider: "ring",
  adopted: false,
};

const adoptedCamera = {
  id: "front-door",
  name: "Front Door",
  stream_url: "ring://ring-dev-1?camera_id=ring-dev-1&device_id=hw-1",
  camera_type: "ring",
  provider: "ring",
  native_provider: "ring",
  native_device_id: "ring-dev-1",
  native_model: "doorbell_2",
  enabled: true,
};

const calls = [];
let adoptCount = 0;

const makeResponse = (payload, ok = true, status = 200) => ({
  ok,
  status,
  json: async () => payload,
});

globalThis.fetch = async (url, options = {}) => {
  const method = options.method || "GET";
  let parsedBody = null;
  try {
    parsedBody = options.body ? JSON.parse(options.body) : null;
  } catch (_err) {
    parsedBody = null;
  }
  calls.push({ url, method, body: parsedBody });

  if (url.endsWith("/api/native/status")) return makeResponse(statusPayload);
  if (url.endsWith("/api/native/discover")) {
    return makeResponse({
      status: "ok",
      provider: "ring",
      devices: [{ id: "ring-dev-1", native_provider: "ring" }],
      cameras: [catalogEntry],
      models_backfilled: 0,
    });
  }
  if (url.endsWith("/api/native/adopt")) {
    adoptCount += 1;
    const restartRequired = adoptCount > 1;
    return makeResponse({
      status: "adopted",
      provider: "ring",
      adopted: [
        {
          camera_id: "front-door",
          native_device_id: "ring-dev-1",
          native_provider: "ring",
          name: "Front Door",
          stream_url: adoptedCamera.stream_url,
          created: adoptCount === 1,
        },
      ],
      cameras: [adoptedCamera],
      native_ingestion: true,
      native_device_ids: ["ring-dev-1"],
      persisted: true,
      activation: {
        stream_manager_running: !restartRequired,
        event_poller_running: !restartRequired,
        restart_required: restartRequired,
        detail: restartRequired ? "go2rtc is unavailable" : null,
      },
      restart_required: restartRequired,
    });
  }
  return makeResponse({ detail: `unexpected ${method} ${url}` }, false, 404);
};

const moduleUrl = pathToFileURL(`${jsDir}/components/native-discovery.js`).href;
const { NativeDiscoveryPanel, mergeAdoptedCameras } = await import(moduleUrl);

const panel = new NativeDiscoveryPanel({ container: mount });
await panel.refresh();
await panel.discover("ring");

const rows = mount.querySelectorAll(".native-device-row");
const catalog = rows.map((row) => ({
  id: row.dataset.deviceId,
  name: row.querySelector(".native-device-name")?.textContent || "",
  model: row.querySelector(".native-device-model")?.textContent || "",
  status: row.querySelector(".native-device-status")?.textContent || "",
  provider: row.querySelector(".native-device-provider")?.textContent || "",
}));

const rowCheckbox = () => mount.querySelectorAll(".native-device-select")[0];
rowCheckbox().checked = true;
await panel.adopt("ring");

const adoptCall = calls.find((call) => call.url.endsWith("/api/native/adopt"));
const adoptStatus = mount.querySelector("#native-discovery-status-ring")?.textContent || "";

rowCheckbox().checked = true;
await panel.adopt("ring");
const restartStatus = mount.querySelector("#native-discovery-status-ring")?.textContent || "";

const legacy = { id: "front-porch", name: "Legacy Porch", stream_url: "rtsp://legacy.example" };
const mergedOnce = mergeAdoptedCameras([legacy], [adoptedCamera]);
const mergedTwice = mergeAdoptedCameras(mergedOnce, [adoptedCamera]);

const result = {
  catalog,
  adoptBody: adoptCall ? adoptCall.body : null,
  adoptStatus,
  restartStatus,
  mergedOnce,
  mergedTwice,
};

console.log(`DOM_RESULT=${JSON.stringify(result)}`);
