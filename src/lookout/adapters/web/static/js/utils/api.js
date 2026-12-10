/**
 * Authenticated fetch helper for the optional local-control API key.
 *
 * The key is stored in sessionStorage (per browser tab) and attached as
 * X-API-Key. A 401 asking for a key prompts once, retries exactly once, and
 * persists the entered value. Requests without a stored key stay unauthenticated
 * so the default (no-key) deployment keeps working.
 */
import { resolveUrl } from "./url.js";

const STORAGE_KEY = "lookout_api_key";

export function getStoredApiKey() {
  try {
    return window.sessionStorage.getItem(STORAGE_KEY) || "";
  } catch (_) {
    return "";
  }
}

export function setStoredApiKey(key) {
  try {
    if (key) {
      window.sessionStorage.setItem(STORAGE_KEY, key);
    } else {
      window.sessionStorage.removeItem(STORAGE_KEY);
    }
  } catch (_) {
    // Privacy modes can throw; the key then remains session-memory only.
  }
}

export function clearStoredApiKey() {
  setStoredApiKey("");
}

export function authHeaders(extra = {}) {
  const headers = { ...(extra || {}) };
  const key = getStoredApiKey();
  if (key) headers["X-API-Key"] = key;
  return headers;
}

/**
 * Read the server's `detail` message without consuming the caller's body.
 * Shared by `apiFetch()` and the mutation runner so both report one wording.
 */
export async function readErrorDetail(response) {
  try {
    const clone = typeof response.clone === "function" ? response.clone() : response;
    const data = await clone.json();
    return (data && data.detail) || "";
  } catch (_) {
    return "";
  }
}

export async function apiFetch(path, options = {}) {
  const url = resolveUrl(path);

  const send = () =>
    fetch(url, {
      credentials: "same-origin",
      ...options,
      headers: authHeaders(options.headers || {}),
    });

  let response = await send();
  if (response.status !== 401) return response;

  const detail = await readErrorDetail(response);
  if (detail !== "API key required" && detail !== "Invalid API key") {
    return response;
  }

  let entered = null;
  try {
    entered = window.prompt("API key required", "");
  } catch (_) {
    entered = null;
  }
  const key = (entered || "").trim();
  if (!key) return response;

  setStoredApiKey(key);
  response = await send();
  return response;
}
