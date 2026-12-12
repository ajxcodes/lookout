/**
 * Resilient, cross-browser WebRTC, MSE, and Snapshot Live Player component.
 */
import { resolveUrl } from "../utils/url.js";
import {
  isLiveHttpFailure,
  LIVE_MEDIA_READY_TIMEOUT_MS,
  LIVE_RECONNECT_GRACE_MS,
  LIVE_STABLE_RESET_MS,
  liveUnavailableMessage,
  retryDelayForAttempt,
  SNAPSHOT_FALLBACK_POLL_MS,
} from "../utils/live-health.js";
import {
  LiveTileStateMachine,
  streamStateForTileState,
  surfacesForState,
  TileState,
  tileStateBadge,
} from "../utils/live-tile-state.js";
import {
  formatClockTime,
  formatClockTitle,
  formatLocalClockTitle,
} from "../utils/timezone.js";

function resolveWsUrl(path) {
  if (!path) return path;
  if (path.startsWith("ws://") || path.startsWith("wss://")) {
    return path;
  }
  const resolved = resolveUrl(path);
  const wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
  if (resolved.startsWith("http://")) {
    return "ws://" + resolved.slice("http://".length);
  }
  if (resolved.startsWith("https://")) {
    return "wss://" + resolved.slice("https://".length);
  }
  const host = window.location.host;
  const clean = resolved.startsWith("/") ? resolved : "/" + resolved;
  return `${wsProto}//${host}${clean}`;
}

/** Node timers keep a process alive; browser timers ignore unref(). */
function unrefTimer(timer) {
  if (timer && typeof timer.unref === "function") timer.unref();
  return timer;
}

export class LivePlayer {
  constructor({ videoElement, overlayElement, onLiveStateChange }) {
    this.video = videoElement;
    this.overlay = overlayElement;
    this.videoContainer = document.getElementById("video-container");
    this.startBtn = document.getElementById("start-live-btn");
    this.statusBadge = document.getElementById("live-status-badge");
    this.onLiveStateChange = onLiveStateChange;
    this.peerConnection = null;
    this.websocket = null;
    this.activeCamera = null;
    this.isLive = false;
    this.state = TileState.SNAPSHOT_FALLBACK;
    this.iceCandidateQueue = [];
    this.hasRemoteDescription = false;
    this.snapshotInterval = null;
    this.durationBadge = document.getElementById("live-duration-badge");
    this.durationTimer = document.getElementById("live-duration-timer");
    this.sessionStartTime = null;
    this.durationInterval = null;
    // Pause/mute act on the existing video element only. WebRTC is never torn
    // down, so resuming is instant and the connection keeps its state.
    this.paused = false;
    this.muted = true; // live tiles/players start muted
    this.unavailableStatusEl = document.getElementById("live-unavailable-status");
    this._attemptToken = null;
    this._fallbackHandledToken = null;
    this._lastFailureReason = "";
    // True only while the live transport itself owns the element's `src`
    // (MP4 fallback). Recorded playback must survive live teardown.
    this._liveSrcAttached = false;
    this.liveRetryTimer = null;
    this.mediaReadyTimer = null;
    this.graceTimer = null;
    // The 15 s signalling timeout is owned on the instance so onclose and
    // teardown can cancel it without the closure's local id.
    this.signalingTimer = null;
    this.graceBaselineTime = 0;

    this.machine = new LiveTileStateMachine({
      apply: (state, detail) => this._applyFocusState(state, detail),
      canGoLive: () => this._mediaReady(),
      initialState: TileState.SNAPSHOT_FALLBACK,
    });
  }

  /** Bounded-retry budget lives in the machine; app.js keeps its old setter. */
  get liveAttempts() {
    return this.machine.attempts;
  }

  set liveAttempts(value) {
    this.machine.attempts = value;
  }

  setCamera(camera) {
    this.stopLive();
    this.activeCamera = camera;
    this.liveAttempts = 0;
    this.showSnapshotFallback();
  }

  _clearRetryTimer() {
    if (this.liveRetryTimer) {
      clearTimeout(this.liveRetryTimer);
      this.liveRetryTimer = null;
    }
  }

  _clearMediaReadyTimer() {
    if (this.mediaReadyTimer) {
      clearTimeout(this.mediaReadyTimer);
      this.mediaReadyTimer = null;
    }
  }

