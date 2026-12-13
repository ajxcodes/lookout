/**
 * Canonical codec for named saved event searches.
 *
 * The Python codec in `lookout.domain.saved_searches` is the source of truth;
 * this module mirrors its field order, encoding and validation so a shared URL
 * opens the same filters in another session. Relative presets carry tokens, not
 * frozen instants, and the trailing `saved=1` marker keeps an unrelated deep
 * link from being mistaken for a shared search.
 */

import { getBasePath } from "./url.js";

const HOUR_MS = 60 * 60 * 1000;
const DAY_MS = 24 * HOUR_MS;

/** localStorage key holding only the active saved-search ID. */
export const ACTIVE_SAVED_SEARCH_KEY = "lookout_active_saved_search";

export const SAVED_SEARCH_TIME_PRESETS = Object.freeze([
  "any",
  "hour",
  "day",
  "24h",
  "custom",
]);

function text(value) {
  return String(value ?? "").trim();
}

function isoOrNull(value) {
  if (value instanceof Date) {
    return Number.isNaN(value.getTime()) ? null : value.toISOString();
  }
  if (typeof value === "string" && value.trim()) {
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? null : parsed.toISOString();
  }
  return null;
}

function dateOrNull(value) {
  if (value instanceof Date) {
    return Number.isNaN(value.getTime()) ? null : value;
  }
  if (typeof value === "string" && value.trim()) {
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? null : parsed;
  }
  return null;
}

function numberOrNull(value) {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return null;
  return parsed <= 0 ? null : Math.trunc(parsed);
}

function dedupeCameras(values) {
  if (!Array.isArray(values)) return [];
  const seen = new Set();
  const cameras = [];
  values.forEach((value) => {
    const camera = text(value);
    if (camera && !seen.has(camera)) {
      seen.add(camera);
      cameras.push(camera);
    }
  });
  return cameras;
}

function normalizeTime(value) {
  let preset = "any";
  let raw = value;
  if (typeof raw === "string") {
    raw = { preset: raw };
  }
  if (raw && typeof raw === "object") {
    const candidate = String(raw.preset || "any").trim().toLowerCase();
    if (SAVED_SEARCH_TIME_PRESETS.includes(candidate)) preset = candidate;
    if (preset === "custom") {
      return {
        preset,
        start: isoOrNull(raw.start),
        end: isoOrNull(raw.end),
      };
    }
  }
  return { preset, start: null, end: null };
}

/** Return a canonical saved-search filter object. */
export function normalizeSavedSearchFilters(filters = {}) {
  const source = filters && typeof filters === "object" ? filters : {};
  const rawFilter = source.filter ?? source.filter_key ?? source.category ?? null;
  const filter = rawFilter === null ? null : text(rawFilter) || null;
  return {
    version: 1,
    filter,
    query: text(source.query),
    camera_ids: dedupeCameras(source.camera_ids),
    zone_id: text(source.zone_id),
    entity: text(source.entity),
    min_threat: numberOrNull(source.min_threat),
    time: normalizeTime(source.time),
  };
}

/** Return the inclusive window for a relative preset, mirroring event-search. */
export function relativeWindowForPreset(preset, now = new Date()) {
  const current = dateOrNull(now) || new Date();
  const endMs = current.getTime();
  if (preset === "hour") {
    return { start: new Date(endMs - HOUR_MS), end: new Date(endMs) };
  }
  if (preset === "day") {
    const midnight = new Date(
      current.getFullYear(),
      current.getMonth(),
      current.getDate(),
    );
    return { start: midnight, end: new Date(midnight.getTime() + DAY_MS) };
  }
  if (preset === "24h") {
    return { start: new Date(endMs - DAY_MS), end: new Date(endMs) };
  }
  return null;
}

/**
 * Snapshot the viewer's live controls into canonical saved-search filters.
 *
 * The default `all` chip is stored as `filter: null`; camera IDs are the live
 * selection (Save is disabled while that selection is empty).
 */
export function filtersFromEventSearch({
  activeCategory = "all",
  eventFilters = {},
  cameraIds = [],
} = {}) {
  const filters = eventFilters && typeof eventFilters === "object" ? eventFilters : {};
  const preset = String(filters.preset || "any");
  const time = { preset, start: null, end: null };
  if (preset === "custom") {
    time.start = isoOrNull(filters.startTime);
    time.end = isoOrNull(filters.endTime);
  }
  const chip = text(activeCategory);
  return normalizeSavedSearchFilters({
    version: 1,
    filter: chip && chip !== "all" ? chip : null,
    query: filters.query,
    camera_ids: cameraIds,
    zone_id: filters.zoneId,
    entity: filters.entity,
    min_threat: filters.minThreat,
    time,
  });
}

/** Convert saved filters into the viewer's live control state. */
export function eventSearchFiltersFromSaved(saved, { now = new Date(), zones = [] } = {}) {
  const filters = normalizeSavedSearchFilters(saved);
  const preset = filters.time.preset;
  let startTime = null;
  let endTime = null;
  if (preset === "custom") {
    startTime = dateOrNull(filters.time.start);
    endTime = dateOrNull(filters.time.end);
  } else if (preset !== "any") {
    const window = relativeWindowForPreset(preset, now);
    startTime = window ? window.start : null;
    endTime = window ? window.end : null;
  }
  const zone = (Array.isArray(zones) ? zones : []).find(
    (item) => item && item.id === filters.zone_id,
  );
  return {
    activeCategory: filters.filter || "all",
    cameraIds: [...filters.camera_ids],
    eventFilters: {
      query: filters.query,
      preset,
      startTime,
      endTime,
      minThreat: filters.min_threat,
      zoneId: filters.zone_id,
      zoneName: zone ? text(zone.name) : "",
      entity: filters.entity,
    },
  };
}

