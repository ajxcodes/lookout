/**
 * Entry-context resolver for the shared Setup Wizard surface.
 *
 * The wizard is reached from three launch points: first-run onboarding, System
 * Administration credential management, and a forced camera reauthentication.
 * This module turns the query string into an explicit context so the wizard
 * never has to infer the launch intent from application state.
 */

export const SETUP_SOURCES = ["onboarding", "admin", "reauth"];

// ASCII control characters (C0 plus DEL) are never valid in a same-origin path.
const CONTROL_CHARS = /[\u0000-\u001f\u007f]/;

/**
 * Return a safe same-origin path, or the fallback when the input could escape.
 *
 * Accepts query strings and fragments because the viewer understands them, but
 * rejects absolute URLs, protocol-relative URLs, backslashes, and control chars.
 */
export function sanitizeReturnPath(raw, fallback = "/") {
  if (typeof raw !== "string" || raw === "") return fallback;
  if (!raw.startsWith("/")) return fallback;
  if (raw.startsWith("//")) return fallback;
  if (raw.startsWith("/\\")) return fallback;
  if (raw.includes("\\")) return fallback;
  if (CONTROL_CHARS.test(raw)) return fallback;
  return raw;
}

function safeParams(search) {
  try {
    return new URLSearchParams(typeof search === "string" ? search : "");
  } catch (_) {
    return new URLSearchParams("");
  }
}

/**
 * Resolve the wizard entry context from a query string.
 *
 * `source` wins when valid; a missing `source` plus a `reauth` value is the
 * legacy `?reauth=<provider>` alias; everything else is onboarding.
 */
export function resolveSetupContext(search = "", defaultReturn = "/") {
  const params = safeParams(search);
  const rawSource = (params.get("source") || "").toLowerCase();
  const rawReauth = params.get("reauth") || "";

  let source;
  if (SETUP_SOURCES.includes(rawSource)) {
    source = rawSource;
  } else if (!rawSource && rawReauth) {
    source = "reauth";
  } else {
    source = "onboarding";
  }

  const providerCandidate = rawReauth.toLowerCase();
  const reauthProvider = /^[a-z0-9_-]+$/.test(providerCandidate) ? providerCandidate : "";

  const fallback =
    source === "admin" ? `${defaultReturn}?open=settings&section=integrations` : defaultReturn;
  const rawReturn = params.get("return");
  const sanitized = sanitizeReturnPath(rawReturn, null);
  const returnPath = sanitized === null ? fallback : sanitized;
  const returnProvided = sanitized !== null;

  return {
    source,
    reauthProvider,
    returnPath,
    credentialsOnly: source === "admin" || source === "reauth",
    returnProvided,
  };
}
