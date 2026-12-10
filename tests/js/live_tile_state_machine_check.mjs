// Deterministic state-machine harness for the live tile / focus player.
// Invoked as:
//   node live_tile_state_machine_check.mjs <absolute-path-to-static/js>
//
// No browser and no network: a dependency-free DOM shim, fake
// RTCPeerConnection/WebSocket, and a controllable timer scheduler make every
// grace window, retry backoff and media-ready guard deterministic.

import { pathToFileURL } from "node:url";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node live_tile_state_machine_check.mjs <js-dir>");
  process.exit(2);
}

// --- Controllable scheduler -------------------------------------------------
const scheduler = (() => {
  let now = 0;
  let nextId = 1;
  const timers = new Map();
  // Every callback ever scheduled in the current scenario. A test can capture
  // a closure that the component has already cancelled (a stale attempt's
  // signalling timeout) and fire it directly to prove the epoch guard.
  const history = [];

  const schedule = (fn, delay, interval) => {
    const id = nextId++;
    const ms = Math.max(0, Number(delay) || 0);
    const timer = { id, fn, at: now + ms, interval, delay: ms };
    timers.set(id, timer);
    history.push(timer);
    return id;
  };

  return {
    setTimeout: (fn, delay) => schedule(fn, delay, null),
    clearTimeout: (id) => timers.delete(id),
    setInterval: (fn, delay) => schedule(fn, delay, Math.max(1, Number(delay) || 1)),
    clearInterval: (id) => timers.delete(id),
    /** Last timer scheduled with this delay in the current scenario. */
    findTimer(delay) {
      return history.filter((timer) => timer.delay === delay).pop() || null;
    },
    reset() {
      timers.clear();
      history.length = 0;
      now = 0;
    },
    advance(ms) {
      const target = now + ms;
      let guard = 0;
      for (;;) {
        let dueId = null;
        let dueAt = Infinity;
        for (const [id, timer] of timers) {
          if (timer.at <= target && timer.at < dueAt) {
            dueAt = timer.at;
            dueId = id;
          }
        }
        if (dueId === null) break;
        const timer = timers.get(dueId);
        if (!timer) continue;
        now = timer.at;
        if (timer.interval) {
          timer.at = now + timer.interval;
        } else {
          timers.delete(dueId);
        }
        timer.fn();
        if (++guard > 20000) throw new Error("timer storm in harness");
      }
      now = target;
    },
    pending() {
      return timers.size;
    },
  };
})();

globalThis.setTimeout = scheduler.setTimeout;
globalThis.clearTimeout = scheduler.clearTimeout;
globalThis.setInterval = scheduler.setInterval;
globalThis.clearInterval = scheduler.clearInterval;

