/**
 * Pure helpers for the entity-catalog create form.
 *
 * The viewer derives a stable, human-readable id from the entity type and the
 * display name, then suffixes collisions. No DOM access lives here so the
 * helper stays trivially testable.
 */

const TYPE_FALLBACK = "entity";

/**
 * Build `<type>-<slug>` from a display name, suffixing `-2`, `-3`, … when the
 * base id is already taken. An empty slug falls back to `<type>-entity`.
 */
export function slugifyEntityId(name, entityType = "resident", existingIds = []) {
  const type = String(entityType || "resident").toLowerCase();
  const slug = String(name ?? "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .replace(/-{2,}/g, "-");
  const base = `${type}-${slug || TYPE_FALLBACK}`;
  const taken = new Set(Array.from(existingIds || [], (id) => String(id)));
  if (!taken.has(base)) return base;
  let suffix = 2;
  while (taken.has(`${base}-${suffix}`)) {
    suffix += 1;
  }
  return `${base}-${suffix}`;
}
