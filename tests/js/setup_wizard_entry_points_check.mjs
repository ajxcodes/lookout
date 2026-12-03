// Headless entry-context harness for the Setup Wizard (#142).
// Exercises the admin, reauth, legacy, return, progress, and no-first-run
// scenarios against the real ES modules using the shared DOM shim.
// Invoked as:
//   node setup_wizard_entry_points_check.mjs <absolute-path-to-static/js> <scenario>

import { pathToFileURL } from "node:url";
import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
const scenario = process.argv[3];
if (!jsDir || !scenario) {
  console.error(
    "usage: node setup_wizard_entry_points_check.mjs <js-dir> <admin|reauth|legacy|return|progress|no-first-run>"
  );
  process.exit(2);
}

function assert(condition, message) {
  if (!condition) throw new Error(`ENTRY POINTS CHECK FAILED: ${message}`);
}

// ---------------------------------------------------------------------------
// Shared DOM, window, storage, and fetch fixtures
// ---------------------------------------------------------------------------

const { body, documentShim } = createDom();
// The shim's document-level selectors return nothing; delegate to the body so
// `.stepper-nav`, `.setup-footer`, and `.step-panel` resolve like a browser.
documentShim.querySelector = (sel) => body.querySelector(sel);
documentShim.querySelectorAll = (sel) => body.querySelectorAll(sel);

globalThis.document = documentShim;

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

const emptyStorage = makeStorage();

globalThis.window = {
  location: {
    protocol: "http:",
    host: "localhost",
    pathname: "/setup",
    search: "",
    hash: "",
    href: "/setup",
  },
  sessionStorage: emptyStorage,
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  addEventListener() {},
  document: documentShim,
};
globalThis.localStorage = globalThis.window.localStorage;

let rejectCount = 0;
process.on("unhandledRejection", () => {
  rejectCount += 1;
});

function appendElement(tag, { id, className, text, hidden, parent } = {}) {
  const el = new El(tag);
  if (id) el.id = id;
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  if (hidden !== undefined) el.hidden = hidden;
  (parent || body).appendChild(el);
  return el;
}

function buildWizardDom() {
  appendElement("h1", { id: "setup-title", className: "setup-title", text: "Lookout Setup Wizard" });
  appendElement("p", { id: "setup-subtitle", className: "setup-subtitle", text: "Setup" });
  appendElement("nav", { className: "stepper-nav" });
  for (let step = 1; step <= 5; step += 1) {
    appendElement("section", {
      id: `step-${step}`,
      className: step === 1 ? "step-panel active" : "step-panel",
    });
  }
  const panel = appendElement("section", {
    id: "auth-only-panel",
    className: "auth-only-panel",
    hidden: true,
  });
  appendElement("h2", { id: "auth-only-title", className: "panel-title", parent: panel });
  appendElement("p", { id: "auth-only-desc", className: "panel-desc", parent: panel });
  appendElement("div", { id: "auth-only-providers-list", parent: panel });
  const authFooter = appendElement("div", { className: "auth-only-footer", parent: panel });
  appendElement("button", {
    id: "btn-auth-only-close",
    className: "btn btn-primary",
    text: "Done",
    parent: authFooter,
  });
  appendElement("div", { id: "sidecar-providers-list" });
  const footer = appendElement("footer", { className: "setup-footer" });
  appendElement("button", { id: "btn-prev", text: "Previous", parent: footer });
  appendElement("button", { id: "btn-next", text: "Next Step", parent: footer });
  appendElement("button", { id: "btn-finalize", text: "Finalize & Launch", parent: footer });
}

// ---------------------------------------------------------------------------
// Provider manifests and network fixture
// ---------------------------------------------------------------------------

const providersPayload = {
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
      ],
      auth_guidance: ["Wyze requires a password set in the Wyze app."],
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
      auth_guidance: ["Ring sends a one-time verification code after your password."],
    },
  ],
};

let configPayload = { configured: false, config: {}, secrets: {} };