// --- Minimal DOM shim -------------------------------------------------------
class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.id = "";
    this.dataset = {};
    this.style = {};
    this._class = "";
    this._text = "";
    this._html = "";
    this._attrs = {};
    this.listeners = {};
    this.disabled = false;
    this.hidden = false;
    this.value = "";
    this.type = "";
    this.title = "";
    this.tabIndex = -1;
    this.autoplay = false;
    this.playsInline = false;
    this.muted = true;
    this.poster = "";
    this.src = "";
    this.srcObject = null;
    this.currentTime = 0;
    this.videoWidth = 0;
    this.readyState = 0;
    this._paused = true;
  }
  get className() {
    return this._class;
  }
  set className(v) {
    this._class = String(v ?? "");
  }
  get classList() {
    const self = this;
    const parts = () => new Set(self._class.split(/\s+/).filter(Boolean));
    return {
      add(...c) {
        const s = parts();
        c.forEach((x) => s.add(x));
        self._class = [...s].join(" ");
      },
      remove(...c) {
        const s = parts();
        c.forEach((x) => s.delete(x));
        self._class = [...s].join(" ");
      },
      toggle(c, force) {
        const s = parts();
        const on = force === undefined ? !s.has(c) : Boolean(force);
        on ? s.add(c) : s.delete(c);
        self._class = [...s].join(" ");
        return on;
      },
      contains(c) {
        return parts().has(c);
      },
    };
  }
  get textContent() {
    return this.children.map((c) => c.textContent).join("") + this._text;
  }
  set textContent(v) {
    this.children = [];
    this._text = String(v ?? "");
  }
  get innerHTML() {
    return this._html;
  }
  set innerHTML(v) {
    this.children = [];
    this._text = "";
    this._html = String(v ?? "");
  }
  get isConnected() {
    let node = this;
    while (node) {
      if (node === globalThis.document?.body) return true;
      node = node.parentNode;
    }
    return false;
  }
  get paused() {
    return this._paused;
  }
  appendChild(child) {
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  removeChild(child) {
    const i = this.children.indexOf(child);
    if (i >= 0) this.children.splice(i, 1);
    child.parentNode = null;
    return child;
  }
  remove() {
    if (this.parentNode) this.parentNode.removeChild(this);
  }
  contains(node) {
    if (!node) return false;
    if (node === this) return true;
    return this._walk().includes(node);
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  removeEventListener(type, fn) {
    const list = this.listeners[type] || [];
    const i = list.indexOf(fn);
    if (i >= 0) list.splice(i, 1);
  }
  dispatch(type, extra = {}) {
    const event = {
      type,
      target: this,
      key: "",
      ...extra,
      stopPropagation() {
        event._stopped = true;
      },
      preventDefault() {},
    };
    (this.listeners[type] || []).forEach((fn) => fn(event));
    return event;
  }
  click() {
    return this.dispatch("click");
  }
  setAttribute(name, val) {
    this._attrs[name] = String(val);
    if (name === "id") this.id = String(val);
  }
  getAttribute(name) {
    if (name in this._attrs) return this._attrs[name];
    return this[name] ?? null;
  }
  removeAttribute(name) {
    delete this._attrs[name];
    if (name === "hidden") this.hidden = false;
    else if (name === "src") this.src = "";
  }
  hasAttribute(name) {
    return name in this._attrs;
  }
  matches(sel) {
    if (sel.startsWith(".")) return this.classList.contains(sel.slice(1));
    if (sel.startsWith("#")) return this.id === sel.slice(1);
    if (sel.startsWith("[")) {
      const m = sel.match(/^\[data-([a-z-]+)(?:=["']?([^"'\]]+)["']?)?\]$/);
      if (m) {
        const key = m[1].replace(/-([a-z])/g, (_, c) => c.toUpperCase());
        if (!(key in this.dataset)) return false;
        return m[2] === undefined || this.dataset[key] === m[2];
      }
      return false;
    }
    return this.tagName === sel.toUpperCase();
  }
  closest(sel) {
    let node = this;
    while (node) {
      if (node.matches && node.matches(sel)) return node;
      node = node.parentNode;
    }
    return null;
  }
  getBoundingClientRect() {
    return { top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 };
  }
  play() {
    this._paused = false;
    return Promise.resolve();
  }
  pause() {
    this._paused = true;
  }
  _walk(out = []) {
    for (const child of this.children) {
      out.push(child);
      child._walk(out);
    }
    return out;
  }
  querySelector(sel) {
    return this._walk().find((e) => e.matches(sel)) || null;
  }
  querySelectorAll(sel) {
    return this._walk().filter((e) => e.matches(sel));
  }
}

function memoryStorage() {
  const map = new Map();
  return {
    getItem(key) {
      return map.has(key) ? map.get(key) : null;
    },
    setItem(key, value) {
      map.set(key, String(value));
    },
    removeItem(key) {
      map.delete(key);
    },
  };
}

const documentShim = {
  hidden: false,
  body: new El("body"),
  activeElement: null,
  createElement(tag) {
    const el = new El(tag);
    el.ownerDocument = documentShim;
    return el;
  },
  querySelector(sel) {
    return documentShim.body.querySelector(sel);
  },
  querySelectorAll(sel) {
    return documentShim.body.querySelectorAll(sel);
  },
  getElementById(id) {
    return documentShim.body._walk().find((e) => e.id === id) || null;
  },
  addEventListener() {},
};

globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost" },
  sessionStorage: memoryStorage(),
  localStorage: memoryStorage(),
  addEventListener() {},
  document: documentShim,
};
globalThis.localStorage = globalThis.window.localStorage;

// --- Fake WebRTC / WebSocket ------------------------------------------------
const counters = { pcClosed: 0, wsClosed: 0, trackStops: 0 };
let seq = 0;

