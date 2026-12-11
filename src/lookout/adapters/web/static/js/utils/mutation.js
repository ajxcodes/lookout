/**
 * One mutation contract for the viewer.
 *
 * Every write goes through `runMutation()` so the API-key prompt in `apiFetch`
 * is never bypassed, the response is always checked, and exactly one visible
 * outcome is produced (success toast, inline success, or a sticky error toast).
 * The runner never throws: call sites always receive `{ok, status, data, error}`.
 */
import { apiFetch, readErrorDetail } from "./api.js";

export { readErrorDetail };

export class MutationFailure extends Error {
  constructor(message, { status = 0, detail = "", response = null } = {}) {
    super(message);
    this.name = "MutationFailure";
    this.status = status;
    this.detail = detail;
    this.response = response;
  }
}

/** Server `detail` when present, otherwise a labelled status fallback. */
export function mutationErrorMessage(label, status, detail) {
  if (detail) return String(detail);
  return `${label} failed (${status || "network error"})`;
}

async function readResponseData(response) {
  try {
    if (!response || typeof response.json !== "function") return null;
    return await response.json();
  } catch (_) {
    return null;
  }
}

function releaseControl(control, wasDisabled) {
  if (!control) return;
  control.disabled = Boolean(wasDisabled);
  if (typeof control.removeAttribute === "function") {
    control.removeAttribute("aria-busy");
  }
}

/**
 * Run one mutating request through the shared lifecycle.
 *
 * Options:
 * - `control`: optional button disabled + `aria-busy` while in flight.
 * - `successMessage`: text of the success toast (no toast when null).
 * - `undo`: `{label, onClick}` renders a sticky success toast with an action.
 * - `retry`: render a Retry action on the sticky error toast.
 * - `key`: toast dedupe key, also namespaced for the progress toast.
 */
export async function runMutation({
  label = "Request",
  path,
  options = {},
  fetchImpl = apiFetch,
  toastCenter = null,
  control = null,
  successMessage = null,
  errorMessage = null,
  showProgress = true,
  progressMessage = null,
  retry = false,
  undo = null,
  key = null,
} = {}) {
  const wasDisabled = control ? Boolean(control.disabled) : false;
  if (control) {
    control.disabled = true;
    if (typeof control.setAttribute === "function") {
      control.setAttribute("aria-busy", "true");
    }
  }

  let progressEntry = null;
  if (toastCenter && showProgress) {
    progressEntry = toastCenter.show({
      kind: "progress",
      title: progressMessage || `${label}…`,
      message: "",
      timeoutMs: 0,
      key: key ? `${key}:progress` : null,
    });
  }

  const retryArgs = {
    label,
    path,
    options,
    fetchImpl,
    toastCenter,
    control,
    successMessage,
    errorMessage,
    showProgress,
    progressMessage,
    retry: false,
    undo: null,
    key,
  };

  try {
    const response = await fetchImpl(path, options);
    if (!response || !response.ok) {
      const status = response ? response.status : 0;
      const detail = response ? await readErrorDetail(response) : "";
      throw new MutationFailure(
        errorMessage || mutationErrorMessage(label, status, detail),
        { status, detail, response }
      );
    }
    const data = await readResponseData(response);

    if (progressEntry) progressEntry.remove();
    if (toastCenter && (successMessage || undo)) {
      toastCenter.show({
        kind: "success",
        title: successMessage || `${label} complete`,
        message: "",
        timeoutMs: undo ? 0 : 6000,
        key,
        action:
          undo && undo.label
            ? { label: undo.label, onClick: undo.onClick }
            : null,
      });
    }
    return { ok: true, status: response.status, data, error: null };
  } catch (err) {
    if (progressEntry) progressEntry.remove();
    const error =
      err instanceof MutationFailure
        ? err
        : new MutationFailure(
            errorMessage || (err && err.message) || mutationErrorMessage(label, 0, ""),
            { status: 0, detail: "", response: null }
          );
    if (toastCenter) {
      toastCenter.show({
        kind: "error",
        title: `${label} failed`,
        message: error.message,
        timeoutMs: 0,
        key,
        action: retry
          ? {
              label: "Retry",
              onClick: () => {
                void runMutation(retryArgs);
              },
            }
          : null,
      });
    }
    return { ok: false, status: error.status || 0, data: null, error };
  } finally {
    releaseControl(control, wasDisabled);
  }
}
