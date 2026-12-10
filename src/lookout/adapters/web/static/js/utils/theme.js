/**
 * Persisted System/Light/Dark viewer theme preference.
 *
 * `system` removes the `data-theme` attribute so the CSS media query stays
 * authoritative; `light`/`dark` pin the matching explicit token block. Storage
 * failures and invalid values fall back to `system` without throwing, which
 * keeps the viewer usable in private-browsing modes that throw on access.
 */

export const THEME_STORAGE_KEY = "lookout_theme";

const VALID_THEMES = new Set(["system", "light", "dark"]);

/** Normalize any stored or requested value to a supported theme mode. */
export function normalizeThemePreference(value) {
  if (typeof value !== "string") return "system";
  const normalized = value.trim().toLowerCase();
  return VALID_THEMES.has(normalized) ? normalized : "system";
}

function defaultRoot() {
  try {
    return typeof document !== "undefined" ? document.documentElement : null;
  } catch (_err) {
    return null;
  }
}

function defaultStorage() {
  try {
    return typeof localStorage !== "undefined" ? localStorage : null;
  } catch (_err) {
    return null;
  }
}

/** Read the persisted preference, defaulting to `system` on any failure. */
export function readThemePreference(storage = defaultStorage()) {
  try {
    if (!storage || typeof storage.getItem !== "function") return "system";
    return normalizeThemePreference(storage.getItem(THEME_STORAGE_KEY));
  } catch (_err) {
    return "system";
  }
}

/** Apply a mode to the document root without persisting it. */
export function applyThemePreference(mode, { root = defaultRoot() } = {}) {
  const normalized = normalizeThemePreference(mode);
  if (!root || typeof root.setAttribute !== "function") return normalized;
  if (normalized === "system") {
    if (typeof root.removeAttribute === "function") root.removeAttribute("data-theme");
  } else {
    root.setAttribute("data-theme", normalized);
  }
  return normalized;
}

/** Persist the preference (best effort) and apply it immediately. */
export function setThemePreference(mode, { root = defaultRoot(), storage = defaultStorage() } = {}) {
  const normalized = normalizeThemePreference(mode);
  try {
    if (storage && typeof storage.setItem === "function") {
      storage.setItem(THEME_STORAGE_KEY, normalized);
    }
  } catch (_err) {
    // Persistence is best effort; the in-memory application still applies.
  }
  return applyThemePreference(normalized, { root });
}

/** Apply the persisted preference at startup and return the active mode. */
export function initTheme({ root = defaultRoot(), storage = defaultStorage() } = {}) {
  return applyThemePreference(readThemePreference(storage), { root });
}
