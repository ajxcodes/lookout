/**
 * One explicit state machine for a live tile / focus player.
 *
 * Dependency-free (no DOM, no network), shared by LiveGrid and LivePlayer so
 * the grid tile and the focus player cannot drift apart. The module owns the
 * four legitimate visual states and the only surface invariant:
 *
 *   live  -> the <video> surface is shown, the snapshot overlay is hidden
 *   other -> the snapshot overlay is shown, the <video> surface is hidden
 *
 * A tile can therefore never end up with both surfaces hidden (the #196 black
 * tile), and "Live" can never be claimed before real frames exist.
 */

import { LIVE_MAX_ATTEMPTS, retryDelayForAttempt } from "./live-health.js";

export const TileState = Object.freeze({
  CONNECTING: "connecting",
  LIVE: "live",
  SNAPSHOT_FALLBACK: "snapshotFallback",
  UNAVAILABLE: "unavailable",
});

export const TILE_STATES = Object.values(TileState);

export const TILE_STATE_BADGES = Object.freeze({
  connecting: "Connecting",
  live: "Live",
  snapshotFallback: "Snapshot",
  unavailable: "Offline",
});

/** Badge text for a state; unknown states degrade to "Connecting", never "Live". */
export function tileStateBadge(state) {
  return TILE_STATE_BADGES[state] || TILE_STATE_BADGES[TileState.CONNECTING];
}

/**
 * The three *public* stream states a card may expose. They are a projection of
 * the four internal reducer states, never a fifth reducer state: one card owns
 * exactly one authoritative state at a time, and `Live` is only ever paired
 * with `live`.
 */
export const STREAM_STATES = Object.freeze(["live", "reconnecting", "offline"]);

/** Map a reducer state onto its single public stream state. */
export function streamStateForTileState(state) {
  if (state === TileState.LIVE) return "live";
  if (state === TileState.UNAVAILABLE) return "offline";
  return "reconnecting";
}

/** The single surface-invariant: live shows video, every other state shows the overlay. */
export function surfacesForState(state) {
  const live = state === TileState.LIVE;
  return { video: live, overlay: !live };
}

/** Fallback drawdown: exhausted budget becomes "unavailable", else "snapshotFallback". */
export function fallbackStateForAttempts(attempts, maxAttempts = LIVE_MAX_ATTEMPTS) {
  return (Number(attempts) || 0) >= maxAttempts
    ? TileState.UNAVAILABLE
    : TileState.SNAPSHOT_FALLBACK;
}

export class LiveTileStateMachine {
  constructor({
    apply,
    canGoLive = () => true,
    initialState = TileState.CONNECTING,
    maxAttempts = LIVE_MAX_ATTEMPTS,
    retryDelay = retryDelayForAttempt,
  }) {
    if (typeof apply !== "function") {
      throw new Error("LiveTileStateMachine requires an apply callback");
    }
    this._apply = apply;
    this._canGoLive = canGoLive;
    this._state = initialState;
    this._attempts = 0;
    this._attemptId = 0;
    this._maxAttempts = maxAttempts;
    this._retryDelay = retryDelay;
  }

  get state() {
    return this._state;
  }

  get attempts() {
    return this._attempts;
  }

  set attempts(value) {
    const next = Math.floor(Number(value) || 0);
    this._attempts = next < 0 ? 0 : next;
  }

  /**
   * Start a new attempt epoch. Returns a monotonic token, or null when the
   * automatic budget is spent. A user-initiated attempt (automatic: false)
   * always starts with a fresh budget.
   */
  beginAttempt({ automatic = false } = {}) {
    if (automatic && this._attempts >= this._maxAttempts) return null;
    if (!automatic) this._attempts = 0;
    this._attempts += 1;
    this._attemptId += 1;
    return this._attemptId;
  }

  /** True while the token still owns the tile (a newer attempt has not started). */
  isCurrent(token) {
    return token === this._attemptId;
  }

  /**
   * The only path into "live". Refuses a stale token or a tile without real
   * frames. A repeated call while already live is a no-op transition, so a
   * timeupdate every 250 ms cannot keep re-arming the stable-budget timer.
   */
  markLive(token) {
    if (!this.isCurrent(token)) return false;
    if (!this._canGoLive()) return false;
    if (this._state === TileState.LIVE) return true;
    this.transition(TileState.LIVE);
    return true;
  }

  /**
   * Record a failed attempt. A stale token is ignored; otherwise the tile
   * transitions to snapshotFallback (or unavailable once the budget is spent)
   * and the bounded retry delay is returned for the caller to schedule.
   */
  fail(token, reason) {
    if (!this.isCurrent(token)) {
      return { state: this._state, ignored: true, retryDelay: null };
    }
    const next = fallbackStateForAttempts(this._attempts, this._maxAttempts);
    this.transition(next, { reason });
    const delay = next === TileState.UNAVAILABLE ? null : this._retryDelay(this._attempts);
    return { state: next, reason, retryDelay: delay };
  }

  /** Return to the idle snapshot state with a fresh automatic budget. */
  reset() {
    this._attempts = 0;
    this._attemptId += 1;
    this.transition(TileState.SNAPSHOT_FALLBACK, { reason: "" });
  }

  /** The only writer of `_state` and the only caller of `apply()`. */
  transition(next, detail = {}) {
    if (!TILE_STATES.includes(next)) {
      throw new Error(`unknown tile state: ${next}`);
    }
    this._state = next;
    this._apply(next, detail);
  }
}
