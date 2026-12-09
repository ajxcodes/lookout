/**
 * Single shared emoji implementation.
 *
 * Entities, cameras (settings modal and Camera Management) and native
 * discovery/adoption all render the same `.emoji-input` control through these
 * helpers, so normalization and escaping can never drift between surfaces.
 */

export const EMOJI_MAX_LENGTH = 16;

/** Coerce a user-supplied emoji value to a trimmed string ("" when blank). */
export function normalizeEmoji(value) {
  if (value === undefined || value === null) return "";
  return String(value).trim();
}

/** Escape a value for safe interpolation into `value="..."`/`placeholder="..."`. */
export function escapeAttr(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll('"', "&quot;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll("'", "&#39;");
}

/**
 * Build the shared DOM emoji input (used by the DOM-building discovery rows).
 * @returns {HTMLInputElement}
 */
export function createEmojiInput({
  documentRef = document,
  id,
  value,
  placeholder,
  title,
  className,
} = {}) {
  const input = documentRef.createElement("input");
  input.type = "text";
  input.className = "input-control emoji-input";
  if (className) {
    className
      .split(/\s+/)
      .filter(Boolean)
      .forEach((name) => input.classList.add(name));
  }
  input.maxLength = EMOJI_MAX_LENGTH;
  input.autocomplete = "off";
  if (id) input.id = id;
  input.value = normalizeEmoji(value);
  if (placeholder !== undefined) input.placeholder = placeholder ?? "";
  if (title !== undefined) input.title = title ?? "";
  return input;
}

/**
 * Return the escaped HTML string for the same shared emoji input. Used by the
 * innerHTML-based settings modal editors (entities and camera cards).
 */
export function emojiInputMarkup({ id, value, placeholder, title, className } = {}) {
  const extra = String(className || "")
    .split(/\s+/)
    .filter(Boolean)
    .join(" ");
  const classes = extra ? `input-control emoji-input ${extra}` : "input-control emoji-input";
  const idAttr = id ? ` id="${escapeAttr(id)}"` : "";
  const titleAttr = title !== undefined ? ` title="${escapeAttr(title)}"` : "";
  const placeholderAttr =
    placeholder !== undefined ? ` placeholder="${escapeAttr(placeholder)}"` : "";
  return (
    `<input class="${classes}"${idAttr} type="text"` +
    ` maxlength="${EMOJI_MAX_LENGTH}" autocomplete="off"` +
    ` value="${escapeAttr(normalizeEmoji(value))}"${placeholderAttr}${titleAttr}>`
  );
}
