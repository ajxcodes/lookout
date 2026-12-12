// Headless harness for the settings tablist/panel IA (issue #208).
// Builds the real SettingsModal against a shim modal containing the twelve tabs
// and panels, then proves openSection loads only the requested section and tab
// activation toggles panels and lazily loads once. Invoked as:
//   node settings_sections_dom_check.mjs <js-dir>

import { pathToFileURL } from "node:url";
import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node settings_sections_dom_check.mjs <js-dir>");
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

const SECTIONS = [
  ["appearance", "section-appearance"],
  ["ai-runtime", "section-ai"],
  ["audio", "section-audio"],
  ["focus-view", "section-focus"],
  ["entity-catalog", "section-catalog"],
  ["face-gallery", "section-faces"],
  ["home-assistant", "section-ha"],
  ["camera-management", "section-cameras"],
  ["integrations", "section-integrations"],
  ["storage", "section-storage"],
  ["hardware", "section-hardware"],
  ["reset", "section-reset"],
];

const { SettingsModal } = await import(
  pathToFileURL(`${jsDir}/components/settings-modal.js`).href
);

function buildModal() {
  const modal = new El("div");
  modal.id = "settings-modal";

  const nav = new El("nav");
  nav.className = "settings-nav";
  modal.appendChild(nav);

  const tabs = {};
  const panels = {};
  for (const [key, panelId] of SECTIONS) {
    const tab = new El("a");
    tab.className = "btn btn-sm settings-tab";
    tab.id = `tab-${key}`;
    tab.href = `#${panelId}`;
    tab.dataset.settingsTab = key;
    tab.setAttribute("aria-selected", key === "appearance" ? "true" : "false");
    tab.setAttribute("tabindex", key === "appearance" ? "0" : "-1");
    nav.appendChild(tab);
    tabs[key] = tab;

    const panel = new El("section");
    panel.className = "settings-section settings-panel";
    panel.id = panelId;
    panel.dataset.settingsPanel = key;
    panel.hidden = key !== "appearance";
    modal.appendChild(panel);
    panels[key] = panel;
  }

  body.appendChild(modal);
  return { modal, tabs, panels };
}

function visiblePanels(panels) {
  return Object.entries(panels)
    .filter(([, panel]) => !panel.hidden)
    .map(([key]) => key);
}

function instrument(modal) {
  const calls = [];
  for (const key of Object.keys(modal.sectionLoaders)) {
    modal.sectionLoaders[key] = async () => {
      calls.push(key);
    };
  }
  return calls;
}

// --- openSection loads only the requested section -------------------------
const first = buildModal();
const firstModal = new SettingsModal({ modalBackdrop: first.modal });
const firstCalls = instrument(firstModal);
await firstModal.openSection("integrations");

const openSectionResult = {
  calls: firstCalls,
  selected: first.tabs.integrations.getAttribute("aria-selected"),
  appearanceSelected: first.tabs.appearance.getAttribute("aria-selected"),
  visible: visiblePanels(first.panels),
  active: firstModal.activeSection,
};

// --- tab activation toggles panels and loads exactly once -----------------
const second = buildModal();
const secondModal = new SettingsModal({ modalBackdrop: second.modal });
const secondCalls = instrument(secondModal);

let releaseStorage = null;
let storageLoads = 0;
secondModal.sectionLoaders.storage = () => {
  storageLoads += 1;
  secondCalls.push("storage");
  return new Promise((resolve) => {
    releaseStorage = resolve;
  });
};

const activation = secondModal.activateSection("storage");
const statusEl = second.panels.storage.querySelector(".settings-panel-status");
const inFlight = {
  statusText: statusEl ? statusEl.textContent : "",
  statusVisible: statusEl ? !statusEl.hidden : false,
  appearanceHidden: Boolean(second.panels.appearance.hidden),
  storageHidden: Boolean(second.panels.storage.hidden),
  selected: second.tabs.storage.getAttribute("aria-selected"),
  appearanceSelected: second.tabs.appearance.getAttribute("aria-selected"),
  visible: visiblePanels(second.panels),
};
releaseStorage();
await activation;

await secondModal.activateSection("storage");
const settled = {
  storageLoads,
  statusText: statusEl ? statusEl.textContent : "",
  visible: visiblePanels(second.panels),
  calls: [...secondCalls],
};

// --- keyboard navigation moves to the next tab ----------------------------
const keydown = { key: "ArrowRight", preventDefault() {} };
second.tabs.storage.focus();
secondModal.activeSection = "storage";
secondModal._handleTabKeydown(keydown);
await new Promise((resolve) => setImmediate(resolve));
const keyboard = {
  active: secondModal.activeSection,
  selected: second.tabs.hardware.getAttribute("aria-selected"),
};

console.log(
  "DOM_RESULT=" +
    JSON.stringify({ openSection: openSectionResult, inFlight, settled, keyboard })
);
