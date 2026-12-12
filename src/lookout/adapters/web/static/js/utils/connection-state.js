/**
 * Connection-state machine behind the header pill and the timeline stale mark.
 *
 * `idle -> reconnecting -> live`; `failed()` yields reconnecting until the
 * consecutive-failure budget is spent, then offline. Only `opened()` claims
 * Live, and a browser `offline` event wins immediately.
 */
export const CONNECTION_LABELS = {
  live: "Live",
  reconnecting: "Reconnecting…",
  offline: "Offline",
};

export class ConnectionState {
  constructor({
    pill = null,
    isOnline = null,
    offlineAfter = 3,
    onRetry = null,
    onStateChange = null,
    state = "reconnecting",
  } = {}) {
    this.pill = pill;
    this.isOnline =
      isOnline ||
      (() =>
        typeof navigator === "undefined" || navigator.onLine !== false);
    this.offlineAfter = Number(offlineAfter) || 3;
    this.onRetry = onRetry;
    this.onStateChange = onStateChange;
    this.consecutiveFailures = 0;
    this.state = null;
    this._render(state);
  }

  _render(state) {
    this.state = state;
    if (this.pill) {
      this.pill.dataset.state = state;
      const text =
        CONNECTION_LABELS[state] || CONNECTION_LABELS.reconnecting;
      this.pill.textContent = text;
      // The header pill reports the event-feed health, not the camera stream:
      // scope it explicitly so its "Live/Reconnecting" words can never be read
      // as a per-card stream claim next to a tile's own state badge.
      this.pill.dataset.scope = "events";
      this.pill.setAttribute("aria-label", `Event feed: ${text}`);
      this.pill.hidden = state === "idle";
    }
    if (typeof this.onStateChange === "function") {
      this.onStateChange(state);
    }
  }

  /** A stream (re)connect is being attempted; not Live yet. */
  reconnecting() {
    this._render(this.isOnline() ? "reconnecting" : "offline");
  }

  /** The stream actually opened: the only path that may claim Live. */
  opened() {
    this.consecutiveFailures = 0;
    this._render("live");
  }

  /** A stream error or a failed reconnect attempt. */
  failed() {
    this.consecutiveFailures += 1;
    const exhausted = this.consecutiveFailures >= this.offlineAfter;
    this._render(exhausted || !this.isOnline() ? "offline" : "reconnecting");
  }

  /** The browser reports no network at all. */
  wentOffline() {
    this._render("offline");
  }

  /** The browser is back; reconnect rather than claiming Live. */
  wentOnline() {
    this.consecutiveFailures = 0;
    this._render("reconnecting");
    if (typeof this.onRetry === "function") this.onRetry();
  }

  /** No stream is expected (empty camera selection). */
  idle() {
    this._render("idle");
  }
}
