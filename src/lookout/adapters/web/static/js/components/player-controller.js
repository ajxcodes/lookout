/**
 * One shared playback controller for the single `#event-video` media element.
 *
 * It owns the mode/source-kind contract (`data-mode` + `data-source-kind` on
 * both the container and the surface), the seek slider + clock, play/pause
 * intent, speed/loop, mute/volume, download, and the keyboard navigation map.
 *
 * Every DOM element is injected by the app, so the controller stays drivable
 * by the dependency-free headless harness. It never traps focus: Tab is not
 * handled anywhere and the only focusable target is the injected surface.
 */
import { formatClock } from "../utils/playback-source.js";

const NAVIGATION_TAGS = ["INPUT", "BUTTON", "SELECT", "TEXTAREA", "A"];

/** Range resolution for `#player-seek`; the markup's `max` must match this. */
export const SEEK_RESOLUTION = 1000;
/** ArrowLeft/ArrowRight seek distance, in seconds. */
export const SEEK_KEY_STEP_SECONDS = 5;
/** ArrowUp/ArrowDown volume delta. */
export const VOLUME_KEY_STEP = 0.1;
/** Placeholder clock shown until recorded media reports its duration. */
const EMPTY_CLOCK = "0:00";
const EMPTY_TIME_LABEL = `${EMPTY_CLOCK} / ${EMPTY_CLOCK}`;
const EMPTY_VALUE_TEXT = `${EMPTY_CLOCK} of ${EMPTY_CLOCK}`;

export class PlayerController {
  constructor({
    video = null,
    container = null,
    surface = null,
    seekGroup = null,
    seekInput = null,
    timeLabel = null,
    onTimeUpdate = null,
    onPlayStateChange = null,
    dialogOpen = null,
  } = {}) {
    this.video = video;
    this.container = container;
    this.surface = surface;
    this.seekGroup = seekGroup;
    this.seekInput = seekInput;
    this.timeLabel = timeLabel;
    this.onTimeUpdate = onTimeUpdate;
    this.onPlayStateChange = onPlayStateChange;
    this.dialogOpen = dialogOpen;

    this.mode = "live";
    this.sourceKind = "live";
    this.seekable = true;
    this.boundDurationSeconds = null;
    this.downloadUrl = null;
    this.downloadName = null;
    this.speed = 1;
    this.loop = false;
    this._dragging = false;

    this._handlers = {
      timeupdate: () => {
        if (!this._dragging) this._renderSeek();
        if (typeof this.onTimeUpdate === "function") {
          this.onTimeUpdate(this.currentTime, this.duration);
        }
      },
      durationchange: () => this._renderSeek(),
      seeked: () => this._renderSeek(),
      play: () => {
        this._renderSeek();
        if (typeof this.onPlayStateChange === "function") this.onPlayStateChange(true);
      },
      pause: () => {
        this._renderSeek();
        if (typeof this.onPlayStateChange === "function") this.onPlayStateChange(false);
      },
      volumechange: () => this._renderSeek(),
    };
    this._seekHandlers = {
      pointerdown: () => {
        this._dragging = true;
      },
      input: () => {
        this._dragging = true;
        this.seekFraction(Number(this.seekInput && this.seekInput.value) / SEEK_RESOLUTION);
      },
      change: () => {
        this.seekFraction(Number(this.seekInput && this.seekInput.value) / SEEK_RESOLUTION);
        this._dragging = false;
      },
    };

    this._syncSeekGeometry();
    this._bind();
    this._renderSeek();
  }

  /** Keep the slider's range in lockstep with `SEEK_RESOLUTION`. */
  _syncSeekGeometry() {
    if (!this.seekInput || typeof this.seekInput.setAttribute !== "function") return;
    this.seekInput.setAttribute("min", "0");
    this.seekInput.setAttribute("max", String(SEEK_RESOLUTION));
    this.seekInput.setAttribute("step", "1");
  }

  _bind() {
    if (this.video && typeof this.video.addEventListener === "function") {
      Object.entries(this._handlers).forEach(([type, handler]) => {
        this.video.addEventListener(type, handler);
      });
    }
    if (this.seekInput && typeof this.seekInput.addEventListener === "function") {
      Object.entries(this._seekHandlers).forEach(([type, handler]) => {
        this.seekInput.addEventListener(type, handler);
      });
    }
  }