class FakePC {
  constructor() {
    this.connectionState = "new";
    this.localDescription = null;
    FakePC.all.push(this);
  }
  addTransceiver() {
    return { setCodecPreferences() {} };
  }
  async createOffer() {
    return { type: "offer", sdp: `sdp-${++seq}` };
  }
  async setLocalDescription(offer) {
    this.localDescription = offer;
  }
  async setRemoteDescription() {}
  async addIceCandidate() {}
  close() {
    this.connectionState = "closed";
    counters.pcClosed += 1;
  }
}
FakePC.all = [];

class FakeWS {
  static OPEN = 1;
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.sent = [];
    FakeWS.all.push(this);
  }
  send(payload) {
    this.sent.push(payload);
  }
  close() {
    if (this.readyState !== 3) {
      this.readyState = 3;
      counters.wsClosed += 1;
    }
  }
}
FakeWS.all = [];

class FakeTrack {
  constructor() {
    this.stopped = false;
  }
  stop() {
    if (!this.stopped) {
      this.stopped = true;
      counters.trackStops += 1;
    }
  }
}

class FakeMediaStream {
  constructor() {
    this.tracks = [];
  }
  addTrack(track) {
    this.tracks.push(track);
  }
  getTracks() {
    return this.tracks.slice();
  }
}

globalThis.RTCPeerConnection = FakePC;
globalThis.WebSocket = FakeWS;
globalThis.RTCRtpReceiver = { getCapabilities: () => ({ codecs: [] }) };
globalThis.RTCIceCandidate = class {};
globalThis.MediaStream = FakeMediaStream;
globalThis.window.RTCPeerConnection = FakePC;
globalThis.window.WebSocket = FakeWS;
globalThis.window.RTCRtpReceiver = globalThis.RTCRtpReceiver;
globalThis.window.RTCIceCandidate = globalThis.RTCIceCandidate;
globalThis.window.MediaStream = FakeMediaStream;

globalThis.fetch = async (url) => ({
  ok: true,
  status: String(url).includes("stream.mp4") ? 502 : 200,
  json: async () => ({}),
});

const flush = () => new Promise((resolve) => setImmediate(resolve));

const { LiveGrid } = await import(pathToFileURL(`${jsDir}/components/live-grid.js`).href);
const { LivePlayer } = await import(pathToFileURL(`${jsDir}/components/live-player.js`).href);
const { LiveTileStateMachine, TileState } = await import(
  pathToFileURL(`${jsDir}/utils/live-tile-state.js`).href
);

// --- Helpers ----------------------------------------------------------------
const CAMERA = (id) => ({
  id,
  name: id,
  camera_type: "generic",
  stream_mode: "on_demand",
  enabled: true,
});

function makeGrid(cameras) {
  const container = documentShim.createElement("div");
  documentShim.body.appendChild(container);
  const grid = new LiveGrid({
    container,
    densitySelector: null,
    onFocusCamera: () => {},
    onRemoveCamera: () => {},
    onReauthenticateCamera: () => {},
  });
  grid.setCameras(cameras);
  return { grid, container };
}

function readTile(record) {
  return {
    state: record.tile.dataset.state,
    videoHidden: Boolean(record.video.hidden),
    overlayHidden: Boolean(record.overlay.hidden),
    badge: record.statusBadge ? record.statusBadge.textContent : null,
    badgeState: record.statusBadge ? record.statusBadge.dataset.state : null,
    retryHidden: record.liveBtn ? Boolean(record.liveBtn.hidden) : null,
    retryLabel: record.liveBtn ? record.liveBtn.textContent : null,
    statusText:
      record.liveStatus && !record.liveStatus.hidden ? record.liveStatus.textContent : "",
    dataLiveUnavailable: record.overlay.dataset.liveUnavailable,
    reason: record.overlay.dataset.liveFallbackReason || "",
  };
}

function attachFrames(record, { videoWidth = 640, currentTime = 1.5 } = {}) {
  const track = new FakeTrack();
  const stream = new FakeMediaStream();
  stream.addTrack(track);
  record.video.videoWidth = videoWidth;
  record.video.readyState = 4;
  record.video.currentTime = currentTime;
  record.pc.ontrack({ streams: [stream], track });
  if (record.video.onloadeddata) record.video.onloadeddata();
  return track;
}

