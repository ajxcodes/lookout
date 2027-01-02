// Headless DOM harness for issue #345: zone editor CRUD contract and
// quiet-hours render/collect round-trips. No third-party dependencies.
import path from "node:path";
import { pathToFileURL } from "node:url";

import { createDom } from "./dom_shim.mjs";

const staticJsDir = path.resolve(process.argv[2] || "src/lookout/adapters/web/static/js");
const { body, documentShim } = createDom();
globalThis.document = documentShim;
globalThis.window = globalThis.window || { location: { protocol: "http:", host: "localhost" } };
void body;

const zoneModule = await import(
  pathToFileURL(path.join(staticJsDir, "components/zone-editor.js")).href
);
const quietModule = await import(
  pathToFileURL(path.join(staticJsDir, "utils/quiet-hours.js")).href
);

const {
  ZoneEditor,
  normalizePolygonPoint,
  pointInPolygon,
  polygonPointsAttr,
} = zoneModule;
const { renderQuietWindows, collectQuietWindows, appendQuietWindow } = quietModule;

function assert(condition, message) {
  if (!condition) throw new Error(`ASSERTION FAILED: ${message}`);
}

// --- pure polygon helpers ---
const clamped = normalizePolygonPoint([-1.5, 2.25]);
assert(clamped[0] === 0 && clamped[1] === 1, "normalizePolygonPoint clamps to [0,1]");
const fromObject = normalizePolygonPoint({ x: 0.4, y: 0.6 });
assert(fromObject[0] === 0.4 && fromObject[1] === 0.6, "normalizePolygonPoint accepts {x,y}");
const square = [[0, 0], [1, 0], [1, 1], [0, 1]];
assert(pointInPolygon(0.25, 0.25, square) === true, "pointInPolygon detects an inside point");
assert(pointInPolygon(1.5, 0.5, square) === false, "pointInPolygon rejects an outside point");
assert(
  polygonPointsAttr(square) === "0.00,0.00 100.00,0.00 100.00,100.00 0.00,100.00",
  "polygonPointsAttr scales normalized points into the 0..100 viewBox"
);

// --- ZoneEditor CRUD through injected fetchImpl ---
const zones = [];
const calls = [];
let nextStatus = 200;

function response(status, payload) {
  nextStatus = 200;
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() {
      return payload;
    },
  };
}

const fetchImpl = async (url, options = {}) => {
  const method = (options.method || "GET").toUpperCase();
  const bodyPayload = options.body ? JSON.parse(options.body) : null;
  calls.push({ url, method, body: bodyPayload });
  if (method === "GET") {
    return response(nextStatus, { zones: zones.map((zone) => ({ ...zone })) });
  }
  if (method === "POST") {
    zones.push({ ...bodyPayload });
    return response(nextStatus, { status: "ok", zone: { ...bodyPayload } });
  }
  if (method === "PUT") {
    const id = decodeURIComponent(url.split("/").pop());
    const index = zones.findIndex((zone) => zone.id === id);
    if (index < 0) return response(404, { detail: "not found" });
    zones[index] = { ...bodyPayload };
    return response(nextStatus, { status: "ok", zone: { ...bodyPayload } });
  }
  if (method === "DELETE") {
    const id = decodeURIComponent(url.split("/").pop());
    const index = zones.findIndex((zone) => zone.id === id);
    if (index < 0) return response(404, { detail: "not found" });
    zones.splice(index, 1);
    return response(nextStatus, { status: "deleted", id });
  }
  return response(405, {});
};

const container = document.createElement("div");
const editor = new ZoneEditor(container, {
  cameraId: "cam1",
  cameraName: "Cam 1",
  fetchImpl,
});
const snapshot = container.querySelector(".zone-editor-snapshot");
assert(
  snapshot && String(snapshot.getAttribute("src")).includes("/api/cameras/cam1/snapshot"),
  "ZoneEditor renders the camera snapshot URL"
);
const overlayStage = container.querySelector(".zone-editor-stage");
const overlaySvg = container.querySelector(".zone-editor-svg");
assert(overlaySvg !== null, "ZoneEditor renders an SVG overlay");
assert(
  overlayStage && overlayStage.querySelector(".zone-editor-snapshot") === snapshot &&
    overlayStage.querySelector(".zone-editor-svg") === overlaySvg,
  "snapshot and SVG overlay share the positioned stage"
);
assert(
  overlaySvg.getAttribute("preserveAspectRatio") !== "none",
  "overlay maps geometry without preserveAspectRatio=none distortion"
);

editor.nameInput.value = "Street";
editor.idInput.value = "street";
editor.modeSelect.value = "exclude";
editor.categoriesInput.value = "vehicle, animal";
editor.setDraftPolygon([[0.5, 0], [1, 0], [1, 1], [0.5, 1]]);
assert(editor.finishPolygon() === true, "finishPolygon closes a polygon with 3+ points");

