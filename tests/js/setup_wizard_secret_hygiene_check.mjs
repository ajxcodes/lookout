// Secret-hygiene harness for the Setup Wizard (#204).
// Exercises the real ES modules with the shared DOM shim and a fake storage:
// drafts never persist credentials, the step-5 review is redacted, finalize
// sends a typed key but keeps a blank one, and a failure renders inline.
// Invoked as:
//   node setup_wizard_secret_hygiene_check.mjs <absolute-path-to-static/js>

import { pathToFileURL } from "node:url";
import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node setup_wizard_secret_hygiene_check.mjs <js-dir>");
  process.exit(2);
}

const SENTINEL = "HYGIENE-SENTINEL-KEY-204";
const CAMERA_USER = "camera";
const CAMERA_PASSWORD = "s3cret-pw";
const CAMERA_URL = `rtsp://${CAMERA_USER}:${CAMERA_PASSWORD}@camera.local/live`;
const REDACTED_CAMERA_URL = "rtsp://***@camera.local/live";
const FINALIZE_DETAIL = "simulated finalize failure";

// Mirrors WIZARD_SECRET_FIELD_NAMES in setup-wizard.js (TR-6 pins the source).
const SECRET_FIELD_NAMES = new Set([
  "password",
  "auth_token",
  "refresh_token",
  "api_key",
  "api_id",
  "key_id",
  "client_secret",
  "home_assistant_access_token",
  "home_assistant_token",
  "ha_access_token",
  "access_token",
  "mqtt_password",
  "user_id",
  "session_id",
  "totp_key",
]);

// Any real credential userinfo, excluding the `***` mask the draft keeps.
const REAL_URL_USERINFO = /([a-z][a-z0-9+.-]*:\/\/)(?!\*\*\*@)[^/@\s]+@/i;

function assert(condition, message) {
  if (!condition) {
    console.error(`SECRET HYGIENE CHECK FAILED: ${message}`);
    process.exit(1);
  }
}

const { documentShim } = createDom();
globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost", search: "", href: "" },
  sessionStorage: null,
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  addEventListener() {},
  document: documentShim,
};
globalThis.localStorage = globalThis.window.localStorage;

let alertCalls = 0;
globalThis.alert = () => {
  alertCalls += 1;
};

