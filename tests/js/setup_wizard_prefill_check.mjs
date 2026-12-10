// Minimal DOM shim + SetupWizard prefill check (#144).
// Loads a sanitised /api/setup/config payload, verifies the wizard fills its
// controls, never captures a secret value, and only gathers edited fields.
// Invoked as:
//   node setup_wizard_prefill_check.mjs <absolute-path-to-static/js>

import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node setup_wizard_prefill_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();

function makeStorage() {
  const map = new Map();
  return {
    getItem: (key) => (map.has(key) ? map.get(key) : null),
    setItem: (key, value) => {
      map.set(key, String(value));
    },
    removeItem: (key) => {
      map.delete(key);
    },
  };
}

globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost", search: "", href: "" },
  sessionStorage: makeStorage(),
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  addEventListener() {},
  document: documentShim,
};
globalThis.localStorage = globalThis.window.localStorage;

const SECRET_LITERAL = "GEMINI-KEY-144";

const prefillPayload = {
  configured: true,
  config: {
    system_name: "Home Lookout",
    cameras: [
      {
        id: "front-door",
        name: "Front Door",
        stream_url: "rtsp://camera/front",
        location: "Porch",
      },
      {
        id: "back-yard",
        name: "Back Yard",
        stream_url: "rtsp://camera/back",
      },
    ],
    residents: [
      { id: "alice", name: "Alice Smith", notification_targets: ["default-target"] },
    ],
    pets: [{ id: "mochi", name: "Mochi", species: "dog" }],
    notification_targets: [
      {
        name: "default-target",
        target_type: "webhook",
        destination: "http://localhost:8080/webhook",
        min_threat_level: 1,
        enabled: true,
      },
    ],
    cascade: { tiers: ["gemini", "offline"] },
    gemini: {
      api_key: null,
      api_url: "https://generativelanguage.googleapis.com/v1beta",
      model: "gemini-3.5-flash-lite",
    },
    providers: {},
  },
  secrets: { "gemini.api_key": true },
  providers: { wyze: { configured: true, logged_out: false } },
};

globalThis.fetch = async (url) => {
  if (String(url).endsWith("/api/setup/config")) {
    return { ok: true, status: 200, json: async () => prefillPayload };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

function assert(condition, message) {
  if (!condition) {
    console.error(`PREFILL CHECK FAILED: ${message}`);
    process.exit(1);
  }
}

const { SetupWizard } = await import(pathToFileURL(`${jsDir}/setup-wizard.js`).href);

const wizard = new SetupWizard();
await wizard.loadExistingConfig();

const cameraRows = wizard.cameraListEl ? wizard.cameraListEl.children.length : 0;
const aiProvider = wizard.aiProviderSelect ? wizard.aiProviderSelect.value : "";
const aiHost = wizard.aiHostInput ? wizard.aiHostInput.value : "";
const aiKeyValue = wizard.aiKeyInput ? wizard.aiKeyInput.value : "";
const aiKeyStatus = wizard.aiKeyStatus ? wizard.aiKeyStatus.textContent : "";
const aiModel = wizard.aiModelInput ? wizard.aiModelInput.value : "";
const residentName = wizard.residentNameInput ? wizard.residentNameInput.value : "";
const petName = wizard.petNameInput ? wizard.petNameInput.value : "";
const notificationName = wizard.notifNameInput ? wizard.notifNameInput.value : "";
const notificationDest = wizard.notifDestInput ? wizard.notifDestInput.value : "";
const geminiKeyInPayload = wizard.configData.gemini ? wizard.configData.gemini.api_key : undefined;
const secretLeak = JSON.stringify(wizard.configData).includes(SECRET_LITERAL);

// Gathering without edits must not append or replace anything.
wizard.currentStep = 1;
wizard.gatherStepData();
wizard.currentStep = 3;
wizard.gatherStepData();
wizard.currentStep = 4;
wizard.gatherStepData();
const residentCount = wizard.configData.residents.length;
const petCount = wizard.configData.pets.length;
const notificationCount = wizard.configData.notification_targets.length;

// Editing the key marks it dirty and gathers the replacement.
wizard.currentStep = 1;
wizard.aiKeyInput.value = "NEW-GEMINI-KEY-144";
wizard.aiKeyInput.dispatch("input");
wizard.gatherStepData();
const editedKey = wizard.pendingSecrets["gemini.api_key"];
const geminiKeyAfterEdit = wizard.configData.gemini ? wizard.configData.gemini.api_key : undefined;
const draftRaw = globalThis.window.sessionStorage.getItem(wizard.progressKey);
const draftLeaksEditedKey = draftRaw === null || draftRaw.includes("NEW-GEMINI-KEY-144");

assert(cameraRows === 2, `expected 2 prefilled camera rows, got ${cameraRows}`);
assert(aiProvider === "gemini", `expected gemini provider, got ${aiProvider}`);
assert(aiHost.endsWith("/v1beta"), `expected gemini host, got ${aiHost}`);
assert(aiModel === "gemini-3.5-flash-lite", `expected gemini model, got ${aiModel}`);
assert(aiKeyValue === "", "ai-key must never be prefilled with a secret");
assert(aiKeyStatus.startsWith("Configured"), `expected configured status, got ${aiKeyStatus}`);
assert(geminiKeyInPayload === null, "gemini api_key must stay null after prefill");
assert(secretLeak === false, "a secret literal leaked into configData");
assert(residentName === "Alice Smith", `expected resident name, got ${residentName}`);
assert(petName === "Mochi", `expected pet name, got ${petName}`);
assert(
  notificationName === "default-target",
  `expected notification target, got ${notificationName}`
);
assert(notificationDest === "http://localhost:8080/webhook", "notification dest not prefilled");
assert(residentCount === 1, `resident count changed to ${residentCount}`);
assert(petCount === 1, `pet count changed to ${petCount}`);
assert(notificationCount === 1, `notification count changed to ${notificationCount}`);
assert(editedKey === "NEW-GEMINI-KEY-144", `edited key not gathered: ${editedKey}`);
assert(
  geminiKeyAfterEdit === null,
  `configData.gemini.api_key must stay null after the edit, got ${geminiKeyAfterEdit}`
);
assert(draftLeaksEditedKey === false, "the serialised draft leaked the typed API key");

const result = {
  cameraRows,
  aiProvider,
  aiHost,
  aiKeyValue,
  aiKeyStatus,
  aiModel,
  residentName,
  petName,
  notificationName,
  notificationDest,
  geminiKeyInPayload: geminiKeyInPayload === undefined ? null : geminiKeyInPayload,
  secretLeak,
  residentCount,
  petCount,
  notificationCount,
  editedKey,
  geminiKeyAfterEdit: geminiKeyAfterEdit === undefined ? null : geminiKeyAfterEdit,
  draftLeaksEditedKey,
};

console.log("DOM_RESULT=" + JSON.stringify(result));
