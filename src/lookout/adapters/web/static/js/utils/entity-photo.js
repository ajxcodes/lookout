/**
 * Pure helpers for entity reference-photo URLs.
 *
 * The API stores a photo as `/media/entities/<id>/<file>` and may also return
 * absolute filesystem paths or bare filenames. Newer catalog responses may wrap
 * that path in a structured reference (`{path, camera_id, kind}`). These helpers
 * resolve either shape to a browser URL without changing the catalog reference.
 */

const PHOTO_KINDS = new Set(["color", "day", "ir", "night", "unknown"]);

/** Extract the stored path string from a legacy or structured photo reference. */
function photoPath(photo) {
  if (typeof photo === "string") return photo;
  if (photo && typeof photo === "object" && typeof photo.path === "string") {
    return photo.path;
  }
  return "";
}

/** Normalize a reference kind, defaulting unknown/invalid values to `unknown`. */
function normalizePhotoKind(value) {
  const kind = String(value ?? "unknown")
    .trim()
    .toLowerCase();
  return PHOTO_KINDS.has(kind) ? kind : "unknown";
}

/** Return the basename of a photo reference, ignoring query/hash suffixes. */
export function entityPhotoFilename(photo) {
  const path = photoPath(photo);
  if (!path) return "";
  const clean = path.split("?")[0].split("#")[0].trim();
  const parts = clean.split("/").filter(Boolean);
  return parts.length ? parts[parts.length - 1] : "";
}

/**
 * Resolve a stored photo to a servable URL.
 *
 * - `http(s):`, `data:`, and `blob:` values pass through untouched.
 * - A `/media/...` path keeps its prefix; only the basename is percent-encoded.
 * - Any other path or bare filename maps to `/media/entities/<id>/<basename>`.
 */
export function entityPhotoUrl(entityId, photo) {
  const path = photoPath(photo);
  if (!path) return "";
  const raw = path.trim();
  if (!raw) return "";
  if (/^(https?:|data:|blob:)/i.test(raw)) return raw;

  const filename = entityPhotoFilename(raw);
  if (!filename) return "";
  if (raw.startsWith("/media/")) {
    const lastSlash = raw.lastIndexOf("/");
    return `${raw.slice(0, lastSlash + 1)}${encodeURIComponent(filename)}`;
  }
  return `/media/entities/${encodeURIComponent(entityId)}/${encodeURIComponent(filename)}`;
}

/**
 * Return normalized reference metadata for badges and upload controls.
 *
 * Structured refs preserve a normalized `camera_id` and `kind`; legacy string
 * refs keep the historical global/unknown defaults.
 */
export function entityPhotoMetadata(photo) {
  if (photo && typeof photo === "object" && typeof photo.path === "string") {
    const rawCamera = photo.camera_id;
    const cameraId =
      rawCamera === null || rawCamera === undefined ? null : String(rawCamera).trim() || null;
    return { cameraId, kind: normalizePhotoKind(photo.kind) };
  }
  return { cameraId: null, kind: "unknown" };
}