const calls = [];

function makeResponse(payload, ok = true) {
  return { ok, status: ok ? 200 : 500, json: async () => payload };
}

globalThis.fetch = async (url, options = {}) => {
  const urlString = String(url);
  const method = options.method || "GET";
  const requestBody = options.body ? JSON.parse(options.body) : null;
  calls.push({ url: urlString, method, body: requestBody });

  if (urlString.endsWith("/api/setup/config")) return makeResponse(configPayload);
  if (urlString.endsWith("/api/providers")) return makeResponse(providersPayload);
  if (urlString.endsWith("/api/setup/finalize")) return makeResponse({ status: "ok" });
  if (urlString.endsWith("/api/auth/wyze/rotate")) return makeResponse({ status: "authenticated" });
  const statusMatch = urlString.match(/\/api\/auth\/([^/]+)\/status$/);
  if (statusMatch) {
    return makeResponse({ provider: statusMatch[1], status: "authenticated" });
  }
  return makeResponse({});
};

function finalizeCalls() {
  return calls.filter((call) => call.url.endsWith("/api/setup/finalize")).length;
}

// ---------------------------------------------------------------------------
// Scenarios
// ---------------------------------------------------------------------------

buildWizardDom();

if (scenario === "admin") {
  const { SetupWizard } = await import(pathToFileURL(`${jsDir}/setup-wizard.js`).href);
  const locationSearch =
    "?source=admin&return=%2F%3Fopen%3Dsettings%26section%3Dintegrations";
  let closeTarget = null;
  const wizard = new SetupWizard({
    locationSearch,
    storage: makeStorage(),
    navigate: (url) => {
      closeTarget = url;
    },
  });
  await wizard.start();

  const stepper = documentShim.querySelector(".stepper-nav");
  const panel = documentShim.getElementById("auth-only-panel");
  const closeLabel = documentShim.getElementById("btn-auth-only-close").textContent;
  documentShim.getElementById("btn-auth-only-close").click();

  console.log(
    "DOM_RESULT=" +
      JSON.stringify({
        source: wizard.context.source,
        credentialsOnly: wizard.context.credentialsOnly,
        stepperHidden: stepper.hidden === true && stepper.style.display === "none",
        panelVisible: panel.hidden === false,
        mountId: wizard.providerCardsContainer ? wizard.providerCardsContainer.id : "",
        closeLabel,
        closeTarget,
        rejectCount,
        finalizeCalls: finalizeCalls(),
        notificationTargets: wizard.configData.notification_targets.length,
        adoptMode: wizard.providerAuthPanel.adoptMode,
      })
  );
} else if (scenario === "reauth") {
  const { SetupWizard } = await import(pathToFileURL(`${jsDir}/setup-wizard.js`).href);
  let returnTarget = null;
  const wizard = new SetupWizard({
    locationSearch: "?source=reauth&reauth=wyze&return=%2Fcameras%2Ffront-door%2Flive",
    storage: makeStorage(),
    navigate: (url) => {
      returnTarget = url;
    },
  });
  await wizard.start();

  const modal = documentShim.getElementById("modal-credentials");
  const modalDisplay = modal.style.display;
  const modalTitle = documentShim.getElementById("cred-title").textContent;
  const forceAuth = wizard.providerAuthPanel.forceAuth;
  const mountId = wizard.providerCardsContainer ? wizard.providerCardsContainer.id : "";
  const closeLabel = documentShim.getElementById("btn-auth-only-close").textContent;

  documentShim.getElementById("cred-email").value = "smoke@example.com";
  documentShim.getElementById("cred-password").value = "pw";
  await wizard.providerAuthPanel.submitCredentials();

  console.log(
    "DOM_RESULT=" +
      JSON.stringify({
        source: wizard.context.source,
        modalDisplay,
        modalTitle,
        forceAuth,
        mountId,
        closeLabel,
        returnTarget,
        finalizeCalls: finalizeCalls(),
      })
  );
} else if (scenario === "legacy") {
  const { SetupWizard } = await import(pathToFileURL(`${jsDir}/setup-wizard.js`).href);
  const wizard = new SetupWizard({
    locationSearch: "?reauth=ring&return=%2F",
    storage: makeStorage(),
    navigate: () => {},
  });
  await wizard.start();

  console.log(
    "DOM_RESULT=" +
      JSON.stringify({
        source: wizard.context.source,
        reauthProvider: wizard.context.reauthProvider,
        modalTitle: documentShim.getElementById("cred-title").textContent,
        finalizeCalls: finalizeCalls(),
      })
  );
} else if (scenario === "return") {
  const { sanitizeReturnPath, resolveSetupContext } = await import(
    pathToFileURL(`${jsDir}/utils/entry-context.js`).href
  );
  console.log(
    "DOM_RESULT=" +
      JSON.stringify({
        protocolRelative: sanitizeReturnPath("//evil.example/x", "/safe"),
        absolute: sanitizeReturnPath("https://evil.example/x", "/safe"),
        backslash: sanitizeReturnPath("/\\evil.example/x", "/safe"),
        relative: sanitizeReturnPath("relative/path", "/safe"),
        sameOrigin: sanitizeReturnPath("/cameras/front-door/live?x=1", "/safe"),
        unknownSource: resolveSetupContext("?source=evil").source,
        invalidProvider: resolveSetupContext("?source=reauth&reauth=../etc").reauthProvider,
      })
  );
} else if (scenario === "progress") {
  const { SetupWizard } = await import(pathToFileURL(`${jsDir}/setup-wizard.js`).href);
  const storage = makeStorage();
  const first = new SetupWizard({ locationSearch: "?source=onboarding", storage });
  first.currentStep = 3;
  first.residentNameInput.value = "Persisted Resident";
  first.residentNameInput.dispatch("input");
  first.camNameInput.value = "Persisted Camera";
  first.camNameInput.dispatch("input");
  first.saveProgress();

  const second = new SetupWizard({ locationSearch: "?source=onboarding", storage });
  await second.start();

  console.log(
    "DOM_RESULT=" +
      JSON.stringify({
        restoredStep: second.currentStep,
        residentName: second.residentNameInput.value,
        cameraName: second.camNameInput.value,
        residentCount: second.configData.residents.length,
      })
  );
} else if (scenario === "no-first-run") {
  configPayload = {
    configured: true,
    config: { system_name: "Lookout", notification_targets: [] },
    secrets: {},
  };
  const { SetupWizard } = await import(pathToFileURL(`${jsDir}/setup-wizard.js`).href);

  const adminStart = calls.length;
  const admin = new SetupWizard({
    locationSearch: "?source=admin",
    storage: makeStorage(),
    navigate: () => {},
  });
  await admin.start();
  const adminCalls = calls.slice(adminStart).filter((call) =>
    call.url.endsWith("/api/setup/finalize")
  ).length;

  const reauthStart = calls.length;
  const reauth = new SetupWizard({
    locationSearch: "?source=reauth&reauth=wyze",
    storage: makeStorage(),
    navigate: () => {},
  });
  await reauth.start();
  const reauthCalls = calls.slice(reauthStart).filter((call) =>
    call.url.endsWith("/api/setup/finalize")
  ).length;

  const onboarding = new SetupWizard({
    locationSearch: "?source=onboarding",
    storage: makeStorage(),
    navigate: () => {},
  });
  await onboarding.start();
  onboarding.currentStep = 5;
  onboarding.updateStepView();

  console.log(
    "DOM_RESULT=" +
      JSON.stringify({
        adminFinalizeCalls: adminCalls,
        reauthFinalizeCalls: reauthCalls,
        adminTargets: admin.configData.notification_targets.length,
        reauthTargets: reauth.configData.notification_targets.length,
        onboardingTargets: onboarding.configData.notification_targets.length,
      })
  );
} else {
  throw new Error(`unknown scenario: ${scenario}`);
}
