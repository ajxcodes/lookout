/**
 * Pure helpers for operator event assignment and false-positive review.
 *
 * These helpers build the request payloads for the event feedback endpoints and
 * normalize the server's assignment metadata for the review panel. They keep
 * the UI vocabulary (`auto`/`day`/`night`/`ir`) independent from the server's
 * validation so an `auto` choice is omitted and inferred server-side.
 */

export const ASSIGNMENT_KINDS = ["auto", "day", "night", "ir"];

function boundedText(value, limit) {
  return String(value ?? "").trim().slice(0, limit);
}

/** Build the JSON body for POST /api/events/<id>/assign-entity. */
export function buildAssignEntityPayload({
  entityId,
  entityType,
  bboxIndex,
  bbox,
  kind,
  reviewer,
  note,
} = {}) {
  const payload = { entity_id: boundedText(entityId, 80) };

  const type = boundedText(entityType, 20).toLowerCase();
  if (type) payload.entity_type = type;

  if (bboxIndex !== undefined && bboxIndex !== null && bboxIndex !== "") {
    const index = Number.parseInt(String(bboxIndex), 10);
    if (Number.isInteger(index) && index >= 0) payload.bbox_index = index;
  } else if (bbox && typeof bbox === "object") {
    const coords = {};
    for (const key of ["x_min", "y_min", "x_max", "y_max"]) {
      if (bbox[key] !== undefined && bbox[key] !== null && bbox[key] !== "") {
        coords[key] = Number(bbox[key]);
      }
    }
    if (Object.keys(coords).length === 4) payload.bbox = coords;
  }

  const normalizedKind = boundedText(kind, 16).toLowerCase();
  if (normalizedKind && normalizedKind !== "auto") payload.kind = normalizedKind;

  const reviewerText = boundedText(reviewer, 80);
  if (reviewerText) payload.reviewer = reviewerText;

  const noteText = boundedText(note, 500);
  if (noteText) payload.note = noteText;

  return payload;
}

/** Build the JSON body for POST /api/events/<id>/mark-false-positive. */
export function buildFalsePositivePayload({ reason, reviewer, note } = {}) {
  const payload = {};
  const reasonText = boundedText(reason, 200);
  if (reasonText) payload.reason = reasonText;
  const reviewerText = boundedText(reviewer, 80);
  if (reviewerText) payload.reviewer = reviewerText;
  const noteText = boundedText(note, 500);
  if (noteText) payload.note = noteText;
  return payload;
}

/** Return whether a deep-link query string requests the fix/review panel. */
export function deepLinkWantsReview(search) {
  if (search === null || search === undefined) return false;
  const raw = String(search);
  if (!raw) return false;
  const query = raw.includes("?") ? raw.slice(raw.indexOf("?")) : raw;
  let value;
  try {
    value = new URLSearchParams(query).get("review");
  } catch (_error) {
    return false;
  }
  if (!value) return false;
  return ["1", "true", "fix", "review"].includes(value.trim().toLowerCase());
}

/** Return normalized detection boxes for one event's review select. */
export function boundingBoxesForEvent(eventItem) {
  const boxes =
    eventItem && eventItem.metrics && Array.isArray(eventItem.metrics.bounding_boxes)
      ? eventItem.metrics.bounding_boxes
      : [];
  return boxes
    .map((box, index) => {
      if (!box || typeof box !== "object") return null;
      const confidence = Number(box.confidence);
      return {
        index,
        label: String(box.label ?? ""),
        confidence: Number.isFinite(confidence) ? confidence : 0,
        x_min: Number(box.x_min) || 0,
        y_min: Number(box.y_min) || 0,
        x_max: Number(box.x_max) || 0,
        y_max: Number(box.y_max) || 0,
        entityId: box.entity_id === undefined ? null : box.entity_id,
        entityName: box.entity_name === undefined ? null : box.entity_name,
      };
    })
    .filter(Boolean);
}

/** Return normalized metadata.operator_assignment for an event, or null. */
export function lastAssignment(eventItem) {
  const raw =
    eventItem && eventItem.metadata && typeof eventItem.metadata === "object"
      ? eventItem.metadata.operator_assignment
      : null;
  if (!raw || typeof raw !== "object") return null;
  return {
    eventId: String(raw.event_id ?? ""),
    entityId: String(raw.entity_id ?? ""),
    entityName: String(raw.entity_name ?? ""),
    entityType: String(raw.entity_type ?? ""),
    cameraId: String(raw.camera_id ?? ""),
    kind: String(raw.kind ?? ""),
    reference: raw.reference ?? null,
    bboxIndex: raw.bbox_index === undefined ? null : raw.bbox_index,
    bbox: raw.bbox ?? null,
    reviewer: String(raw.reviewer ?? ""),
    note: String(raw.note ?? ""),
    assignedAt: String(raw.assigned_at ?? ""),
  };
}