  _clearGrace() {
    if (this.graceTimer) {
      clearTimeout(this.graceTimer);
      this.graceTimer = null;
    }
  }

  _clearSignalingTimer() {
    if (this.signalingTimer) {
      clearTimeout(this.signalingTimer);
      this.signalingTimer = null;
    }
  }

  _mediaReady() {
    return Boolean(
      this.video &&
        (this.video.videoWidth > 0 ||
          (this.video.readyState >= 2 && this.video.currentTime > 0))
    );
  }

  /** True only when a live video with real dimensions is attached. Pause and
   *  mute buttons use this to avoid pretending to act on a snapshot. */
  hasPlayableMedia() {
    return Boolean(this.isLive && this._mediaReady());
  }

  _ensureUnavailableStatus() {
    if (!this.overlay) return null;
    let el = this.unavailableStatusEl;
    if (!el || !el.isConnected || !this.overlay.contains(el)) {
      el = document.createElement("div");
      el.className = "live-unavailable-status";
      el.id = "live-unavailable-status";
      el.setAttribute("role", "status");
      this.overlay.appendChild(el);
      this.unavailableStatusEl = el;
    }
    return el;
  }

  _applyFocusState(next, detail = {}) {
    this.state = next;
    this.isLive = next === TileState.LIVE;
    const surfaces = surfacesForState(next);

    // app.js reads liveVideo.style.display to decide whether the active live
    // video is attached, so this applier keeps the same display contract as
    // the single writer of both surfaces.
    if (this.video) this.video.style.display = surfaces.video ? "block" : "none";
    if (this.overlay) this.overlay.style.display = surfaces.overlay ? "flex" : "none";

    if (this.statusBadge) {
      this.statusBadge.dataset.state = next;
      this.statusBadge.textContent = tileStateBadge(next);
    }
    if (this.videoContainer) {
      // Mirror the same single stream vocabulary that the grid tiles expose.
      this.videoContainer.dataset.streamState = streamStateForTileState(next);
    }

    const retryVisible =
      next === TileState.SNAPSHOT_FALLBACK || next === TileState.UNAVAILABLE;
    // An un-started tile is not a failure: without a reason and with a fresh
    // budget it keeps the plain "Start Live" affordance and never claims the
    // stream is unavailable.
    const idleStart = retryVisible && this.machine.attempts === 0 && !detail.reason;
    const statusVisible = retryVisible && !idleStart;
    if (this.startBtn) {
      this.startBtn.disabled = next === TileState.CONNECTING;
      if (next === TileState.CONNECTING) {
        this.startBtn.textContent = "⏳ Connecting Live Stream...";
        this.startBtn.setAttribute("aria-label", "Connecting live stream");
        this.startBtn.title = "Connecting live stream";
      } else if (retryVisible) {
        if (idleStart) {
          this.startBtn.textContent = "▶ Start Live Stream";
        } else {
          this.startBtn.textContent = "↻ Retry live";
        }
        this.startBtn.setAttribute(
          "aria-label",
          idleStart ? "Start live stream" : "Retry live stream"
        );
        this.startBtn.title = idleStart
          ? "Start live stream"
          : "Live unavailable — retry the live stream";
      }
    }

    if (statusVisible) {
      const statusEl = this._ensureUnavailableStatus();
      if (statusEl) {
        statusEl.hidden = false;
        statusEl.textContent = liveUnavailableMessage(this.activeCamera, detail.reason || "");
      }
    } else if (this.unavailableStatusEl) {
      this.unavailableStatusEl.hidden = true;
    }
    if (this.overlay) {
      this.overlay.dataset.liveUnavailable = String(statusVisible);
      if (detail.reason) this.overlay.dataset.liveFallbackReason = detail.reason;
      else delete this.overlay.dataset.liveFallbackReason;
    }

    if (next === TileState.LIVE) {
      this._clearGrace();
      this.stopSnapshotPolling();
    } else {
      this.stopDurationTimer();
    }
    if (this.onLiveStateChange) {
      this.onLiveStateChange(this.isLive, {
        unavailable: statusVisible,
        reason: detail.reason || "",
      });
    }
  }

  _shouldShowTimestampOverlay() {
    if (!this.activeCamera) return false;
    if (this.activeCamera.timestamp_overlay === false) return false;
    return (
      this.activeCamera.provider_badge === "ring" ||
      this.activeCamera.camera_type === "ring" ||
      this.activeCamera.timestamp_overlay === true
    );
  }

