// Headless harness for state-aware provider card actions (issue #208).
// Renders the real shared ProviderAuthPanel for a connected and a disconnected
// status, then snapshots the action plan and the rendered button hierarchy.
//   node provider_state_actions_dom_check.mjs <js-dir>

import { pathToFileURL } from "node:url";
import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node provider_state_actions_dom_check.mjs <js-dir>");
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

const providers = {
  providers: [
    {
      id: "wyze",
      display_name: "Wyze",
      default_camera_name: "Wyze Camera",
      auth_guidance: [],
    },
  ],
};

let currentStatus = "authenticated";

const makeResponse = (payload) => ({
  ok: true,
  status: 200,
  json: async () => payload,
});

globalThis.fetch = async (url) => {
  if (url.endsWith("/api/providers")) return makeResponse(providers);
  const statusMatch = url.match(/\/api\/auth\/([^/]+)\/status$/);
  if (statusMatch) {
    return makeResponse({ provider: statusMatch[1], status: currentStatus });
  }
  return makeResponse({});
};

const { ProviderAuthPanel, isProviderConnected, providerActionPlan } = await import(
  pathToFileURL(`${jsDir}/components/provider-auth-card.js`).href
);

function buttonsIn(el, { skipMenu = false } = {}) {
  const out = [];
  for (const child of el.children) {
    if (skipMenu && child.classList.contains("provider-auth-card-menu")) continue;
    if (child.tagName === "BUTTON") out.push(child.textContent);
    out.push(...buttonsIn(child, { skipMenu }));
  }
  return out;
}

function snapshot(panel) {
  const card = panel.container.querySelector(".provider-auth-card");
  if (!card) return null;
  const menu = card._walk().find((el) => el.classList.contains("provider-auth-card-menu")) || null;
  const menuButtons = menu ? menu._walk().filter((el) => el.tagName === "BUTTON").map((el) => el.textContent) : [];
  return {
    buttons: buttonsIn(card),
    outsideMenu: buttonsIn(card, { skipMenu: true }),
    menuButtons,
    hasMenu: Boolean(menu),
    hasConnectButton: Boolean(card.querySelector("#btn-auth-wyze")),
    buttonIds: card._walk().filter((el) => el.tagName === "BUTTON").map((el) => el.id),
  };
}

async function render(status) {
  currentStatus = status;
  const container = new El("div");
  body.appendChild(container);
  const panel = new ProviderAuthPanel({ container });
  await panel.refresh();
  const rendered = snapshot(panel);
  panel.destroy();
  return rendered;
}

const connected = await render("authenticated");
const disconnected = await render("2fa_required");

const statuses = [
  "authenticated",
  "pre_authenticated",
  "connected",
  "2fa_required",
  "logged_out",
  "disconnected",
  "error",
  "unknown",
  undefined,
];
const plans = {};
for (const status of statuses) {
  const key = status === undefined ? "missing" : status;
  const plan = providerActionPlan(status);
  plans[key] = {
    connected: plan.connected,
    primaryLabel: plan.primary.label,
    primaryAction: plan.primary.action,
    secondaryLabel: plan.secondary ? plan.secondary.label : null,
    menuLabels: plan.menu.map((entry) => entry.label),
    isConnectedHelper: isProviderConnected(status),
  };
}

console.log("DOM_RESULT=" + JSON.stringify({ connected, disconnected, plans }));