async function withGrid(cameras, fn) {
  scheduler.reset();
  const { grid } = makeGrid(cameras);
  try {
    return await fn(grid);
  } finally {
    grid.cleanup();
    scheduler.reset();
  }
}

/**
 * Build the focus-player DOM contract (`LivePlayer` resolves these ids through
 * `document.getElementById`) on the shim body, plus a `destroy()` that runs
 * `stopLive()` and detaches the nodes so the next scenario starts clean.
 */
function makeFocusHarness() {
  const video = documentShim.createElement("video");
  video.id = "live-video";
  const overlay = documentShim.createElement("div");
  overlay.id = "snapshot-overlay";
  const startBtn = documentShim.createElement("button");
  startBtn.id = "start-live-btn";
  const unavailable = documentShim.createElement("div");
  unavailable.id = "live-unavailable-status";
  unavailable.className = "live-unavailable-status";
  unavailable.hidden = true;
  overlay.appendChild(startBtn);
  overlay.appendChild(unavailable);
  const surface = documentShim.createElement("div");
  surface.id = "video-surface";
  surface.appendChild(video);
  surface.appendChild(overlay);
  const durationBadge = documentShim.createElement("div");
  durationBadge.id = "live-duration-badge";
  const durationTimer = documentShim.createElement("span");
  durationTimer.id = "live-duration-timer";
  durationBadge.appendChild(durationTimer);
  const statusBadge = documentShim.createElement("span");
  statusBadge.id = "live-status-badge";
  statusBadge.className = "badge-status focus-status-badge";
  documentShim.body.appendChild(surface);
  documentShim.body.appendChild(durationBadge);
  documentShim.body.appendChild(statusBadge);

  const player = new LivePlayer({
    videoElement: video,
    overlayElement: overlay,
    onLiveStateChange: () => {},
  });

  const destroy = () => {
    player.stopLive();
    surface.remove();
    durationBadge.remove();
    statusBadge.remove();
  };

  return { player, video, overlay, startBtn, unavailable, statusBadge, destroy };
}

// --- Scenarios --------------------------------------------------------------
const result = {};

// TR-1: reducer transitions and bounded retry budget.
{
  const applied = [];
  let frames = false;
  const machine = new LiveTileStateMachine({
    apply: (state) => applied.push(state),
    canGoLive: () => frames,
  });
  const initialState = machine.state;
  const firstToken = machine.beginAttempt({ automatic: true });
  frames = true;
  machine.markLive(firstToken);
  const afterLive = machine.state;
  const firstFailureOutcome = machine.fail(firstToken, "first failure");
  const secondToken = machine.beginAttempt({ automatic: true });
  machine.fail(secondToken, "second failure");
  const thirdToken = machine.beginAttempt({ automatic: true });
  const exhaustedOutcome = machine.fail(thirdToken, "third failure");
  result.reducer = {
    initialState,
    afterLive,
    firstFailure: firstFailureOutcome.state,
    retryDelayAfterFirst: firstFailureOutcome.retryDelay,
    exhausted: exhaustedOutcome.state,
    retryDelayWhenExhausted: exhaustedOutcome.retryDelay,
    staleMarkLiveRejected: machine.markLive(firstToken) === false,
  };
}

// TR-2 / TR-3: every state keeps exactly one surface and a truthful badge.
{
  const camera = CAMERA("cam-table");
  const table = await withGrid([camera], async (grid) => {
    const record = grid.streamPlayers.get(camera.id);
    const rows = {};
    for (const state of [
      TileState.CONNECTING,
      TileState.LIVE,
      TileState.SNAPSHOT_FALLBACK,
      TileState.UNAVAILABLE,
    ]) {
      const reason =
        state === TileState.SNAPSHOT_FALLBACK || state === TileState.UNAVAILABLE ? "boom" : "";
      record.machine.transition(state, { reason });
      rows[state] = readTile(record);
    }
    return rows;
  });
  result.table = table;
}

