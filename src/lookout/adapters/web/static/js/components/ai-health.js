/**
 * Dismissible AI cascade degradation banner.
 *
 * The banner identity is a content signature (sorted degraded tiers + mode +
 * serving tier), not a boolean: dismissing one failure set keeps it hidden
 * while a new failure set re-alerts. A healthy payload hides the banner and
 * clears the stored dismissal so the next degradation is visible again.
 */

export const AI_DEGRADED_STORAGE_KEY = "lookout_ai_degraded_dismissed";
export const AI_DEGRADED_MESSAGE = "AI degraded — using offline heuristics";

function defaultStorage() {
  try {
    return globalThis.localStorage || null;
  } catch (_) {
    return null;
  }
}

export class AiHealthBanner {
  constructor({ banner, text, dismissButton, storage } = {}) {
    this.banner = banner || null;
    this.text = text || null;
    this.dismissButton = dismissButton || null;
    this.storage = storage === undefined ? defaultStorage() : storage;
    this.signature = null;
    if (this.dismissButton) {
      this.dismissButton.addEventListener("click", () => this.dismiss());
    }
  }

  static signature(ai) {
    const tiers = Array.isArray(ai?.degraded_tiers)
      ? [...ai.degraded_tiers].sort().join(",")
      : "";
    return `${tiers}|${ai?.mode || ""}|${ai?.serving_tier || ""}`;
  }

  _read() {
    if (!this.storage || typeof this.storage.getItem !== "function") return null;
    try {
      return this.storage.getItem(AI_DEGRADED_STORAGE_KEY);
    } catch (_) {
      return null;
    }
  }

  _write(signature) {
    if (!this.storage || typeof this.storage.setItem !== "function") return;
    try {
      this.storage.setItem(AI_DEGRADED_STORAGE_KEY, signature);
    } catch (_) {
      // Storage can be unavailable (private mode); the banner still works.
    }
  }

  _clear() {
    if (!this.storage || typeof this.storage.removeItem !== "function") return;
    try {
      this.storage.removeItem(AI_DEGRADED_STORAGE_KEY);
    } catch (_) {
      // Ignore storage failures.
    }
  }

  _show(message) {
    if (this.text) this.text.textContent = message;
    if (this.banner) this.banner.hidden = false;
  }

  _hide() {
    if (this.banner) this.banner.hidden = true;
  }

  update(payload) {
    const ai = payload && payload.checks ? payload.checks.ai : null;
    if (!ai || !ai.degraded) {
      this.signature = null;
      this._hide();
      this._clear();
      return;
    }
    const signature = AiHealthBanner.signature(ai);
    this.signature = signature;
    if (this._read() === signature) {
      this._hide();
      return;
    }
    this._show(ai.message || AI_DEGRADED_MESSAGE);
  }

  dismiss() {
    if (this.signature) this._write(this.signature);
    this._hide();
  }
}