assert((await editor.save()) === true, "ZoneEditor POSTs a new zone");
const postCall = calls.find((call) => call.method === "POST");
assert(postCall && postCall.url.includes("api/zones"), "create uses POST api/zones");
assert(postCall.body.id === "street" && postCall.body.mode === "exclude", "POST payload keeps fields");
assert(
  JSON.stringify(postCall.body.ignore_categories) === JSON.stringify(["vehicle", "animal"]),
  "POST payload parses comma-separated ignore_categories"
);
assert(postCall.body.polygon.length === 4, "POST payload keeps normalized polygon points");
assert(
  calls.some((call) => call.method === "GET"),
  "save re-fetches the zone list after create"
);
let items = container.querySelectorAll(".zone-editor-list-item");
assert(items.length === 1 && items[0].textContent.includes("Street"), "zone list re-renders after create");

// Edit existing zone (PUT)
editor.selectZone(zones[0]);
editor.nameInput.value = "Street Front";
editor.setDraftPolygon([[0.5, 0], [1, 0], [1, 1], [0.5, 1]]);
assert((await editor.save()) === true, "ZoneEditor PUTs an existing zone");
const putCall = calls.find((call) => call.method === "PUT");
assert(putCall && putCall.url.includes("api/zones/street"), "update uses PUT api/zones/{id}");
assert(putCall.body.name === "Street Front", "PUT payload updates name");
items = container.querySelectorAll(".zone-editor-list-item");
assert(items.length === 1 && items[0].textContent.includes("Street Front"), "zone list re-renders after update");

// Delete selected zone (DELETE)
editor.selectZone(zones[0]);
assert((await editor.deleteSelected()) === true, "ZoneEditor DELETEs the selected zone");
const deleteCall = calls.find((call) => call.method === "DELETE");
assert(deleteCall && deleteCall.url.includes("api/zones/street"), "delete uses DELETE api/zones/{id}");
items = container.querySelectorAll(".zone-editor-list-item");
assert(items.length === 0, "zone list re-renders empty after delete");

// Click-to-normalized coordinates are derived from the overlay rect.
editor.clearPolygon();
editor.svg.getBoundingClientRect = () => ({ left: 100, top: 50, width: 400, height: 200 });
editor.svg.dispatch("click", { clientX: 300, clientY: 150 });
assert(
  editor.draft.length === 1 &&
    Math.abs(editor.draft[0][0] - 0.5) < 1e-9 &&
    Math.abs(editor.draft[0][1] - 0.5) < 1e-9,
  "click coordinates map from the overlay rect into normalized image coordinates"
);

// Zones are scoped to the editor's camera.
zones.push(
  {
    id: "cam1-extra",
    name: "Cam 1 Extra",
    camera_id: "cam1",
    polygon: square,
    mode: "include",
    ignore_categories: [],
  },
  {
    id: "cam2-zone",
    name: "Cam 2 Zone",
    camera_id: "cam2",
    polygon: square,
    mode: "exclude",
    ignore_categories: [],
  }
);
const otherContainer = document.createElement("div");
const otherEditor = new ZoneEditor(otherContainer, {
  cameraId: "cam2",
  cameraName: "Cam 2",
  fetchImpl,
});
await otherEditor.loadZones();
assert(
  otherEditor.zones.length === 1 && otherEditor.zones[0].id === "cam2-zone",
  "loadZones filters zones to the editor camera"
);
assert(
  otherContainer.querySelectorAll(".zone-editor-list-item").length === 1,
  "zone list only shows zones for the editor camera"
);
otherEditor.selectZone(zones[0]);
assert(otherEditor.selectedId === null, "selectZone refuses another camera's zone");
const seededEditor = new ZoneEditor(document.createElement("div"), {
  cameraId: "cam1",
  zones,
  fetchImpl,
});
assert(
  seededEditor.zones.length === 1 && seededEditor.zones[0].id === "cam1-extra",
  "constructor scopes seeded zones to the editor camera"
);
console.log("PASS: zone editor DOM harness");

// --- quiet-hours DOM helpers ---
const quietContainer = document.createElement("div");
renderQuietWindows(quietContainer, [
  { start: "12:00", end: "13:00", days: [0, 2] },
  { start: "22:00", end: "06:00", days: [4] },
]);
assert(
  quietContainer.querySelectorAll(".quiet-window-row").length === 2,
  "renderQuietWindows renders every window row"
);
let collected = collectQuietWindows(quietContainer);
assert(
  JSON.stringify(collected) ===
    JSON.stringify([
      { start: "12:00", end: "13:00", days: [0, 2] },
      { start: "22:00", end: "06:00", days: [4] },
    ]),
  "collectQuietWindows round-trips multiple windows and weekday selections"
);

appendQuietWindow(quietContainer, {});
collected = collectQuietWindows(quietContainer);
assert(collected.length === 2, "collectQuietWindows skips entirely blank rows");

appendQuietWindow(quietContainer, { start: "08:00", end: "", days: [] });
let rejected = false;
try {
  collectQuietWindows(quietContainer);
} catch (error) {
  rejected = true;
}
assert(rejected, "collectQuietWindows rejects a half-filled row");
console.log("PASS: quiet-hours round trip");
