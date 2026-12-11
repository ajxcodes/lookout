/**
 * Shared manual-capture controller used by both the Live Grid and Focus view.
 *
 * One instance owns per-camera capture state. Subscribers render disabled
 * controls and a decreasing clip countdown; the injected ToastCenter renders
 * success previews/download links and failure details.
 */
import { apiFetch } from "../utils/api.js";
import { resolveUrl } from "../utils/url.js";

const IDLE_STATE = { status: "idle", kind: null, remaining: 0 };

export class CaptureController {
  constructor({
    fetchImpl = apiFetch,
    toastCenter = null,
    setIntervalRef = (...args) => globalThis.setInterval(...args),
    clearIntervalRef = (...args) => globalThis.clearInterval(...args),
    now = () => Date.now(),
  } = {}) {
    this.fetchImpl = fetchImpl;
    this.toastCenter = toastCenter;
    this.setIntervalRef = setIntervalRef;
    this.clearIntervalRef = clearIntervalRef;
    this.now = now;
    this.states = new Map();
    this.listeners = new Set();
  }

  stateFor(cameraId) {
    return this.states.get(cameraId) || { ...IDLE_STATE };
  }

  isBusy(cameraId) {
    return this.stateFor(cameraId).status !== "idle";
  }

  subscribe(listener) {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  _setState(cameraId, patch) {
    this.states.set(cameraId, { ...this.stateFor(cameraId), ...patch });
    this._emit(cameraId);
  }

  _emit(cameraId) {
    const state = this.stateFor(cameraId);
    this.listeners.forEach((listener) => {
      try {
        listener(cameraId, state);
      } catch (_) {
        // A broken subscriber must not abort the capture.
      }
    });
  }

  async capture(cameraId, kind, { duration } = {}) {
    if (this.isBusy(cameraId)) return null;
    const seconds = Number(duration) > 0 ? Number(duration) : 10.0;
    let timer = null;

    if (kind === "clip") {
      let remaining = Math.max(1, Math.ceil(seconds));
      this._setState(cameraId, { status: "clip", kind, remaining });
      timer = this.setIntervalRef(() => {
        remaining -= 1;
        if (remaining > 0) {
          this._setState(cameraId, { remaining });
        } else {
          remaining = 0;
          this._setState(cameraId, { status: "processing", remaining: 0 });
          if (timer !== null) {
            this.clearIntervalRef(timer);
            timer = null;
          }
        }
      }, 1000);
    } else {
      this._setState(cameraId, { status: "snapshot", kind, remaining: 0 });
    }

    try {
      const endpoint =
        kind === "clip"
          ? `api/cameras/${encodeURIComponent(cameraId)}/record`
          : `api/cameras/${encodeURIComponent(cameraId)}/snapshot`;
      const options = {
        method: "POST",
        headers: { "Content-Type": "application/json" },
      };
      if (kind === "clip") options.body = JSON.stringify({ duration: seconds });

      const response = await this.fetchImpl(endpoint, options);
      let data = {};
      try {
        data = await response.json();
      } catch (_) {
        data = {};
      }
      if (!response.ok) {
        const detail = (data && data.detail) || `Capture failed (${response.status})`;
        throw new Error(detail);
      }
      this._showSuccess(cameraId, kind, data);
      return data;
    } catch (err) {
      this._showError(kind, err);
      return null;
    } finally {
      if (timer !== null) {
        this.clearIntervalRef(timer);
        timer = null;
      }
      this._setState(cameraId, { ...IDLE_STATE });
    }
  }

  _showSuccess(cameraId, kind, data) {
    if (!this.toastCenter) return;
    const event = (data && data.event) || {};
    const snapshot = event.snapshot_url || event.snapshot_uri || "";
    const media = event.media_uri || "";
    if (kind === "clip") {
      const videoUrl = media ? resolveUrl(media) : null;
      this.toastCenter.show({
        kind: "success",
        title: "Clip recorded",
        message: event.summary || `Manual clip on camera ${cameraId}`,
        previewUrl: videoUrl || (snapshot ? resolveUrl(snapshot) : null),
        previewKind: videoUrl ? "video" : "image",
        videoUrl,
        downloadUrl: videoUrl || (snapshot ? resolveUrl(snapshot) : null),
        filename: `${cameraId}_clip.mp4`,
      });
      return;
    }
    const preview = snapshot ? resolveUrl(snapshot) : null;
    this.toastCenter.show({
      kind: "success",
      title: "Snapshot captured",
      message: event.summary || `Manual snapshot on camera ${cameraId}`,
      previewUrl: preview,
      previewKind: "image",
      downloadUrl: preview,
      filename: `${cameraId}_snapshot.jpg`,
    });
  }

  _showError(kind, err) {
    if (!this.toastCenter) return;
    this.toastCenter.show({
      kind: "error",
      title: kind === "clip" ? "Clip failed" : "Snapshot failed",
      message: (err && err.message) || "Capture failed",
    });
  }
}