function makeStorage(seed = {}) {
  const map = new Map(Object.entries(seed));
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

function jsonResponse(payload, ok = true, status = ok ? 200 : 500) {
  const response = {
    ok,
    status,
    json: async () => payload,
    clone() {
      return response;
    },
  };
  return response;
}

const BASE_CONFIG = {
  configured: true,
  config: {
    system_name: "Hygiene Home",
    storage: {
      base_path: "/srv/lookout/data",
      database_path: "/srv/lookout/data/lookout.db",
      routine_retention_days: 7,
      critical_retention_days: 30,
    },
    cameras: [],
    residents: [],
    pets: [],
    notification_targets: [],
    cascade: { tiers: ["gemini", "offline"] },
    gemini: {
      api_key: null,
      api_url: "https://generativelanguage.googleapis.com/v1beta",
      model: "gemini-3.5-flash-lite",
    },
    opencode: { api_key: null },
    ring: { auth_token: null },
    immich: { api_key: null },
  },
  secrets: { "gemini.api_key": true },
};

function configPayloadWith(overrides) {
  return {
    ...BASE_CONFIG,
    config: { ...BASE_CONFIG.config, ...(overrides || {}) },
  };
}

let configPayload = BASE_CONFIG;
let fetchMode = "ok";
const finalizeBodies = [];
let finalizeRequestCount = 0;

globalThis.fetch = async (url, options = {}) => {
  const urlString = String(url);
  if (urlString.endsWith("/api/setup/config")) return jsonResponse(configPayload);
  if (urlString.endsWith("/api/setup/finalize")) {
    finalizeRequestCount += 1;
    finalizeBodies.push(options.body ? JSON.parse(options.body) : null);
    if (fetchMode === "error") return jsonResponse({ detail: FINALIZE_DETAIL }, false, 500);
    return jsonResponse({ status: "ok" });
  }
  if (urlString.endsWith("/api/providers")) return jsonResponse({ providers: [] });
  return jsonResponse({});
};

function walkSecretValues(node, path, out) {
  if (Array.isArray(node)) {
    node.forEach((entry, index) => walkSecretValues(entry, `${path}[${index}]`, out));
    return out;
  }
  if (node && typeof node === "object") {
    for (const [key, value] of Object.entries(node)) {
      const childPath = path ? `${path}.${key}` : key;
      if (SECRET_FIELD_NAMES.has(key)) {
        if (value !== null && value !== undefined) out.push(`${childPath}=${value}`);
        continue;
      }
      walkSecretValues(value, childPath, out);
    }
  }
  return out;
}

function secretValuesIn(node, skipPath = null) {
  const found = walkSecretValues(node, "", []);
  return skipPath === null ? found : found.filter((entry) => !entry.startsWith(`${skipPath}=`));
}

const { SetupWizard } = await import(pathToFileURL(`${jsDir}/setup-wizard.js`).href);

// ---------------------------------------------------------------------------
// 1. Typed sentinel, userinfo camera URL, legacy v1 draft purge, draft scan.
// ---------------------------------------------------------------------------

const legacyKey = "lookout.setupWizard.draft.v1.onboarding";
const storage = makeStorage({
  [legacyKey]: JSON.stringify({ version: 1, configData: { gemini: { api_key: "LEGACY-V1-SECRET" } } }),
});

const wizard = new SetupWizard({
  locationSearch: "?source=onboarding",
  storage,
  navigate: () => {},
});
await wizard.loadExistingConfig();

const legacyDraftPresent = storage.getItem(legacyKey) !== null;

wizard.currentStep = 1;
wizard.aiProviderSelect.value = "gemini";
wizard.aiProviderSelect.dispatch("change");
wizard.aiKeyInput.value = SENTINEL;
wizard.aiKeyInput.dispatch("input");
wizard.gatherStepData();
wizard.nextStep();

wizard.camIdInput.value = "front-door";
wizard.camNameInput.value = "Front Door";
wizard.camUrlInput.value = CAMERA_URL;
wizard.camTypeSelect.value = "generic";
wizard.btnAddCam.click();
wizard.nextStep();

wizard.residentNameInput.value = "Alice";
wizard.residentIdInput.value = "alice";
wizard.residentNameInput.dispatch("input");
wizard.nextStep();

wizard.notifNameInput.value = "default-target";
wizard.notifTypeSelect.value = "webhook";
wizard.notifDestInput.value = "http://homeassistant.local:8123/api/webhook/lookout_alert";
wizard.notifDestInput.dispatch("input");
wizard.nextStep();

const draftRaw = storage.getItem(wizard.progressKey);
assert(draftRaw !== null, "the wizard wrote no v2 draft");
const draft = JSON.parse(draftRaw);

const draftVersion = draft.version;
const draftContainsSentinel = draftRaw.includes(SENTINEL);
const draftContainsUrlUserinfo = REAL_URL_USERINFO.test(draftRaw);
const secretFieldsInDraft = [
  ...secretValuesIn(draft.configData),
  ...secretValuesIn(draft.formValues),
];

// ---------------------------------------------------------------------------
// 2. Step-5 review projection.
// ---------------------------------------------------------------------------

const reviewText = wizard.reviewEl ? wizard.reviewEl.textContent : "";
const reviewInnerHtmlEmpty = wizard.reviewEl ? wizard.reviewEl.innerHTML === "" : false;
const reviewTextHasSentinel = reviewText.includes(SENTINEL);
const reviewTextHasApiKeyLiteral = reviewText.includes("api_key");
const reviewTextHasConfiguredMask = reviewText.includes("hidden");
const reviewCameraUrlRedacted =
  reviewText.includes(REDACTED_CAMERA_URL) &&
  !reviewText.includes(`${CAMERA_USER}:${CAMERA_PASSWORD}@`);

// ---------------------------------------------------------------------------
// 3. Finalize carries the typed key; a blank key posts null.
// ---------------------------------------------------------------------------

fetchMode = "ok";
const typedBefore = finalizeRequestCount;
await wizard.finalize();
const typedBody = finalizeBodies[finalizeBodies.length - 1] || {};
const typedSecretInPayload = typedBody.gemini ? typedBody.gemini.api_key === SENTINEL : false;
const otherSecretValuesInPayload = secretValuesIn(typedBody, "gemini.api_key");
assert(finalizeRequestCount === typedBefore + 1, "the typed finalize never issued a request");

configPayload = BASE_CONFIG;
const blankWizard = new SetupWizard({
  locationSearch: "?source=onboarding",
  storage: makeStorage(),
  navigate: () => {},
});
await blankWizard.loadExistingConfig();
await blankWizard.finalize();
const blankBody = finalizeBodies[finalizeBodies.length - 1] || {};
const blankSecretIsNull = blankBody.gemini ? blankBody.gemini.api_key === null : false;

// ---------------------------------------------------------------------------
// 4. A draft-redacted stream URL blocks the request with an inline message.
// ---------------------------------------------------------------------------

configPayload = configPayloadWith({
  cameras: [
    {
      id: "redacted-cam",
      name: "Redacted Cam",
      stream_url: REDACTED_CAMERA_URL,
      camera_type: "generic",
    },
  ],
});
const blockedWizard = new SetupWizard({
  locationSearch: "?source=onboarding",
  storage: makeStorage(),
  navigate: () => {},
});
await blockedWizard.loadExistingConfig();
const blockedBefore = finalizeRequestCount;
await blockedWizard.finalize();
const redactedUrlRequests = finalizeRequestCount - blockedBefore;
const blockedErrorText = blockedWizard.setupError ? blockedWizard.setupError.textContent : "";
const redactedUrlBlocked =
  blockedWizard.setupError?.hidden === false && blockedErrorText.includes("Redacted Cam");

// ---------------------------------------------------------------------------
// 5. A failed finalize reports inline without a blocking dialog.
// ---------------------------------------------------------------------------

configPayload = BASE_CONFIG;
fetchMode = "error";
const alertBefore = alertCalls;
const failingWizard = new SetupWizard({
  locationSearch: "?source=onboarding",
  storage: makeStorage(),
  navigate: () => {},
});
await failingWizard.loadExistingConfig();
failingWizard.currentStep = 5;
failingWizard.updateStepView();
await failingWizard.finalize();

const inlineErrorVisible = failingWizard.setupError?.hidden === false;
const inlineErrorText = failingWizard.setupError ? failingWizard.setupError.textContent : "";
const alertCallsDuringFinalize = alertCalls - alertBefore;
const finalizeDisabledAfter = failingWizard.btnFinalize.disabled;
const finalizeLabelAfter = failingWizard.btnFinalize.textContent;
const stepAfterFailure = failingWizard.currentStep;

assert(legacyDraftPresent === false, "the legacy v1 draft survived the constructor");
assert(draftVersion === 2, `expected draft version 2, got ${draftVersion}`);
assert(draftContainsSentinel === false, "the typed API key was persisted in sessionStorage");
assert(draftContainsUrlUserinfo === false, "a URL credential was persisted in sessionStorage");
assert(secretFieldsInDraft.length === 0, `draft holds secrets: ${secretFieldsInDraft}`);
assert(reviewTextHasSentinel === false, "the review rendered the typed API key");
assert(reviewTextHasApiKeyLiteral === false, "the review rendered a raw config document");
assert(reviewTextHasConfiguredMask === true, "the review does not state that the key is hidden");
assert(reviewInnerHtmlEmpty === true, "the review was built with innerHTML");
assert(reviewCameraUrlRedacted === true, "the review did not redact the camera URL userinfo");
assert(typedSecretInPayload === true, "the typed API key was not sent to finalize");
assert(blankSecretIsNull === true, "a blank key did not post null");
assert(
  otherSecretValuesInPayload.length === 0,
  `unexpected secret values in payload: ${otherSecretValuesInPayload}`
);
assert(redactedUrlBlocked === true, "a redacted stream URL was not blocked inline");
assert(redactedUrlRequests === 0, "a redacted stream URL still issued a finalize request");
assert(alertCallsDuringFinalize === 0, "finalize used a blocking alert dialog");
assert(inlineErrorVisible === true, "the finalize error is not visible inline");
assert(inlineErrorText.includes(FINALIZE_DETAIL), "the server detail was not surfaced inline");
assert(finalizeDisabledAfter === false, "the finalize button stayed disabled");
assert(finalizeLabelAfter === "Finalize & Launch", "the finalize label was not restored");
assert(stepAfterFailure === 5, `the wizard left step 5 (got ${stepAfterFailure})`);

const result = {
  draftVersion,
  draftContainsSentinel,
  draftContainsUrlUserinfo,
  legacyDraftPresent,
  secretFieldsInDraft,
  reviewTextHasSentinel,
  reviewTextHasApiKeyLiteral,
  reviewTextHasConfiguredMask,
  reviewInnerHtmlEmpty,
  reviewCameraUrlRedacted,
  typedSecretInPayload,
  blankSecretIsNull,
  otherSecretValuesInPayload,
  redactedUrlBlocked,
  redactedUrlRequests,
  redactedUrlErrorText: blockedErrorText,
  alertCalls: alertCallsDuringFinalize,
  inlineErrorVisible,
  inlineErrorText,
  finalizeDisabledAfter,
  finalizeLabelAfter,
  stepAfterFailure,
};

console.log("DOM_RESULT=" + JSON.stringify(result));
console.log("PASS: setup wizard secret hygiene");