  /**
   * Enter the graceful snapshot fallback. When called with a failure reason it
   * exposes the "Live unavailable — showing snapshot" status, flips the start
   * button into a Retry live control, and schedules at most LIVE_MAX_ATTEMPTS
   * bounded automatic retries (increasing delay) for stream 5xx / no-media.
   */
  showSnapshotFallback(reason = "", { scheduleRetry = true } = {}) {
    const why = typeof reason === "string" ? reason : "unknown";
    if (why && this._lastFailureReason === why && this.state !== TileState.LIVE) return;
    if (why) this._lastFailureReason = why;
    const token = this._attemptToken;
    if (token !== null && token !== undefined && this.machine.isCurrent(token)) {
      this._fallbackForAttempt(token, why, { scheduleRetry });
      return;
    }
    this.machine.transition(TileState.SNAPSHOT_FALLBACK, { reason: why });
    this._clearRetryTimer();
    this._clearMediaReadyTimer();
    if (this.activeCamera && this.overlay) {
      const snapUrl = resolveUrl(
        `/api/cameras/${encodeURIComponent(this.activeCamera.id)}/snapshot?t=${Date.now()}`
      );
      this.overlay.style.backgroundImage = `url("${snapUrl}")`;
    }
  }

  _fallbackForAttempt(token, reason, { scheduleRetry = true } = {}) {
    if (!this.machine.isCurrent(token)) return;
    const why = typeof reason === "string" && reason ? reason : "unknown";
    console.warn(`Focus live stream fell back to snapshots: ${why}`);
    this._teardownFocusAttempt();
    const outcome = this.machine.fail(token, why);
    if (outcome.ignored) return;
    if (this.overlay) this.overlay.dataset.liveFallbackReason = why;
    if (this.activeCamera && this.overlay) {
      const snapUrl = resolveUrl(
        `/api/cameras/${encodeURIComponent(this.activeCamera.id)}/snapshot?t=${Date.now()}`
      );
      this.overlay.style.backgroundImage = `url("${snapUrl}")`;
    }
    if (scheduleRetry && outcome.retryDelay !== null) {
      const delay = retryDelayForAttempt(this.machine.attempts);
      if (delay !== null) {
        this._clearRetryTimer();
        this.liveRetryTimer = unrefTimer(
          setTimeout(() => {
            this.liveRetryTimer = null;
            this.startLive({ automatic: true });
          }, delay)
        );
      }
    }
    this.startSnapshotPolling(SNAPSHOT_FALLBACK_POLL_MS);
  }

  _teardownFocusAttempt() {
    this._clearRetryTimer();
    this._clearMediaReadyTimer();
    this._clearGrace();
    this._clearSignalingTimer();
    if (this.websocket) {
      try {
        this.websocket.close();
      } catch {}
      this.websocket = null;
    }
    if (this.peerConnection) {
      try {
        this.peerConnection.close();
      } catch {}
      this.peerConnection = null;
    }
    if (this.video) {
      const stream = this.video.srcObject;
      if (stream && typeof stream.getTracks === "function") {
        stream.getTracks().forEach((track) => {
          try {
            track.stop();
          } catch {}
        });
      }
      this.video.srcObject = null;
      this.video.pause();
      if (this._liveSrcAttached && typeof this.video.removeAttribute === "function") {
        this.video.removeAttribute("src");
      }
      this._liveSrcAttached = false;
    }
    this.hasRemoteDescription = false;
    this.iceCandidateQueue = [];
  }

  _scheduleFocusFallback(token, reason) {
    if (!this.machine.isCurrent(token)) return;
    if (this.graceTimer) return;
    if (!this.video) {
      this._fallbackForAttempt(token, reason);
      return;
    }
    this.graceBaselineTime = this.video.currentTime || 0;
    this.graceTimer = unrefTimer(
      setTimeout(() => {
        this.graceTimer = null;
        if (!this.machine.isCurrent(token)) return;
        const stillLive = this.machine.state === TileState.LIVE;
        const advanced =
          this.video && this.video.currentTime > (this.graceBaselineTime || 0);
        if (!stillLive || !advanced) this._fallbackForAttempt(token, reason);
      }, LIVE_RECONNECT_GRACE_MS)
    );
  }

