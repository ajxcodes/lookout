// Headless harness for the Settings version display (issue #267).
// Builds the real SettingsModal against a shim modal that carries the two
// version surfaces, then drives open() with four mocked health outcomes and
// renders the observed text/state as DOM_RESULT=<json>. Invoked as:
//   node settings_version_dom_check.mjs <js-dir>

import { pathToFileURL } from "node:url";
import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node settings_version_dom_check.mjs <js-dir>");
  process.exit(2);
}

const { body, documentShim } = createDom();

globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost", search: "", href: "", pathname: "/" },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  addEventListener() {},
  document: documentShim,
};
globalThis.localStorage = globalThis.window.localStorage;

const { SettingsModal } = await import(
  pathToFileURL(`${jsDir}/components/settings-modal.js`).href
);

function buildModal() {
  const modal = new El("div");
  modal.id = "settings-modal";

  const nav = new El("nav");
  nav.className = "settings-nav";
  modal.appendChild(nav);

  const label = new El("span");
  label.className = "settings-version";
  label.id = "settings-version";
  label.dataset.versionState = "unknown";
  label.textContent = "Version unknown";
  modal.appendChild(label);

  const value = new El("span");
  value.className = "settings-version-value";
  value.id = "settings-version-value";
  value.dataset.versionState = "unknown";
  value.textContent = "unknown";
  modal.appendChild(value);

  const panel = new El("section");
  panel.className = "settings-section settings-panel";
  panel.id = "section-appearance";
  panel.dataset.settingsPanel = "appearance";
  modal.appendChild(panel);

  body.appendChild(modal);
  return { modal, label, value };
}

function snapshot(fixture, calls) {
  return {
    label: fixture.label.textContent,
    value: fixture.value.textContent,
    labelState: fixture.label.dataset.versionState,
    valueState: fixture.value.dataset.versionState,
    fetchCalls: [...calls],
  };
}

async function runScenario(fetchImpl) {
  const fixture = buildModal();
  const calls = [];
  const modal = new SettingsModal({
    modalBackdrop: fixture.modal,
    fetchImpl: async (path) => {
      calls.push(path);
      return fetchImpl(path);
    },
  });
  await modal.open();
  // loadVersion() is fire-and-forget: drain the mocked promise chain.
  for (let i = 0; i < 5; i += 1) {
    await new Promise((resolve) => setImmediate(resolve));
  }
  return snapshot(fixture, calls);
}

const known = await runScenario(async () => ({
  ok: true,
  status: 200,
  json: async () => ({ status: "ok", version: "9.9.9" }),
}));

const unhealthy = await runScenario(async () => ({
  ok: false,
  status: 503,
  json: async () => ({ status: "unhealthy", version: "9.9.9" }),
}));

const omitted = await runScenario(async () => ({
  ok: true,
  status: 200,
  json: async () => ({ status: "ok" }),
}));

const nonstring = await runScenario(async () => ({
  ok: true,
  status: 200,
  json: async () => ({ status: "ok", version: 999 }),
}));

const unavailable = await runScenario(async () => {
  throw new Error("health offline");
});

console.log(
  "DOM_RESULT=" + JSON.stringify({ known, unhealthy, omitted, nonstring, unavailable })
);
