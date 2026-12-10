// Headless DOM harness for the shared manual-capture controller and Grid menu.
// Invoked as:
//   node manual_capture_dom_check.mjs <absolute-path-to-static/js>

import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node manual_capture_dom_check.mjs <js-dir>");
  process.exit(2);
}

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
    this.value = "";
    this.type = "";
    this.hidden = false;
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
    const a = this.listeners[type] || [];
    const i = a.indexOf(fn);
    if (i >= 0) a.splice(i, 1);
  }
  dispatch(type, extra = {}) {
    const e = {
      type,
      target: this,
      key: "",
      ...extra,
      stopPropagation() {
        e._stopped = true;
      },
      preventDefault() {},
    };
    (this.listeners[type] || []).forEach((fn) => fn(e));
    return e;
  }
  click() {
    return this.dispatch("click");
  }
  setAttribute(name, val) {
    this._attrs[name] = String(val);
    this[name] = String(val);
  }
  getAttribute(name) {
    return name in this._attrs ? this._attrs[name] : this[name] ?? null;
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
  _walk(out = []) {
    for (const c of this.children) {
      out.push(c);
      c._walk(out);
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
  querySelector() {
    return null;
  },
  querySelectorAll() {
    return [];
  },
  getElementById(id) {
    const found = this.body._walk().find((e) => e.id === id);
    return found || null;
  },
  addEventListener() {},
};

globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost" },
  sessionStorage: memoryStorage(),
  localStorage: memoryStorage(),
  prompt: () => "secret-key",
  addEventListener() {},
  document: documentShim,
};
globalThis.localStorage = globalThis.window.localStorage;
globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });

const { apiFetch, getStoredApiKey } = await import(
  pathToFileURL(`${jsDir}/utils/api.js`).href
);

// 1. API helper: one prompt, one retry, X-API-Key attached and persisted.
const apiCalls = [];
globalThis.fetch = async (url, options = {}) => {
  apiCalls.push({ url, options });
  if (apiCalls.length === 1) {
    return {
      status: 401,
      ok: false,
      clone() {
        return this;
      },
      json: async () => ({ detail: "API key required" }),
    };
  }
  return { status: 200, ok: true, json: async () => ({ status: "ok" }) };
};
const apiResponse = await apiFetch("api/cameras/cam1/snapshot", { method: "POST" });
assert.equal(apiResponse.status, 200);
assert.equal(apiCalls.length, 2, "api helper must retry exactly once");
assert.equal(apiCalls[1].options.headers["X-API-Key"], "secret-key");
assert.equal(getStoredApiKey(), "secret-key");

const { CaptureController } = await import(
  pathToFileURL(`${jsDir}/components/capture-controller.js`).href
);
const { ToastCenter } = await import(
  pathToFileURL(`${jsDir}/components/toast.js`).href
);

const stack = documentShim.createElement("div");
stack.id = "capture-toast-stack";
stack.className = "capture-toast-stack";
documentShim.body.appendChild(stack);
const toastCenter = new ToastCenter({ container: stack });

// 2. Controller countdown -> processing -> success toast with download link.
let tick = null;
let cleared = 0;
let resolveCapture = null;
const fetchImpl = () =>
  new Promise((resolve) => {
    resolveCapture = () =>
      resolve({
        status: 200,
        ok: true,
        json: async () => ({
          status: "ok",
          source: "buffer",
          event: {
            id: "manual-1",
            category: "manual_capture",
            summary: "Manual clip on camera cam1",
            duration: 3,
            media_uri: "/media/events/cam1_manual_clip.mp4",
            snapshot_uri: "/media/snapshots/events/cam1_manual_poster.jpg",
            metadata: { kind: "manual_capture", capture_type: "clip" },
          },
        }),
      });
  });