  startSnapshotPolling(intervalMs = 3000) {
    if (this.snapshotInterval) clearInterval(this.snapshotInterval);
    this.snapshotInterval = setInterval(() => {
      if (!this.isLive && this.activeCamera && this.overlay) {
        const snapUrl = resolveUrl(
          `/api/cameras/${encodeURIComponent(this.activeCamera.id)}/snapshot?t=${Date.now()}`
        );
        this.overlay.style.backgroundImage = `url("${snapUrl}")`;
      }
    }, intervalMs);
    unrefTimer(this.snapshotInterval);
  }

  stopSnapshotPolling() {
    if (this.snapshotInterval) {
      clearInterval(this.snapshotInterval);
      this.snapshotInterval = null;
    }
  }

  updateCameraSnapshot(cameraId, snapshotUri = null) {
    if (!this.activeCamera || this.activeCamera.id !== cameraId) return;
    const rawUrl = snapshotUri || `/api/cameras/${encodeURIComponent(cameraId)}/snapshot?t=${Date.now()}`;
    const snapUrl = resolveUrl(rawUrl.includes("?") ? rawUrl : `${rawUrl}?t=${Date.now()}`);
    if (this.video) {
      this.video.poster = snapUrl;
    }
    if (this.overlay && !this.isLive) {
      this.overlay.style.backgroundImage = `url("${snapUrl}")`;
    }
  }