  _stampAttribute(element, attribute, value) {
    if (!element) return;
    if (typeof element.setAttribute === "function") element.setAttribute(attribute, value);
    if (element.dataset) {
      const key = attribute.replace(/^data-/, "").replace(/-([a-z])/g, (_, char) => char.toUpperCase());
      element.dataset[key] = value;
    }
  }

  _stamp(attribute, value) {
    this._stampAttribute(this.container, attribute, value);
    this._stampAttribute(this.surface, attribute, value);
  }

  _renderSeek() {
    const duration = this.duration;
    const current = this.currentTime;
    const ratio = Number.isFinite(duration) && duration > 0
      ? Math.min(1, Math.max(0, current / duration))
      : 0;
    if (this.seekInput) {
      this.seekInput.value = String(Math.round(ratio * SEEK_RESOLUTION));
      this.seekInput.setAttribute("aria-valuetext", `${formatClock(current)} of ${formatClock(duration)}`);
    }
    if (this.timeLabel) {
      this.timeLabel.textContent = `${formatClock(current)} / ${formatClock(duration)}`;
    }
  }

  setMode(mode) {
    const next = mode === "live" ? "live" : "event";
    if (next === "live" && this.sourceKind !== "live") this.sourceKind = "live";
    if (next === "event" && this.sourceKind === "live") this.sourceKind = "event";
    this.mode = next;
    this._stamp("data-mode", next);
    this._stamp("data-source-kind", this.sourceKind);
    if (next === "live") {
      if (this.seekInput) {
        this.seekInput.value = "0";
        this.seekInput.setAttribute("aria-valuetext", EMPTY_VALUE_TEXT);
      }
      if (this.timeLabel) this.timeLabel.textContent = EMPTY_TIME_LABEL;
    } else {
      this._renderSeek();
    }
    return next;
  }

  setSourceKind(kind) {
    const allowed = ["event", "segment", "story", "live"];
    this.sourceKind = allowed.includes(kind) ? kind : "event";
    this._stamp("data-source-kind", this.sourceKind);
    return this.sourceKind;
  }

  setSeekable(seekable) {
    this.seekable = Boolean(seekable);
    if (this.seekGroup) this.seekGroup.hidden = !this.seekable;
    if (this.seekInput) this.seekInput.disabled = !this.seekable;
    this._renderSeek();
    return this.seekable;
  }

  setDownloadTarget(url, filename) {
    this.downloadUrl = url || null;
    this.downloadName = filename || null;
  }

  bindRecorded({ durationSeconds = null } = {}) {
    this.boundDurationSeconds = Number.isFinite(Number(durationSeconds)) ? Number(durationSeconds) : null;
    this.seekable = true;
    this._renderSeek();
  }

  clearRecorded() {
    if (!this.video) return;
    this.pause();
    if (this.mode !== "live" && !this.video.srcObject) {
      if (typeof this.video.removeAttribute === "function") {
        this.video.removeAttribute("src");
        this.video.removeAttribute("poster");
      } else {
        this.video.src = "";
      }
      if (typeof this.video.load === "function") this.video.load();
    }
    this.downloadUrl = null;
    this.downloadName = null;
    this.boundDurationSeconds = null;
    this._renderSeek();
  }

  attachLive() {
    this.setMode("live");
    this.setSourceKind("live");
  }

  detachLive() {
    if (this.isLive()) this.setMode("event");
  }

  play() {
    if (!this.video) return false;
    const promise = this.video.play();
    if (promise && typeof promise.catch === "function") promise.catch(() => {});
    return true;
  }

  pause() {
    if (!this.video) return false;
    this.video.pause();
    return true;
  }

  setPaused(paused) {
    if (paused) return this.pause();
    if (this.video && (this.video.src || this.video.srcObject)) return this.play();
    return false;
  }

  togglePause() {
    if (!this.video) return false;
    return this.video.paused ? this.play() : this.pause();
  }

  seek(seconds) {
    const duration = this.duration;
    if (!this.isRecorded() || !this.seekable || !Number.isFinite(duration) || duration <= 0) {
      return null;
    }
    const next = Math.min(duration, Math.max(0, Number(seconds) || 0));
    this.video.currentTime = next;
    this._renderSeek();
    return next;
  }

  seekBy(delta) {
    const duration = Number(this.video && this.video.duration) || Number(this.boundDurationSeconds) || NaN;
    if (!this.isRecorded() || !this.seekable || !Number.isFinite(duration) || duration <= 0) return null;
    const from = Number(this.video && this.video.currentTime) || 0;
    const next = Math.min(duration, Math.max(0, from + Number(delta || 0)));
    this.video.currentTime = next;
    this._renderSeek();
    return next;
  }

