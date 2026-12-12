/**
 * Pure helpers for entity reference-photo URLs.
 *
 * The API stores a photo as `/media/entities/<id>/<file>` and may also return
 * absolute filesystem paths or bare filenames. These helpers resolve any of
 * those to a browser URL without changing the catalog reference itself.
 */

/** Return the basename of a photo reference, ignoring query/hash suffixes. */
export function entityPhotoFilename(photo) {
  if (typeof photo !== "string") return "";
  const clean = photo.split("?")[0].split("#")[0].trim();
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
  if (typeof photo !== "string") return "";
  const raw = photo.trim();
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