  async startLive({ automatic = false } = {}) {
    if (!this.activeCamera) return;
    const token = this.machine.beginAttempt({ automatic });
    if (token === null) return;
    this._attemptToken = token;
    this._lastFailureReason = "";
    this._teardownFocusAttempt();
    this.machine.transition(TileState.CONNECTING, { reason: "" });
    this.stopSnapshotPolling();
    this.stopDurationTimer();

    // A successful live path is unchanged; this timer only catches attempts
    // that never deliver a frame (videoWidth stays 0 on Ring/Wyze failures).
    this.mediaReadyTimer = unrefTimer(
      setTimeout(() => {
        if (!this.machine.isCurrent(token)) return;
        if (!this._mediaReady()) {
          this.showSnapshotFallback("no playable video within 8s");
        }
      }, LIVE_MEDIA_READY_TIMEOUT_MS)
    );

    // Keep the snapshot overlay visible while WebRTC is negotiating.
    if (this.activeCamera && this.overlay) {
      const snapUrl = resolveUrl(
        `/api/cameras/${encodeURIComponent(this.activeCamera.id)}/snapshot?t=${Date.now()}`
      );
      this.overlay.style.backgroundImage = `url("${snapUrl}")`;
    }

    if (this.video) {
      const hideOverlayWhenReady = () => {
        if (!this.machine.isCurrent(token)) return;
        if (!this._mediaReady()) return;
        this._clearGrace();
        this._clearMediaReadyTimer();
        if (!this.machine.markLive(token)) return;
        if (this._shouldShowTimestampOverlay() && !this.durationInterval) {
          this.startDurationTimer();
        }
      };
      this.video.onplaying = hideOverlayWhenReady;
      this.video.onloadeddata = hideOverlayWhenReady;
      this.video.ontimeupdate = () => {
        if (this.video && this.video.currentTime > 0) {
          hideOverlayWhenReady();
        }
      };
      this.video.onerror = () => {
        if (!this.machine.isCurrent(token)) return;
        this.showSnapshotFallback("video error");
      };
    }

    this.iceCandidateQueue = [];
    this.hasRemoteDescription = false;

    try {
      const pc = new RTCPeerConnection({
        iceServers: [{ urls: "stun:stun.l.google.com:19302" }],
      });
      this.peerConnection = pc;

      pc.onconnectionstatechange = () => {
        if (!this.machine.isCurrent(token)) return;
        if (pc.connectionState === "connected") {
          this._clearGrace();
        } else if (pc.connectionState === "disconnected") {
          this._scheduleFocusFallback(token, "WebRTC disconnected");
        } else if (pc.connectionState === "failed") {
          this.showSnapshotFallback(`WebRTC ${pc.connectionState}`);
        }
      };

      // Cross-browser track attachment: handles Chrome/Edge/Safari missing a=msid
      pc.ontrack = (event) => {
        if (!this.machine.isCurrent(token)) return;
        if (!this.video) return;
        if (event.streams && event.streams[0]) {
          this.video.srcObject = event.streams[0];
        } else {
          if (!this.video.srcObject) {
            this.video.srcObject = new MediaStream();
          }
          this.video.srcObject.addTrack(event.track);
        }
        this.video.muted = this.muted;
        if (!this.paused) {
          this.video.play().catch(() => {});
        }
      };

      pc.addTransceiver("video", { direction: "recvonly" });
      pc.addTransceiver("audio", { direction: "recvonly" });

      const offer = await pc.createOffer();
      if (!this.machine.isCurrent(token)) return;
      await pc.setLocalDescription(offer);
      if (!this.machine.isCurrent(token)) return;

      // Focus view uses the HD variant for Wyze cameras when provided; snapshots
      // below keep using the base camera id so stills stay on the configured source.
      const streamId = this.activeCamera.focus_stream_id || this.activeCamera.id;
      const wsUrl = resolveWsUrl(`/api/ws?src=${encodeURIComponent(streamId)}`);

      await new Promise((resolve, reject) => {
        const ws = new WebSocket(wsUrl);
        this.websocket = ws;

        // Epoch-bound: a stale attempt's timer must never tear down a newer,
        // healthy attempt. Only the token that still owns the player may fail;
        // any other closure just settles its own (already abandoned) promise.
        const timeoutId = unrefTimer(
          setTimeout(() => {
            if (this.signalingTimer === timeoutId) this.signalingTimer = null;
            if (this.machine.isCurrent(token)) {
              try {
                ws.close();
              } catch {}
              this._fallbackForAttempt(token, "WebRTC signaling timeout");
            }
            reject(new Error("WebRTC WebSocket signaling timeout"));
          }, 15000)
        );
        this.signalingTimer = timeoutId;

        ws.onopen = () => {
          if (!this.machine.isCurrent(token)) return;
          ws.send(JSON.stringify({ type: "webrtc/offer", value: offer.sdp }));
        };

        ws.onmessage = async (msgEvent) => {
          if (!this.machine.isCurrent(token)) return;
          try {
            const data = JSON.parse(msgEvent.data);
            if (data.type === "webrtc/answer") {
              await pc.setRemoteDescription({ type: "answer", sdp: data.value });
              if (!this.machine.isCurrent(token)) return;
              this.hasRemoteDescription = true;

              // Flush buffered trickle ICE candidates to avoid InvalidStateError in Chromium / Safari
              while (this.iceCandidateQueue.length > 0) {
                const candidate = this.iceCandidateQueue.shift();
                await pc.addIceCandidate(candidate).catch(() => {});
              }
              this._clearSignalingTimer();
              resolve();
            } else if (data.type === "webrtc/candidate") {
              if (!data.value || (typeof data.value === "string" && !data.value.trim())) return;
              try {
                const candidateInit =
                  typeof data.value === "object" && data.value !== null
                    ? data.value
                    : {
                        candidate: data.value,
                        sdpMid:
                          data.sdpMid !== undefined && data.sdpMid !== null ? String(data.sdpMid) : "0",
                        sdpMLineIndex:
                          data.sdpMLineIndex !== undefined && data.sdpMLineIndex !== null
                            ? Number(data.sdpMLineIndex)
                            : 0,
                      };
                const candidate = new RTCIceCandidate(candidateInit);
                if (!this.hasRemoteDescription) {
                  this.iceCandidateQueue.push(candidate);
                } else {
                  await pc.addIceCandidate(candidate).catch(() => {});
                }
              } catch (candErr) {
                console.warn("Could not add ICE candidate:", candErr);
              }
            }
          } catch (e) {
            console.warn("Error processing WebRTC signaling message:", e);
          }
        };

        ws.onerror = (err) => {
          if (!this.machine.isCurrent(token)) return;
          this._clearSignalingTimer();
          this._fallbackForAttempt(token, "WebRTC signaling error", { scheduleRetry: false });
          reject(err);
        };

        ws.onclose = () => {
          if (!this.machine.isCurrent(token)) return;
          this._clearSignalingTimer();
          this._scheduleFocusFallback(token, "WebRTC signaling closed");
        };

        pc.onicecandidate = (iceEvent) => {
          if (!this.machine.isCurrent(token)) return;
          if (iceEvent.candidate && ws.readyState === WebSocket.OPEN) {
            ws.send(
              JSON.stringify({
                type: "webrtc/candidate",
                value: iceEvent.candidate.candidate,
              })
            );
          }
        };
      });

      // The answer is only the *possibility* of live: real frames flip the
      // state through hideOverlayWhenReady/markLive.
    } catch (err) {
      if (!this.machine.isCurrent(token)) return;
      console.warn("WebRTC primary live connection failed, attempting fallback:", err);
      // Do not fall back yet: the MP4 fallback below is still allowed to
      // succeed. Its failure (or a dead media element) schedules the retry.
      this._teardownFocusAttempt();
      this.machine.transition(TileState.CONNECTING, { reason: "" });
      await this._attemptFallbackStream(token);
    }
  }

