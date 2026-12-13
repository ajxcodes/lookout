/**
 * Shared helpers for the operator story-correction loop.
 *
 * Corrections are an overlay over the stored story: the UI posts a disposition,
 * records the audit row, and repaints from the response. Notes and reviewer
 * labels are always rendered with textContent, never interpolated into HTML.
 */

export const CORRECTION_ACTIONS = [
  "enters",
  "exits_vehicle",
  "vehicle_stops",
  "package_placed",
  "pet_squats",
  "approaches",
  "pauses",
  "leaves",
];

export const CORRECTION_KINDS = ["false", "missed"];

/** Return the correction overlay object attached to one timeline row. */
export function correctionForEntry(entry) {
  if (!entry || typeof entry !== "object") return null;
  const correction = entry.correction;
  return correction && typeof correction === "object" ? correction : null;
}

/** Return a human label for a correction kind. */
export function correctionKindLabel(kind) {
  return String(kind) === "missed" ? "Missed" : "Marked false";
}

/** Convert a clip offset (seconds) to an absolute ISO timestamp. */
export function offsetToIso(origin, offsetSeconds) {
  let originMs = NaN;
  if (typeof origin === "number") {
    originMs = origin;
  } else if (origin instanceof Date) {
    originMs = origin.getTime();
  } else if (typeof origin === "string" && origin) {
    originMs = new Date(origin).getTime();
  }
  const offset = Number(offsetSeconds);
  if (!Number.isFinite(originMs) || !Number.isFinite(offset)) return null;
  const moment = new Date(originMs + Math.max(0, offset) * 1000);
  return Number.isNaN(moment.getTime()) ? null : moment.toISOString();
}

/** Build the POST body that marks a stored story action false. */
export function buildFalseCorrectionPayload(entry, { note = "", reviewer = "" } = {}) {
  const action = entry && typeof entry === "object" ? entry : {};
  const storedIndex = Number.isInteger(action.storedIndex)
    ? action.storedIndex
    : Number.isInteger(action.actionIndex)
    ? action.actionIndex
    : null;
  return {
    kind: "false",
    action: String(action.action || ""),
    at: action.at || null,
    track_id: String(action.trackId || ""),
    entity: String(action.entity || ""),
    action_index: storedIndex,
    note: String(note || ""),
    reviewer: String(reviewer || ""),
  };
}

/** Build the POST body that reports an action the model missed. */
export function buildMissedCorrectionPayload({
  expectedAction,
  at,
  note = "",
  reviewer = "",
  entity = "",
} = {}) {
  return {
    kind: "missed",
    expected_action: String(expectedAction || ""),
    at: at || null,
    entity: String(entity || ""),
    note: String(note || ""),
    reviewer: String(reviewer || ""),
  };
}

/** Render the per camera/action aggregate as a small token-only table. */
export function renderCorrectionSummary(container, counts) {
  if (!container) return 0;
  container.innerHTML = "";
  const rows = Array.isArray(counts) ? counts : [];
  if (!rows.length) return 0;
  const table = document.createElement("table");
  table.className = "story-corrections-summary-table";
  const head = document.createElement("thead");
  const headRow = document.createElement("tr");
  const headerCells = [
    ["Camera", "story-corrections-summary-camera"],
    ["Action", "story-corrections-summary-action"],
    ["False", "story-corrections-summary-false"],
    ["Missed", "story-corrections-summary-missed"],
  ];
  headerCells.forEach(([label, className]) => {
    const th = document.createElement("th");
    th.className = className;
    th.textContent = label;
    headRow.appendChild(th);
  });
  head.appendChild(headRow);
  table.appendChild(head);

  const body = document.createElement("tbody");
  rows.forEach((row) => {
    const tr = document.createElement("tr");
    tr.className = "story-corrections-summary-row";
    const camera = document.createElement("td");
    camera.className = "story-corrections-summary-camera";
    camera.textContent = row.camera_id || "";
    tr.appendChild(camera);
    const action = document.createElement("td");
    action.className = "story-corrections-summary-action";
    action.textContent = row.action || "";
    tr.appendChild(action);
    const falseCell = document.createElement("td");
    falseCell.className = "story-corrections-summary-false";
    falseCell.textContent = String(row.false_count || 0);
    tr.appendChild(falseCell);
    const missedCell = document.createElement("td");
    missedCell.className = "story-corrections-summary-missed";
    missedCell.textContent = String(row.missed_count || 0);
    tr.appendChild(missedCell);
    body.appendChild(tr);
  });
  table.appendChild(body);
  container.appendChild(table);
  return rows.length;
}

/**
 * Render the audit list. `onUndo(id, index)` is wired to one native button per
 * row; notes/reviewer/event text is never treated as markup.
 */
export function renderCorrectionList(container, corrections, { onUndo = null } = {}) {
  if (!container) return 0;
  container.innerHTML = "";
  const rows = Array.isArray(corrections) ? corrections : [];
  rows.forEach((record, index) => {
    if (!record || typeof record !== "object") return;
    const item = document.createElement("li");
    item.className = "story-correction-item";
    item.dataset.correctionId = String(record.id || "");
    item.dataset.kind = String(record.kind || "");

    const metaParts = [record.camera_id, record.action, correctionKindLabel(record.kind)];
    if (record.at) metaParts.push(String(record.at));
    const meta = document.createElement("div");
    meta.className = "story-correction-meta";
    meta.textContent = metaParts.filter(Boolean).join(" · ");
    item.appendChild(meta);

    const eventLabel = document.createElement("div");
    eventLabel.className = "story-correction-event";
    eventLabel.textContent = `Event ${String(record.event_id || "")}`;
    item.appendChild(eventLabel);

    if (record.note) {
      const note = document.createElement("p");
      note.className = "story-correction-note";
      note.textContent = record.note;
      item.appendChild(note);
    }

    const reviewer = document.createElement("span");
    reviewer.className = "story-correction-reviewer";
    reviewer.textContent = `Reviewer: ${String(record.reviewer || "local")}`;
    item.appendChild(reviewer);

    if (typeof onUndo === "function") {
      const undo = document.createElement("button");
      undo.type = "button";
      undo.className = "btn btn-sm story-correction-undo";
      undo.textContent = "Undo";
      undo.setAttribute(
        "aria-label",
        `Undo ${correctionKindLabel(record.kind)} for ${record.action || "action"} on ${
          record.camera_id || "camera"
        }`
      );
      undo.addEventListener("click", (event) => {
        if (event && typeof event.stopPropagation === "function") event.stopPropagation();
        onUndo(String(record.id || ""), index);
      });
      item.appendChild(undo);
    }

    container.appendChild(item);
  });
  return rows.length;
}
