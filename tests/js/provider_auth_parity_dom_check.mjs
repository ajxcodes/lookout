// Both-surfaces parity harness for the shared ProviderAuthPanel.
// Instantiates the real SetupWizard and SettingsModal, snapshots their provider
// cards/actions/status text, then exercises Authenticate (+2FA resend/verify),
// Rotate, Log out, Test, and Adopt on both surfaces. Invoked as:
//   node provider_auth_parity_dom_check.mjs <absolute-path-to-static/js>

import { pathToFileURL } from "node:url";
import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node provider_auth_parity_dom_check.mjs <js-dir>");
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

const providers = {
  providers: [
    {
      id: "wyze",
      display_name: "Wyze Cam Bridge",
      description: "Native Wyze Cloud + embedded go2rtc",
      default_stream_url: "rtsp://localhost:8554/wyze_cam",
      default_camera_name: "Wyze Cam Bridge",
      auth_fields: [
        { key: "email", label: "Email", type: "email", required: true },
        { key: "password", label: "Password", type: "password", required: true },
        { key: "key_id", label: "Wyze Developer API Key ID", type: "text", required: true },
        { key: "api_key", label: "Wyze Developer API Key", type: "password", required: true },
      ],
      auth_guidance: [
        "Wyze requires the Developer API Key ID and API Key from the Wyze Developer Console; login fails without them.",
        "If your Wyze account uses SSO, set a Wyze password in the Wyze app first.",
      ],
    },
    {
      id: "ring",
      display_name: "Ring Video Doorbell",
      description: "Native Ring Cloud + embedded go2rtc",
      default_stream_url: "ring://doorbell_1",
      default_camera_name: "Ring Doorbell",
      auth_fields: [
        { key: "email", label: "Email", type: "email", required: true },
        { key: "password", label: "Password", type: "password", required: true },
      ],
      auth_guidance: [
        "Ring sends a one-time verification code by SMS or email after your password.",
        "Enter that one-time code in the 2FA dialog; it is not your Ring password.",
      ],
    },
  ],
};

const statuses = {
  wyze: "authenticated",
  ring: "pre_authenticated",
};

const SECRET_EMAIL = "parity-secret@example.com";
const SECRET_PASSWORD = "parity-secret-password";
const SECRET_API_ID = "parity-secret-key-id";
const SECRET_API_KEY = "parity-secret-api-key";
const SECRET_CODE = "987654";
const secretValues = [SECRET_EMAIL, SECRET_PASSWORD, SECRET_API_ID, SECRET_API_KEY, SECRET_CODE];

const calls = [];
let currentSurface = "setup";

const consoleCalls = [];
const originalWarn = console.warn;
const originalError = console.error;
console.warn = (...args) => consoleCalls.push(args.map(String).join(" "));
console.error = (...args) => consoleCalls.push(args.map(String).join(" "));

