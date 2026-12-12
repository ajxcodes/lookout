/**
 * Render the reference photo (or the explicit unknown state) for matched entities.
 *
 * The player may receive a fully serialized detail payload (``matched_references``
 * is an array) or an SSE/manual-capture payload that predates the key. Only a
 * real matched reference with a non-empty photo ever creates an ``<img>``; an
 * unknown detection therefore can never display a saved catalog photo.
 */
import { resolveUrl } from "./url.js";

function _normalizeEntry(entry) {
  if (!entry || typeof entry !== "object") return null;
  const photo =
    typeof entry.photo === "string" && entry.photo.trim() ? entry.photo.trim() : null;
  return {
    name: typeof entry.name === "string" ? entry.name : "",
    entityType: typeof entry.entity_type === "string" ? entry.entity_type : null,
    entityId: typeof entry.entity_id === "string" ? entry.entity_id : null,
    photo,
  };
}

/** Normalize the payload's matched-reference list to a stable shape. */
export function normalizeMatchedReferences(eventItem) {
  if (!eventItem || !Array.isArray(eventItem.matched_references)) return [];
  return eventItem.matched_references
    .map((entry) => _normalizeEntry(entry))
    .filter((entry) => entry !== null);
}

/**
 * Classify the matched-reference state.
 *
 * ``unknown`` means the payload has not been computed yet (absent key), ``none``
 * means the server computed an empty list, and ``matched`` means at least one
 * named entity was matched.
 */
export function matchedReferenceState(eventItem) {
  if (!eventItem || !Array.isArray(eventItem.matched_references)) return "unknown";
  if (eventItem.matched_references.length === 0) return "none";
  return "matched";
}

function _renderState(container, className, text, state) {
  const node = document.createElement("p");
  node.className = className;
  node.textContent = text;
  container.appendChild(node);
  return state;
}

/**
 * Render matched references into ``container`` and return the state.
 *
 * Pass ``{ resolveUrlFn }`` to override URL resolution in tests; the default is
 * the shared ``resolveUrl`` helper used by the rest of the viewer.
 */
export function renderMatchedReferences(container, eventItem, { resolveUrlFn } = {}) {
  if (!container) return "unknown";
  container.innerHTML = "";
  const state = matchedReferenceState(eventItem);
  const resolve = typeof resolveUrlFn === "function" ? resolveUrlFn : resolveUrl;

  if (state !== "matched") {
    return _renderState(
      container,
      "matched-reference-unknown",
      "Unknown / no reference",
      state
    );
  }

  const references = normalizeMatchedReferences(eventItem);
  if (references.length === 0) {
    return _renderState(
      container,
      "matched-reference-unknown",
      "Unknown / no reference",
      "none"
    );
  }

  references.forEach((reference) => {
    const figure = document.createElement("figure");
    figure.className = "matched-reference";

    if (reference.photo) {
      const img = document.createElement("img");
      img.className = "matched-reference-photo";
      img.src = resolve(reference.photo);
      img.alt = reference.name ? `${reference.name} reference photo` : "Matched reference photo";
      figure.appendChild(img);
    } else {
      figure.classList.add("matched-reference-unknown");
    }

    const caption = document.createElement("figcaption");
    caption.className = "matched-reference-caption";
    caption.textContent = reference.photo
      ? reference.name || "Matched entity"
      : `${reference.name || "Matched entity"} — No reference photo`;
    figure.appendChild(caption);
    container.appendChild(figure);
  });

  return state;
}