  seekFraction(fraction) {
    const duration = this.duration;
    if (!Number.isFinite(duration) || duration <= 0) return null;
    const ratio = Math.min(1, Math.max(0, Number(fraction) || 0));
    return this.seek(ratio * duration);
  }

  seekToStart() {
    return this.seek(0);
  }

  seekToEnd() {
    return this.seek(this.duration);
  }

  setSpeed(rate) {
    if (!this.isRecorded() || !this.seekable) return false;
    const next = Number(rate);
    if (!Number.isFinite(next) || next <= 0) return false;
    this.speed = next;
    if (this.video) this.video.playbackRate = next;
    return true;
  }

  setLoop(on) {
    if (!this.isRecorded() || !this.seekable) return false;
    this.loop = Boolean(on);
    if (this.video) this.video.loop = this.loop;
    return this.loop;
  }

  toggleLoop() {
    if (!this.isRecorded() || !this.seekable) return false;
    return this.setLoop(!(this.video && this.video.loop));
  }

  setMuted(on) {
    if (this.video) this.video.muted = Boolean(on);
    return Boolean(on);
  }

  toggleMuted() {
    if (!this.video) return false;
    return this.setMuted(!this.video.muted);
  }

  setVolume(value) {
    if (!this.video) return null;
    const next = Math.min(1, Math.max(0, Number(value) || 0));
    this.video.volume = next;
    return next;
  }

  nudgeVolume(delta) {
    const from = Number.isFinite(Number(this.video && this.video.volume))
      ? Number(this.video.volume)
      : 1;
    return this.setVolume(from + Number(delta || 0));
  }

  download() {
    if (!this.isRecorded() || !this.seekable || !this.downloadUrl) return false;
    const doc = (this.video && this.video.ownerDocument) || null;
    if (!doc || typeof doc.createElement !== "function") return false;
    const anchor = doc.createElement("a");
    anchor.href = this.downloadUrl;
    anchor.download = this.downloadName || "clip.mp4";
    if (doc.body) doc.body.appendChild(anchor);
    anchor.click();
    if (doc.body) doc.body.removeChild(anchor);
    return true;
  }

  get currentTime() {
    const value = Number(this.video && this.video.currentTime);
    return Number.isFinite(value) ? value : 0;
  }

  get duration() {
    const value = Number(this.video && this.video.duration);
    if (Number.isFinite(value) && value > 0) return value;
    const bound = Number(this.boundDurationSeconds);
    return Number.isFinite(bound) && bound > 0 ? bound : 0;
  }

  isLive() {
    return this.mode === "live";
  }

  isRecorded() {
    return !this.isLive();
  }

  isPlayable() {
    return Boolean(this.video && (this.video.srcObject || this.video.src));
  }

  handleNavigationKey(event) {
    if (!event || event.defaultPrevented) return;
    const tag = event.target && event.target.tagName ? event.target.tagName : "";
    if (NAVIGATION_TAGS.includes(tag)) return;
    if (this.dialogOpen && this.dialogOpen()) return;
    if (event.target && event.target.id === "player-story-panel") return;
    switch (event.key) {
      case "ArrowLeft":
      case "ArrowRight":
      case "Home":
      case "End":
        if (this.isLive()) return;
        event.preventDefault();
        if (event.key === "ArrowLeft") this.seekBy(-SEEK_KEY_STEP_SECONDS);
        else if (event.key === "ArrowRight") this.seekBy(SEEK_KEY_STEP_SECONDS);
        else if (event.key === "Home") this.seekToStart();
        else this.seekToEnd();
        break;
      case "ArrowUp":
        event.preventDefault();
        this.nudgeVolume(VOLUME_KEY_STEP);
        break;
      case "ArrowDown":
        event.preventDefault();
        this.nudgeVolume(-VOLUME_KEY_STEP);
        break;
      default:
        return;
    }
  }

  destroy() {
    if (this.video && typeof this.video.removeEventListener === "function") {
      Object.entries(this._handlers).forEach(([type, handler]) => {
        this.video.removeEventListener(type, handler);
      });
    }
    if (this.seekInput && typeof this.seekInput.removeEventListener === "function") {
      Object.entries(this._seekHandlers).forEach(([type, handler]) => {
        this.seekInput.removeEventListener(type, handler);
      });
    }
    this.video = null;
    this.container = null;
    this.surface = null;
    this.seekGroup = null;
    this.seekInput = null;
    this.timeLabel = null;
  }
}
