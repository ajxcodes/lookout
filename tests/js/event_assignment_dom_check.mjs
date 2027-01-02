// Headless check for the event assignment/review pure helpers (#344).
//   node tests/js/event_assignment_dom_check.mjs <path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node event_assignment_dom_check.mjs <js-dir>");
  process.exit(2);
}

const {
  ASSIGNMENT_KINDS,
  buildAssignEntityPayload,
  buildFalsePositivePayload,
  boundingBoxesForEvent,
  deepLinkWantsReview,
  lastAssignment,
} = await import(pathToFileURL(`${jsDir}/utils/event-assignment.js`).href);

// Kind vocabulary defaults to auto and always exposes day/night/ir.
assert.deepEqual(ASSIGNMENT_KINDS, ["auto", "day", "night", "ir"]);
const autoPayload = buildAssignEntityPayload({
  entityId: "pet-mochi",
  entityType: "pet",
  bboxIndex: "2",
  kind: "auto",
  reviewer: " operator ",
  note: " front porch ",
});
assert.equal(autoPayload.entity_id, "pet-mochi");
assert.equal(autoPayload.entity_type, "pet");
assert.equal(autoPayload.bbox_index, 2);
assert.ok(Number.isInteger(autoPayload.bbox_index), "bbox_index must be an integer");
assert.equal("kind" in autoPayload, false, "auto kind must be omitted for server inference");
assert.equal(autoPayload.reviewer, "operator");
assert.equal(autoPayload.note, "front porch");

const defaultPayload = buildAssignEntityPayload({ entityId: "pet-mochi" });
assert.equal("kind" in defaultPayload, false, "missing kind is omitted like auto");
assert.equal("bbox_index" in defaultPayload, false);
assert.equal("entity_type" in defaultPayload, false);
assert.equal("reviewer" in defaultPayload, false);
assert.equal("note" in defaultPayload, false);

const explicit = buildAssignEntityPayload({
  entityId: "veh-subaru",
  bboxIndex: 0,
  kind: "night",
});
assert.equal(explicit.bbox_index, 0);
assert.equal(explicit.kind, "night");

const bboxPayload = buildAssignEntityPayload({
  entityId: "pet-mochi",
  bbox: { x_min: 0.1, y_min: 0.2, x_max: 0.5, y_max: 0.6 },
  kind: "ir",
});
assert.equal("bbox_index" in bboxPayload, false);
assert.deepEqual(bboxPayload.bbox, { x_min: 0.1, y_min: 0.2, x_max: 0.5, y_max: 0.6 });
assert.equal(bboxPayload.kind, "ir");

const falsePositive = buildFalsePositivePayload({
  reason: " spider web ",
  reviewer: " operator ",
  note: "",
});
assert.deepEqual(falsePositive, { reason: "spider web", reviewer: "operator" });
assert.deepEqual(buildFalsePositivePayload({}), {});

for (const value of ["1", "true", "TRUE", "fix", "review", "Review"]) {
  assert.equal(deepLinkWantsReview(`?camera_id=cam&event_id=evt&review=${value}`), true, value);
}
for (const search of [
  "?camera_id=cam&event_id=evt",
  "?camera_id=cam&event_id=evt&review=0",
  "?camera_id=cam&event_id=evt&review=false",
  "",
  null,
]) {
  assert.equal(deepLinkWantsReview(search), false, String(search));
}
assert.equal(
  deepLinkWantsReview("https://ha.example.com/lookout/viewer?camera_id=cam&event_id=evt&review=1"),
  true
);

const event = {
  metrics: {
    bounding_boxes: [
      { label: "dog", confidence: 0.92, x_min: 0.05, y_min: 0.05, x_max: 0.55, y_max: 0.55, entity_id: "pet-mochi", entity_name: "Mochi" },
      { label: "car", confidence: 0.8, x_min: 0.1, y_min: 0.1, x_max: 0.3, y_max: 0.3 },
    ],
  },
  metadata: {
    operator_assignment: {
      event_id: "evt-1",
      entity_id: "pet-mochi",
      entity_name: "Mochi",
      entity_type: "pet",
      camera_id: "backyard",
      kind: "day",
      reference: { path: "/media/entities/pet-mochi/ref.jpg", camera_id: "backyard", kind: "day" },
      bbox_index: 0,
      bbox: { x_min: 0.05, y_min: 0.05, x_max: 0.55, y_max: 0.55 },
      reviewer: "operator",
      note: "front porch",
      assigned_at: "2026-01-01T12:00:00+00:00",
    },
  },
};
const boxes = boundingBoxesForEvent(event);
assert.equal(boxes.length, 2);
assert.equal(boxes[0].index, 0);
assert.equal(boxes[0].label, "dog");
assert.equal(boxes[0].confidence, 0.92);
assert.equal(boxes[0].entityId, "pet-mochi");
assert.equal(boxes[0].entityName, "Mochi");
assert.equal(boxes[1].index, 1);
assert.equal(boxes[1].entityId, null);
assert.equal(boxes[1].entityName, null);
assert.deepEqual(boundingBoxesForEvent({}), []);

const assignment = lastAssignment(event);
assert.ok(assignment);
assert.equal(assignment.eventId, "evt-1");
assert.equal(assignment.entityId, "pet-mochi");
assert.equal(assignment.entityName, "Mochi");
assert.equal(assignment.cameraId, "backyard");
assert.equal(assignment.kind, "day");
assert.equal(assignment.bboxIndex, 0);
assert.equal(assignment.reference.path, "/media/entities/pet-mochi/ref.jpg");
assert.equal(assignment.reviewer, "operator");
assert.equal(assignment.assignedAt, "2026-01-01T12:00:00+00:00");
assert.equal(lastAssignment({ metadata: {} }), null);
assert.equal(lastAssignment({}), null);

console.log("PASS: event assignment payloads, deep-link detection, bboxes, and last assignment");
