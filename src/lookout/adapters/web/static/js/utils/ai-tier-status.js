/**
 * Pure renderer for the Settings AI tier-status surface.
 *
 * Renders the primary tier, escalation configuration, and one row per tier
 * showing the literal status token (`active`, `not_configured`, `disabled`,
 * `degraded`) plus a readable label.
 */

export const AI_TIER_STATUS_LABELS = {
  active: "Active",
  not_configured: "Not Configured",
  disabled: "Disabled",
  degraded: "Degraded",
};

function formatTierList(value) {
  if (!Array.isArray(value) || value.length === 0) return "none";
  return value.join(", ");
}

export function renderAiTierStatus(elements = {}, payload = {}) {
  const { primaryEl = null, escalationEl = null, listEl = null } = elements || {};
  const doc = (listEl && listEl.ownerDocument) || globalThis.document;

  if (primaryEl) {
    primaryEl.textContent = payload.primary_tier ? String(payload.primary_tier) : "—";
  }

  const escalation = payload.escalation || {};
  if (escalationEl) {
    const parts = [
      `Escalation tiers: ${formatTierList(escalation.tiers)}`,
      `enabled: ${formatTierList(escalation.enabled)}`,
      `configured: ${formatTierList(escalation.configured)}`,
      `active: ${formatTierList(escalation.active)}`,
    ];
    escalationEl.textContent = parts.join(" · ");
  }

  if (!listEl || !doc) return;

  listEl.textContent = "";
  const tiers = payload.tiers || {};
  for (const name of Object.keys(tiers)) {
    const info = tiers[name] || {};
    const status = String(info.status || "not_configured");
    const label = AI_TIER_STATUS_LABELS[status] || status;

    const row = doc.createElement("div");
    row.className = "ai-tier-row";
    row.dataset.tier = name;
    row.dataset.status = status;

    const nameEl = doc.createElement("span");
    nameEl.className = "ai-tier-name";
    nameEl.textContent = name;

    const statusEl = doc.createElement("span");
    statusEl.className = "ai-tier-status";
    statusEl.dataset.status = status;
    statusEl.textContent = `${status} (${label})`;

    row.appendChild(nameEl);
    row.appendChild(statusEl);
    listEl.appendChild(row);
  }
}