// TR-4: a signalling close with flowing frames never blackens the tile.
{
  const camera = CAMERA("cam-ws-close");
  result.wsClose = await withGrid([camera], async (grid) => {
    const record = grid.streamPlayers.get(camera.id);
    await grid.startTileLiveWebRTC(camera, record.video, record.overlay, null, {
      automatic: false,
    });
    attachFrames(record, { currentTime: 1 });
    const stateAfterFrames = record.machine.state;
    const ws = record.ws;
    ws.readyState = 3;
    ws.onclose({});
    // Frames keep flowing through the grace window.
    record.video.currentTime = 2.5;
    if (record.video.ontimeupdate) record.video.ontimeupdate();
    scheduler.advance(4000);
    return { stateAfterFrames, ...readTile(record) };
  });
}

// TR-5: a transient pc disconnect is tolerated while frames keep flowing.
{
  const camera = CAMERA("cam-disc");
  result.disconnect = await withGrid([camera], async (grid) => {
    const record = grid.streamPlayers.get(camera.id);
    await grid.startTileLiveWebRTC(camera, record.video, record.overlay, null, {
      automatic: false,
    });
    attachFrames(record, { currentTime: 1 });
    record.pc.connectionState = "disconnected";
    record.pc.onconnectionstatechange();
    const graceArmed = Boolean(record.graceTimer);
    record.video.currentTime = 2;
    if (record.video.ontimeupdate) record.video.ontimeupdate();
    const graceTimersPending = record.graceTimer ? 1 : 0;
    scheduler.advance(4000);
    return { graceArmed, graceTimersPending, ...readTile(record) };
  });
}

// TR-6: a fallback tears down media and peer connections.
{
  const camera = CAMERA("cam-teardown");
  result.teardown = await withGrid([camera], async (grid) => {
    const record = grid.streamPlayers.get(camera.id);
    counters.trackStops = 0;
    await grid.startTileLiveWebRTC(camera, record.video, record.overlay, null, {
      automatic: false,
    });
    const pc = record.pc;
    const ws = record.ws;
    const track = new FakeTrack();
    const stream = new FakeMediaStream();
    stream.addTrack(track);
    pc.ontrack({ streams: [stream], track });
    pc.connectionState = "failed";
    pc.onconnectionstatechange();
    return {
      state: record.machine.state,
      srcObjectCleared: record.video.srcObject === null,
      paused: record.video.paused === true,
      stoppedTracks: track.stopped ? 1 : 0,
      closedPeerConnections: pc.connectionState === "closed" ? 1 : 0,
      closedWebSockets: ws.readyState === 3 ? 1 : 0,
      liveTransportCount: [record.pc, record.ws].filter(Boolean).length,
    };
  });
}

// TR-7: a stale attempt cannot hide a newer live tile.
{
  const camera = CAMERA("cam-stale");
  result.stale = await withGrid([camera], async (grid) => {
    const record = grid.streamPlayers.get(camera.id);
    await grid.startTileLiveWebRTC(camera, record.video, record.overlay, null, {
      automatic: false,
    });
    const staleWs = record.ws;
    await grid.startTileLiveWebRTC(camera, record.video, record.overlay, null, {
      automatic: false,
    });
    attachFrames(record, { currentTime: 1 });
    staleWs.readyState = 3;
    staleWs.onclose({});
    scheduler.advance(4000);
    return readTile(record);
  });
}

// TR-8: retries are bounded and the retry control recovers.
{
  const camera = CAMERA("cam-retry");
  result.retry = await withGrid([camera], async (grid) => {
    const record = grid.streamPlayers.get(camera.id);
    for (let i = 0; i < 3; i += 1) {
      const token = record.machine.beginAttempt({ automatic: true });
      record.failureHandledToken = null;
      grid._fallbackForAttempt(record, token, "boom");
    }
    const exhausted = readTile(record);
    const scheduledRetries = record.liveRetryTimer === null ? null : 1;
    record.liveBtn.dispatch("click");
    const afterClick = {
      state: record.machine.state,
      attempts: record.machine.attempts,
    };
    await flush();
    return {
      ...exhausted,
      retryHidden: exhausted.retryHidden,
      retryLabel: exhausted.retryLabel,
      scheduledRetries,
      afterClick,
    };
  });
}

// TR-9: no playable video falls back with an explicit status.
{
  const camera = CAMERA("cam-noframes");
  result.noFrames = await withGrid([camera], async (grid) => {
    const record = grid.streamPlayers.get(camera.id);
    await grid.startTileLiveWebRTC(camera, record.video, record.overlay, null, {
      automatic: false,
    });
    scheduler.advance(8000);
    return readTile(record);
  });
}