const controller = new CaptureController({
  fetchImpl,
  toastCenter,
  setIntervalRef: (fn) => {
    tick = fn;
    return 1;
  },
  clearIntervalRef: () => {
    cleared += 1;
  },
});
const statuses = [];
controller.subscribe((_cameraId, state) => statuses.push(state.status));

const clipPromise = controller.capture("cam1", "clip", { duration: 3 });
assert.equal(controller.stateFor("cam1").status, "clip");
assert.ok(tick, "clip capture must start a countdown timer");
tick();
tick();
tick();
assert.equal(controller.stateFor("cam1").status, "processing");
assert.ok(statuses.includes("processing"), "countdown must reach Finishing state");
resolveCapture();
const clipData = await clipPromise;
assert.equal(clipData.source, "buffer");
assert.equal(controller.stateFor("cam1").status, "idle");
assert.ok(cleared >= 1, "controller must clear its countdown timer");

const toast = stack.querySelector(".capture-toast");
assert.ok(toast, "success toast must render");
const downloadLink = stack.querySelector(".capture-toast-link");
assert.ok(downloadLink, "success toast must include a download link");
assert.equal(downloadLink.getAttribute("href"), "/media/events/cam1_manual_clip.mp4");
assert.ok(stack.querySelector(".capture-toast-preview"));
toastCenter.toasts.slice().forEach((entry) => entry.remove());

// 3. Controller failure -> error toast with the actionable detail.
let resolveFailure = null;
const failing = new CaptureController({
  fetchImpl: () =>
    new Promise((resolve) => {
      resolveFailure = () =>
        resolve({
          status: 502,
          ok: false,
          json: async () => ({ detail: "Manual snapshot failed for camera 'cam1'" }),
        });
    }),
  toastCenter,
  setIntervalRef: () => 1,
  clearIntervalRef: () => {},
});
const failingPromise = failing.capture("cam1", "snapshot");
resolveFailure();
const failureResult = await failingPromise;
assert.equal(failureResult, null);
const errorToast = stack.querySelector(".capture-toast-error");
assert.ok(errorToast, "failure must render an error toast");
assert.ok(errorToast.textContent.includes("cam1"));
toastCenter.toasts.slice().forEach((entry) => entry.remove());

// 4. Grid tile renders one menu with Snapshot, Record clip, and PTZ items.
const { LiveGrid } = await import(
  pathToFileURL(`${jsDir}/components/live-grid.js`).href
);
const container = documentShim.createElement("div");
const gridController = {
  stateFor: () => ({ status: "idle", remaining: 0 }),
  subscribe: () => () => {},
  capture: () => {},
};
const grid = new LiveGrid({
  container,
  densitySelector: null,
  onFocusCamera: () => {},
  captureController: gridController,
});
grid.setCameras([
  {
    id: "cam1",
    name: "Cam 1",
    enabled: true,
    stream_mode: "on_demand",
    ptz_enabled: true,
  },
]);
const tile = container.querySelector(".camera-grid-tile");
assert.ok(tile, "grid must render a camera tile");
const menuButton = tile.querySelector(".tile-menu-btn");
assert.ok(menuButton, ".tile-menu-btn must render");
assert.equal(menuButton.textContent, "⋯");
assert.equal(menuButton.getAttribute("aria-haspopup"), "menu");
const menu = tile.querySelector(".tile-menu");
assert.ok(menu, ".tile-menu must render");
const itemLabels = menu.querySelectorAll(".tile-menu-item").map((item) => item.textContent);
assert.ok(itemLabels.includes("📸 Snapshot"));
assert.ok(itemLabels.includes("⏺ Record clip"));
assert.ok(itemLabels.some((label) => label.includes("Left")), "PTZ items must render");
assert.ok(menu.querySelector(".tile-ptz-panel"), "PTZ panel must render when enabled");
assert.ok(
  !menu.querySelectorAll("button").some((b) => b.textContent === "📸" || b.textContent === "⏺"),
  "the tiny emoji-only strip must be gone"
);

console.log("PASS: manual capture DOM harness");
