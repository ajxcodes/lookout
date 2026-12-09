// Headless harness for per-device emoji selection in native discovery.
// Verifies row prefill/placeholder, the cleared-custom-icon contract, the
// chosen icons map, and that untouched rows omit the icons key entirely.
//   node native_discovery_emoji_check.mjs <absolute-path-to-static/js>

import { pathToFileURL } from "node:url";
import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node native_discovery_emoji_check.mjs <js-dir>");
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
  ring_configured: true,
  wyze_configured: false,
  ring_native_ingestion: true,
  wyze_native_ingestion: false,
};

const catalog = [
  {
    id: "ring-dev-1",
    name: "front-door",
    model: "doorbell_2",
    family: "doorbell",
    online: true,
    provider: "ring",
    adopted: true,
    icon: "🦉",
    icon_custom: "🦉",
  },
  {
    id: "ring-dev-2",
    name: "back-yard",
    model: "stickup_cam",
    family: "camera",
    online: false,
    provider: "ring",
    adopted: false,
    icon: "🌲",
    icon_custom: null,
  },
  {
    id: "ring-dev-3",
    name: "office",
    model: "stickup_cam",
    family: "camera",
    online: true,
    provider: "ring",
    adopted: false,
    icon: "💼",
    icon_custom: null,
  },
];

const adoptBodies = [];
const makeResponse = (payload) => ({ ok: true, status: 200, json: async () => payload });

globalThis.fetch = async (url, options = {}) => {
  let parsedBody = {};
  try {
    parsedBody = options.body ? JSON.parse(options.body) : {};
  } catch (_err) {
    parsedBody = {};
  }
  if (url.endsWith("/api/native/status")) return makeResponse(statusPayload);
  if (url.endsWith("/api/native/discover")) {
    return makeResponse({ status: "ok", provider: "ring", devices: [], cameras: catalog });
  }
  if (url.endsWith("/api/native/adopt")) {
    adoptBodies.push(parsedBody);
    return makeResponse({
      status: "adopted",
      provider: "ring",
      adopted: (parsedBody.device_ids || []).map((id) => ({ native_device_id: id })),
      cameras: [],
      restart_required: false,
      activation: { restart_required: false },
    });
  }
  return makeResponse({});
};

const { NativeDiscoveryPanel } = await import(
  pathToFileURL(`${jsDir}/components/native-discovery.js`).href
);

const panel = new NativeDiscoveryPanel({ container: mount, providers: ["ring"] });
await panel.refresh();
await panel.discover("ring");

const rows = mount.querySelectorAll(".native-device-row");
const emojiInput = (row) => row.querySelector(".native-device-emoji");

const initial = {};
const placeholders = {};
rows.forEach((row) => {
  const name = row.querySelector(".native-device-name").textContent;
  initial[name] = emojiInput(row).value;
  placeholders[name] = emojiInput(row).placeholder;
});

// Clear front-door's custom icon and give back-yard a new one, then adopt both.
rows[0].querySelector(".native-device-select").checked = true;
rows[1].querySelector(".native-device-select").checked = true;
emojiInput(rows[0]).value = "";
emojiInput(rows[1]).value = "🐶";
await panel.adopt("ring");

// Re-discover resets the rows; adopt only the untouched office row.
await panel.discover("ring");
const after = mount.querySelectorAll(".native-device-row");
after[2].querySelector(".native-device-select").checked = true;
await panel.adopt("ring");

const result = {
  initial,
  placeholders,
  clearedBody: adoptBodies[0] || {},
  untouchedBody: adoptBodies[1] || {},
};

console.log(`DOM_RESULT=${JSON.stringify(result)}`);