  async _attemptFallbackStream(token) {
    // 2. Secondary fallback: MSE / MP4 fragmented stream
    try {
      if (this.video && this.activeCamera && this.machine.isCurrent(token)) {
        const mp4Url = resolveUrl(`/api/stream.mp4?src=${encodeURIComponent(this.activeCamera.id)}`);
        // Detect a 502/5xx stream response explicitly instead of letting the
        // media element retry the same bad URL repeatedly.
        try {
          const probe = await fetch(mp4Url, { method: "HEAD" });
          if (!this.machine.isCurrent(token)) return;
          if (isLiveHttpFailure(probe.status)) {
            this.showSnapshotFallback(`stream HTTP ${probe.status}`);
            this.startSnapshotPolling(SNAPSHOT_FALLBACK_POLL_MS);
            return;
          }
        } catch {
          // CORS / network probe failure: the media element's error event is
          // the authoritative fallback signal in that case.
        }
        this.video.src = mp4Url;
        this._liveSrcAttached = true;
        this.video.muted = this.muted;
        if (!this.paused) {
          await this.video.play();
        }
        if (!this.machine.isCurrent(token)) return;
        if (this._mediaReady()) {
          this.machine.markLive(token);
        }
        return;
      }
    } catch (e) {
      console.warn("MSE/MP4 live fallback failed:", e);
    }

    if (!this.machine.isCurrent(token)) return;
    // 3. Quaternary fallback: bounded-snapshot polling (no more than once/2s)
    this.showSnapshotFallback("stream unavailable");
    this.startSnapshotPolling(SNAPSHOT_FALLBACK_POLL_MS);
  }

  stopLive() {
    this.stopSnapshotPolling();
    this._clearRetryTimer();
    this._clearMediaReadyTimer();
    this._clearGrace();
    this._lastFailureReason = "";
    this._attemptToken = null;
    this._teardownFocusAttempt();
    this.stopDurationTimer();
    this.machine.reset();
  }

  /** Freeze/resume the currently attached video without closing the peer
   *  connection. Safe to call before a stream is live. */
  setPaused(paused) {
    this.paused = Boolean(paused);
    if (!this.video) return;
    if (this.paused) {
      this.video.pause();
    } else if (this.isLive || this.video.srcObject || this.video.src) {
      this.video.play().catch(() => {});
    }
  }

  /** Mute state lives on the media element and is remembered per active
   *  camera by the app; no stream renegotiation is involved. */
  setMuted(muted) {
    this.muted = Boolean(muted);
    if (this.video) this.video.muted = this.muted;
  }

  _formatCurrentClock() {
    return formatClockTime(new Date());
  }

  startDurationTimer() {
    if (this.durationInterval) return;
    if (!this.durationBadge || !this.durationTimer) return;
    this.sessionStartTime = Date.now();
    this.durationTimer.textContent = this._formatCurrentClock();
    const localTitle = formatLocalClockTitle(new Date());
    this.durationBadge.title = localTitle
      ? `${formatClockTitle(new Date())} · ${localTitle}`
      : formatClockTitle(new Date());
    this.durationBadge.style.display = "inline-flex";

    this.durationInterval = setInterval(() => {
      this.durationTimer.textContent = this._formatCurrentClock();
    }, 1000);
    unrefTimer(this.durationInterval);
  }

  stopDurationTimer() {
    if (this.durationInterval) {
      clearInterval(this.durationInterval);
      this.durationInterval = null;
    }
    if (this.durationBadge) {
      this.durationBadge.style.display = "none";
    }
  }
}