// TR-10: the focus player shares the state machine.
{
  scheduler.reset();
  const focus = makeFocusHarness();
  const { player, video, overlay, statusBadge } = focus;
  const camera = { id: "cam-focus", name: "Focus", camera_type: "generic" };
  player.setCamera(camera);
  const isLiveBeforeFrames = player.isLive;

  const startPromise = player.startLive();
  for (let i = 0; i < 40 && !player.websocket; i += 1) await Promise.resolve();
  const ws = player.websocket;
  await ws.onmessage({ data: JSON.stringify({ type: "webrtc/answer", value: "answer" }) });
  await startPromise;

  const pc = player.peerConnection;
  const track = new FakeTrack();
  const stream = new FakeMediaStream();
  stream.addTrack(track);
  video.videoWidth = 640;
  video.readyState = 4;
  video.currentTime = 1;
  pc.ontrack({ streams: [stream], track });
  if (video.onloadeddata) video.onloadeddata();
  const badgeAfterFrames = statusBadge.textContent;

  ws.readyState = 3;
  ws.onclose({});
  const wsCloseBeforeGraceIsLive = player.isLive;
  scheduler.advance(4000);
  await player._attemptFallbackStream(player._attemptToken);

  result.focus = {
    isLiveBeforeFrames,
    badgeAfterFrames,
    wsCloseBeforeGraceIsLive,
    bothHiddenAfterMp4Fallback:
      video.style.display === "none" && overlay.style.display === "none",
    closedPeerConnections: pc.connectionState === "closed" ? 1 : 0,
  };
  focus.destroy();
  scheduler.reset();
}

// TR-13 focus analogue of TR-7: attempt 1 closes before the answer, the grace
// window falls back and the bounded retry brings attempt 2 up. Firing attempt
// 1's 15 s signalling callback afterwards must not tear down the live attempt.
{
  scheduler.reset();
  const focus = makeFocusHarness();
  const { player, video, overlay } = focus;
  const camera = { id: "cam-focus-stale", name: "Focus Stale", camera_type: "generic" };
  player.setCamera(camera);

  player.startLive();
  for (let i = 0; i < 40 && !player.websocket; i += 1) await Promise.resolve();
  const firstWs = player.websocket;
  // Capture the attempt-1 signalling closure before teardown cancels it: this
  // is the exact stale timer a slow real clock would still fire.
  const staleSignaling = scheduler.findTimer(15000);
  firstWs.readyState = 3;
  firstWs.onclose({});
  scheduler.advance(4000); // grace window expires with no frames
  scheduler.advance(2500); // automatic attempt 2 starts (first retry delay)
  for (let i = 0; i < 40 && (!player.websocket || player.websocket === firstWs); i += 1) {
    await flush();
  }
  const secondWs = player.websocket;
  await secondWs.onmessage({
    data: JSON.stringify({ type: "webrtc/answer", value: "answer" }),
  });
  await flush();

  const pc = player.peerConnection;
  const track = new FakeTrack();
  const stream = new FakeMediaStream();
  stream.addTrack(track);
  video.videoWidth = 640;
  video.readyState = 4;
  video.currentTime = 1;
  pc.ontrack({ streams: [stream], track });
  if (video.onloadeddata) video.onloadeddata();
  const stateBeforeStale = player.machine.state;

  // Past attempt 1's 15 s mark: flush the scheduler and fire the captured
  // stale closure directly.
  scheduler.advance(15000);
  if (staleSignaling) staleSignaling.fn();
  await flush();

  result.focusStale = {
    staleTimerCaptured: Boolean(staleSignaling),
    stateBeforeStale,
    state: player.machine.state,
    isLive: player.isLive,
    videoDisplay: video.style.display,
    overlayDisplay: overlay.style.display,
    trackStopped: track.stopped,
  };
  focus.destroy();
  scheduler.reset();
}

console.log("RESULT=" + JSON.stringify(result));
const finalGrid = makeGrid([CAMERA("cam-final")]);
finalGrid.grid.cleanup();
scheduler.reset();
console.log("PASS: live tile state machine");
process.exit(0);