function encodeValue(value) {
  return encodeURIComponent(String(value)).replace(/%20/g, "+");
}

/** Build the canonical share query, ending with the `saved=1` marker. */
export function buildSavedSearchQuery(filters) {
  const normalized = normalizeSavedSearchFilters(filters);
  const pairs = [];
  const push = (key, value) => {
    if (value === null || value === undefined || value === "") return;
    pairs.push(`${encodeValue(key)}=${encodeValue(value)}`);
  };
  push("filter", normalized.filter);
  push("query", normalized.query);
  normalized.camera_ids.forEach((cameraId) => push("camera_ids", cameraId));
  push("zone_id", normalized.zone_id);
  push("entity", normalized.entity);
  push("min_threat", normalized.min_threat);
  if (normalized.time.preset !== "any") {
    push("time", normalized.time.preset);
  }
  if (normalized.time.preset === "custom") {
    push("start_time", normalized.time.start);
    push("end_time", normalized.time.end);
  }
  push("saved", "1");
  return pairs.join("&");
}

/** Parse a share query, returning `null` for unrelated or malformed links. */
export function parseSavedSearchQuery(query) {
  if (typeof query !== "string" || !query.trim()) return null;
  const params = new URLSearchParams(query.startsWith("?") ? query.slice(1) : query);
  if (params.get("saved") !== "1") return null;

  const preset = String(params.get("time") || "any").trim().toLowerCase();
  if (!SAVED_SEARCH_TIME_PRESETS.includes(preset)) return null;
  let start = null;
  let end = null;
  if (preset === "custom") {
    start = isoOrNull(params.get("start_time"));
    end = isoOrNull(params.get("end_time"));
    if (!start || !end || new Date(start).getTime() >= new Date(end).getTime()) {
      return null;
    }
  }

  let minThreat = null;
  const rawThreat = params.get("min_threat");
  if (rawThreat !== null && rawThreat !== "") {
    if (!/^-?\d+$/.test(rawThreat)) return null;
    minThreat = numberOrNull(rawThreat);
  }

  return normalizeSavedSearchFilters({
    version: 1,
    filter: params.get("filter") || params.get("category") || null,
    query: params.get("query") || "",
    camera_ids: params.getAll("camera_ids"),
    zone_id: params.get("zone_id") || "",
    entity: params.get("entity") || "",
    min_threat: minThreat,
    time: { preset, start, end },
  });
}

/** Return True only when the query carries the shared-search marker. */
export function hasSavedSearchParams(query) {
  if (typeof query !== "string" || !query.trim()) return false;
  const params = new URLSearchParams(query.startsWith("?") ? query.slice(1) : query);
  return params.get("saved") === "1";
}

/** Build the ingress-aware absolute share URL from a canonical query string. */
export function buildSavedSearchShareUrl(query) {
  const base = getBasePath();
  const origin =
    typeof window !== "undefined" && window.location ? window.location.origin || "" : "";
  const clean = String(query || "").replace(/^\?/, "");
  return clean ? `${origin}${base}?${clean}` : `${origin}${base}`;
}

/**
 * Intersect saved camera IDs with the loaded catalog.
 *
 * Unknown IDs are removed with their names preserved for a status message; an
 * empty saved list (or an all-missing list) falls back to the full catalog so
 * the viewer never lands on its "no feeds selected" state. When the catalog
 * itself is unavailable, sanitization is skipped rather than wiping the scope.
 */
export function sanitizeSavedSearchCameras(savedIds, knownIds) {
  const saved = dedupeCameras(savedIds);
  const known = dedupeCameras(knownIds);
  if (known.length === 0) {
    return { cameraIds: saved, unknown: [], usedAll: false };
  }
  if (saved.length === 0) {
    return { cameraIds: known, unknown: [], usedAll: true };
  }
  const knownSet = new Set(known);
  const cameraIds = saved.filter((cameraId) => knownSet.has(cameraId));
  const unknown = saved.filter((cameraId) => !knownSet.has(cameraId));
  if (cameraIds.length === 0) {
    return { cameraIds: known, unknown, usedAll: true };
  }
  return { cameraIds, unknown, usedAll: false };
}

/** Name every removed camera in one persistent status message. */
export function unknownCamerasMessage(unknown) {
  const names = dedupeCameras(unknown);
  if (names.length === 0) return "";
  return `Saved search cameras unavailable: ${names.join(", ")}. Showing the remaining cameras.`;
}

function storage() {
  try {
    return typeof window !== "undefined" ? window.localStorage : null;
  } catch (_error) {
    return null;
  }
}

/** Return the stored active saved-search ID, or null. */
export function getActiveSavedSearchId() {
  const store = storage();
  if (!store) return null;
  try {
    return store.getItem(ACTIVE_SAVED_SEARCH_KEY) || null;
  } catch (_error) {
    return null;
  }
}

/** Store the active saved-search ID. */
export function setActiveSavedSearchId(searchId) {
  const store = storage();
  if (!store) return;
  try {
    if (searchId) {
      store.setItem(ACTIVE_SAVED_SEARCH_KEY, String(searchId));
    } else {
      store.removeItem(ACTIVE_SAVED_SEARCH_KEY);
    }
  } catch (_error) {
    // Private modes can throw; the active marker then stays session-only.
  }
}

/** Clear the stored active saved-search ID. */
export function clearActiveSavedSearchId() {
  setActiveSavedSearchId(null);
}
