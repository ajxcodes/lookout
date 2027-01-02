// DOM harness for the Settings AI tier-status renderer (issue #341).
// Invoked as:
//   node tests/js/ai_tier_status_dom_check.mjs <absolute-path-to-static/js>

import { pathToFileURL } from "node:url";

import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node ai_tier_status_dom_check.mjs <js-dir>");
  process.exit(2);
}

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

const { documentShim } = createDom();
globalThis.document = documentShim;

const { AI_TIER_STATUS_LABELS, renderAiTierStatus } = await import(
  pathToFileURL(`${jsDir}/utils/ai-tier-status.js`).href
);

const primaryEl = documentShim.createElement("span");
const escalationEl = documentShim.createElement("div");
const listEl = documentShim.createElement("div");

const payload = {
  primary_tier: "local_edge",
  escalation: {
    tiers: ["ollama", "opencode_go", "gemini", "opencode_free"],
    active: ["gemini"],
    configured: ["gemini"],
    enabled: ["ollama", "gemini"],
  },
  tiers: {
    local_edge: { status: "active" },
    ollama: { status: "not_configured" },
    opencode_go: { status: "disabled" },
    gemini: { status: "degraded" },
  },
};

renderAiTierStatus(
  { primaryEl, escalationEl, listEl },
  payload
);

assert(primaryEl.textContent === "local_edge", "primary tier must render local_edge");
assert(
  escalationEl.textContent.includes("ollama") &&
    escalationEl.textContent.includes("enabled: ollama, gemini"),
  "escalation configuration must render tier lists"
);

const rows = listEl.querySelectorAll(".ai-tier-row");
assert(rows.length === 4, `expected 4 tier rows, got ${rows.length}`);

const statuses = [];
const rowStatuses = [];
for (const row of rows) {
  const statusEl = row.querySelector(".ai-tier-status");
  assert(statusEl !== null, "every tier row must render a status cell");
  const token = row.dataset.status;
  rowStatuses.push(token);
  statuses.push(statusEl.textContent);
  assert(
    statusEl.textContent.includes(token),
    `status cell must show literal token ${token}`
  );
  assert(
    statusEl.textContent.includes(AI_TIER_STATUS_LABELS[token]),
    `status cell must include readable label for ${token}`
  );
}

for (const token of ["active", "not_configured", "disabled", "degraded"]) {
  assert(rowStatuses.includes(token), `missing rendered status ${token}`);
  assert(token in AI_TIER_STATUS_LABELS, `missing readable label for ${token}`);
}

console.log(
  "DOM_RESULT=" +
    JSON.stringify({
      primary: primaryEl.textContent,
      escalation: escalationEl.textContent,
      statuses,
      rowStatuses,
      labels: AI_TIER_STATUS_LABELS,
    })
);
