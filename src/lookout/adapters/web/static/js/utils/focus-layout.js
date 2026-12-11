/**
 * Pure focus-view layout policy.
 *
 * Dependency-free by design: no DOM, no timers, no network. The two decisions
 * this issue adds -- "is there audible signal?" and "should the acoustic panel
 * take layout height?" -- are pure functions of observations and an injected
 * clock, so the node harness can assert them without a browser.
 */

export const AUDIBILITY_FLOOR_DB = -55; // dBFS; below this a frame is noise, not audio
export const ACOUSTIC_SILENCE_MS = 1200; // release delay before auto-collapse

/** True only when an analyser produced frames AND the level is above the floor. */
export function isAudible({ hasSignal, db } = {}, floor = AUDIBILITY_FLOOR_DB) {
  return Boolean(hasSignal) && Number(db) > floor;
}

/**
 * Asymmetric hysteresis: immediate attack, delayed release. `observe()` is
 * called once per animation frame, so no timer is needed and the decision is a
 * pure function of (observations, clock). Returns "audible" | "silent".
 */
export class SilenceLatch {
  constructor({ silenceMs = ACOUSTIC_SILENCE_MS, floor = AUDIBILITY_FLOOR_DB } = {}) {
    this.silenceMs = Number(silenceMs);
    this.floor = Number(floor);
    this.state = "silent";
    this.pendingSince = null;
  }

  reset() {
    this.state = "silent";
    this.pendingSince = null;
    return this.state;
  }

  observe(observation, nowMs = 0) {
    const now = Number(nowMs) || 0;
    if (isAudible(observation, this.floor)) {
      // Attack is immediate: one loud frame is enough to call it audible.
      this.state = "audible";
      this.pendingSince = null;
      return this.state;
    }
    if (this.state === "silent") {
      this.pendingSince = null;
      return this.state;
    }
    // Release is delayed: stay audible for the whole silence window. Repeated
    // identical observations must not restart the window.
    if (this.pendingSince === null) {
      this.pendingSince = now;
      return this.state;
    }
    if (now - this.pendingSince >= this.silenceMs) {
      this.state = "silent";
      this.pendingSince = null;
    }
    return this.state;
  }
}

function normaliseAcousticMode(mode) {
  return mode === "overlay" || mode === "below" || mode === "hidden" ? mode : "below";
}

/**
 * The presentation contract: user override > explicit hidden > signal > silence.
 * mode is normalised to overlay|below|hidden (unknown -> "below").
 */
export function resolveAcousticPresentation({ mode, userOverridden, audible } = {}) {
  const normalised = normaliseAcousticMode(mode);
  if (normalised === "hidden") {
    return { mode: normalised, collapsed: true, reason: "mode" };
  }
  if (userOverridden) {
    return { mode: normalised, collapsed: false, reason: "user" };
  }
  if (audible) {
    return { mode: normalised, collapsed: false, reason: "signal" };
  }
  return { mode: normalised, collapsed: true, reason: "silence" };
}