const makeResponse = (payload) => ({
  ok: true,
  status: 200,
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
  calls.push({ surface: currentSurface, url, method, body: parsedBody });

  if (url.endsWith("/api/providers")) return makeResponse(providers);

  const statusMatch = url.match(/\/api\/auth\/([^/]+)\/status$/);
  if (statusMatch) {
    return makeResponse({ provider: statusMatch[1], status: statuses[statusMatch[1]] || "unknown" });
  }
  if (/\/api\/auth\/[^/]+\/login$/.test(url)) {
    return makeResponse({
      status: "2fa_required",
      session_id: "parity-session",
      message: "Enter the one-time code from your email, text message, or authenticator app.",
    });
  }
  if (/\/api\/auth\/[^/]+\/rotate$/.test(url)) return makeResponse({ status: "authenticated" });
  if (/\/api\/auth\/[^/]+\/verify$/.test(url)) return makeResponse({ status: "authenticated" });
  if (/\/api\/auth\/[^/]+\/resend$/.test(url)) {
    return makeResponse({ status: "2fa_required", message: "A new code was sent." });
  }
  if (/\/api\/auth\/[^/]+\/logout$/.test(url)) return makeResponse({ status: "logged_out" });
  if (/\/api\/auth\/[^/]+\/test-connection$/.test(url)) {
    return makeResponse({ reachable: true, provider: "wyze", message: "Validated test endpoint" });
  }
  if (url.endsWith("/api/auth/adopt")) {
    return makeResponse({ status: "adopted", camera: { id: "wyze-camera" } });
  }
  return makeResponse({});
};

const { SetupWizard } = await import(pathToFileURL(`${jsDir}/setup-wizard.js`).href);
const { SettingsModal } = await import(
  pathToFileURL(`${jsDir}/components/settings-modal.js`).href
);
const { PROVIDER_AUTH_ACTIONS, providerStatusLabel } = await import(
  pathToFileURL(`${jsDir}/components/provider-auth-card.js`).href
);

function snapshot(container) {
  const cards = container.querySelectorAll(".provider-auth-card");
  const actions = cards.length ? cards[0].querySelectorAll("button").map((b) => b.textContent) : [];
  const statusesById = {};
  const guidance = {};
  const cardData = cards.map((card) => {
    const id = card.id.replace("card-provider-", "");
    const badge = card.querySelector(".provider-auth-badge");
    statusesById[id] = badge ? badge.textContent : null;
    guidance[id] = card.querySelectorAll(".provider-auth-guidance").map((el) => el.textContent);
    return {
      id: card.id,
      buttons: card.querySelectorAll("button").map((b) => b.textContent),
      buttonIds: card.querySelectorAll("button").map((b) => b.id),
      status: statusesById[id],
      guidance: guidance[id],
    };
  });
  return { actions, cards: cardData, statuses: statusesById, guidance };
}

async function exercisePanel(panel) {
  await panel.startAuth("wyze", false);
  documentShim.getElementById("cred-email").value = SECRET_EMAIL;
  documentShim.getElementById("cred-password").value = SECRET_PASSWORD;
  documentShim.getElementById("cred-api-id").value = SECRET_API_ID;
  documentShim.getElementById("cred-api-key").value = SECRET_API_KEY;
  await panel.submitCredentials();

  await panel.resend2fa();
  documentShim.getElementById("code-2fa").value = SECRET_CODE;
  await panel.submit2fa();

  await panel.startAuth("wyze", true);
  documentShim.getElementById("cred-email").value = SECRET_EMAIL;
  documentShim.getElementById("cred-password").value = SECRET_PASSWORD;
  documentShim.getElementById("cred-api-id").value = SECRET_API_ID;
  documentShim.getElementById("cred-api-key").value = SECRET_API_KEY;
  await panel.submitCredentials();

  await panel.logoutProvider("wyze");
  await panel.testProvider("wyze");

  const adopt = documentShim.getElementById("btn-adopt-wyze");
  if (adopt) adopt.dispatch("click");
  // _handleAdopt may be async; allow its fetch/refresh to settle.
  await new Promise((resolve) => setImmediate(resolve));
}

// --- Setup Wizard surface ---------------------------------------------------
currentSurface = "setup";
const setupMount = new El("div");
setupMount.id = "sidecar-providers-list";
body.appendChild(setupMount);

const wizard = new SetupWizard();
// The shim cannot parse innerHTML, so the camera-list append is stubbed; the
// Adopt contract under test is the manifest prefill, not the list renderer.
wizard.btnAddCam = { click() {} };
await wizard.checkSidecars();
const setup = snapshot(setupMount);
await exercisePanel(wizard.providerAuthPanel);

const setupCalls = calls.filter((c) => c.surface === "setup");
wizard.providerAuthPanel.destroy();

// --- System Administration surface -----------------------------------------
currentSurface = "admin";
const settingsRoot = new El("div");
settingsRoot.id = "settings-modal-backdrop";
const adminMount = new El("div");
adminMount.id = "sidecar-integrations-list";
settingsRoot.appendChild(adminMount);
body.appendChild(settingsRoot);

const settingsModal = new SettingsModal({
  modalBackdrop: settingsRoot,
  onClose: () => {},
});
await settingsModal.loadIntegrations();
const admin = snapshot(adminMount);
await exercisePanel(settingsModal.providerAuthPanel);

const adminCalls = calls.filter((c) => c.surface === "admin");

// --- Secret / credential hygiene -------------------------------------------
function domStrings(root) {
  const out = [];
  const walk = (el) => {
    out.push(el.textContent || "");
    for (const [key, value] of Object.entries(el)) {
      if (["value", "children", "parentNode", "listeners", "ownerDocument"].includes(key)) continue;
      if (typeof value === "string") out.push(value);
    }
    for (const child of el.children || []) walk(child);
  };
  walk(root);
  return out.join("\n");
}

function inputValue(id) {
  const el = documentShim.getElementById(id);
  return el && el.value !== undefined ? el.value : "";
}

const renderedText = domStrings(body);
const loggedText = consoleCalls.join("\n");
const clearedIds = ["cred-email", "cred-password", "cred-api-id", "cred-api-key", "code-2fa"];
const secrets = {
  rendered: secretValues.some((value) => renderedText.includes(value)),
  logged: secretValues.some((value) => loggedText.includes(value)),
  cleared: clearedIds.every((id) => inputValue(id) === ""),
};

const statusLabels = {};
for (const key of [
  "pre_authenticated",
  "authenticated",
  "connected",
  "2fa_required",
  "logged_out",
  "error",
  "disconnected",
  "unknown",
]) {
  statusLabels[key] = providerStatusLabel(key);
}

const guidance = {
  wyze: setup.guidance.wyze || [],
  ring: setup.guidance.ring || [],
};

const result = {
  setup,
  admin,
  calls: { setup: setupCalls, admin: adminCalls },
  statusLabels,
  guidance,
  actions: PROVIDER_AUTH_ACTIONS,
  secrets,
};

console.warn = originalWarn;
console.error = originalError;
console.log("DOM_RESULT=" + JSON.stringify(result));
