// Minimal DOM shim + SetupWizard render used by the provider-card regression test.
// Renders the shared ProviderAuthPanel cards, exercises Adopt / Rotate / credential
// submission, and re-renders to prove the cards are idempotent. Invoked as:
//   node setup_provider_cards_dom_check.mjs <absolute-path-to-static/js>

import { pathToFileURL } from "node:url";
import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node setup_provider_cards_dom_check.mjs <js-dir>");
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

// Pre-create and attach the provider-card mount point.
const providersList = new El("div");
providersList.id = "sidecar-providers-list";
body.appendChild(providersList);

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
      ],
    },
  ],
};
const statuses = {
  wyze: { status: "authenticated" },
  ring: { status: "authenticated" },
};

const calls = [];

const makeResponse = (payload) => ({
  ok: true,
  status: 200,
  json: async () => payload,
});

globalThis.fetch = async (url, options = {}) => {
  const method = options.method || "GET";
  const bodyPayload = options.body ? JSON.parse(options.body) : null;
  calls.push({ url, method, body: bodyPayload });
  if (url.endsWith("/api/providers")) return makeResponse(providers);
  const statusMatch = url.match(/\/api\/auth\/([^/]+)\/status$/);
  if (statusMatch) {
    return makeResponse({ provider: statusMatch[1], status: statuses[statusMatch[1]] || "unknown" });
  }
  if (url.endsWith("/api/auth/wyze/rotate")) return makeResponse({ status: "authenticated" });
  return makeResponse({});
};

const { SetupWizard } = await import(pathToFileURL(`${jsDir}/setup-wizard.js`).href);

const wizard = new SetupWizard();
await wizard.checkSidecars();

const container = documentShim.getElementById("sidecar-providers-list");

function snapshot() {
  const cards = container.querySelectorAll(".provider-auth-card");
  const ids = container._walk().map((el) => el.id).filter(Boolean);
  const duplicateIds = ids.filter((id, idx) => ids.indexOf(id) !== idx);
  return {
    cardCount: cards.length,
    cards: cards.map((card) => ({
      id: card.id,
      buttons: card.querySelectorAll("button").map((b) => b.textContent),
      buttonIds: card.querySelectorAll("button").map((b) => b.id),
    })),
    duplicateIds: [...new Set(duplicateIds)],
  };
}

const before = snapshot();

// Rotate must open the credential modal in forced mode.
documentShim.getElementById("btn-rotate-wyze").dispatch("click");
const rotate = {
  display: documentShim.getElementById("modal-credentials").style.display,
  title: documentShim.getElementById("cred-title").textContent,
  force: wizard.providerAuthPanel.forceAuth,
};

// Adopt must prefill from the manifest, then click Add to List.
let adopted = false;
wizard.btnAddCam = {
  click() {
    adopted = true;
  },
};
documentShim.getElementById("btn-adopt-wyze").dispatch("click");
const adopt = {
  url: documentShim.getElementById("cam-url").value,
  cameraId: documentShim.getElementById("cam-id").value,
  cameraName: documentShim.getElementById("cam-name").value,
  adopted,
};

// Submit the forced rotate credentials and capture the request.
documentShim.getElementById("cred-email").value = "smoke@example.com";
documentShim.getElementById("cred-password").value = "pw";
documentShim.getElementById("cred-api-id").value = "smoke-key-id";
documentShim.getElementById("cred-api-key").value = "smoke-api-key";
await wizard.providerAuthPanel.submitCredentials();
const rotateRequest = calls.find((c) => c.url.endsWith("/api/auth/wyze/rotate"));

// Re-render: the cards must not duplicate.
await wizard.checkSidecars();
const after = snapshot();

const result = { before, adopt, rotate, rotateRequest, after };
console.log("DOM_RESULT=" + JSON.stringify(result));
