// Minimal DOM shim + SetupWizard render used by the provider-card regression test.
// Renders the manifest-driven provider cards, exercises Adopt / Rotate / credential
// submission, and re-renders to prove the cards are idempotent. Invoked as:
//   node setup_provider_cards_dom_check.mjs <absolute-path-to-static/js>

import { pathToFileURL } from "node:url";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node setup_provider_cards_dom_check.mjs <js-dir>");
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
    this.listeners = {};
    this.disabled = false;
    this.value = "";
    this.type = "";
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
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  removeEventListener(type, fn) {
    const a = this.listeners[type] || [];
    const i = a.indexOf(fn);
    if (i >= 0) a.splice(i, 1);
  }
  dispatch(type) {
    const e = {
      type,
      target: this,
      stopPropagation() {
        e._stopped = true;
      },
      preventDefault() {},
    };
    (this.listeners[type] || []).forEach((fn) => fn(e));
    return e;
  }
  setAttribute(name, val) {
    this[name] = String(val);
  }
  getAttribute(name) {
    return this[name] ?? null;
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

const body = new El("body");
const detached = new Map();

const documentShim = {
  hidden: true,
  body,
  createElement(tag) {
    return new El(tag);
  },
  querySelector() {
    return null;
  },
  querySelectorAll() {
    return [];
  },
  getElementById(id) {
    const find = (root) => {
      if (root.id === id) return root;
      return root._walk().find((e) => e.id === id) || null;
    };
    const attached = find(body);
    if (attached) return attached;
    if (!detached.has(id)) {
      const el = new El("div");
      el.id = id;
      detached.set(id, el);
    }
    return detached.get(id);
  },
  addEventListener() {},
};

globalThis.document = documentShim;
globalThis.window = {
  location: { protocol: "http:", host: "localhost", search: "", href: "" },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  addEventListener() {},
  document: documentShim,
};
globalThis.localStorage = globalThis.window.localStorage;

// Pre-create and attach the provider-card mount point.
const providersList = new El("div");
providersList.id = "sidecar-providers-list";
body.appendChild(providersList);

const providers = {
  providers: [
    {
      id: "wyze",
      display_name: "Wyze Cam Bridge",
      description: "Native Wyze Cloud + embedded go2rtc",
      default_stream_url: "rtsp://localhost:8554/wyze_cam",
      default_camera_name: "Wyze Cam Bridge",
    },
    {
      id: "ring",
      display_name: "Ring Video Doorbell",
      description: "Native Ring Cloud + embedded go2rtc",
      default_stream_url: "ring://doorbell_1",
      default_camera_name: "Ring Doorbell",
    },
  ],
};
const status = {
  wyze: { status: "authenticated" },
  ring: { status: "authenticated" },
};

const calls = [];

const makeResponse = (payload) => ({
  ok: true,
  status: 200,
  json: async () => payload,
});

globalThis.fetch = async (url, options = {}) => {
  const method = options.method || "GET";
  const body = options.body ? JSON.parse(options.body) : null;
  calls.push({ url, method, body });
  if (url.endsWith("/api/providers")) return makeResponse(providers);
  if (url.endsWith("/api/auth/status")) return makeResponse(status);
  if (url.endsWith("/api/auth/wyze/rotate")) return makeResponse({ status: "authenticated" });
  return makeResponse({});
};

const { SetupWizard } = await import(
  pathToFileURL(`${jsDir}/setup-wizard.js`).href
);

const wizard = new SetupWizard();
await wizard.checkSidecars();

const container = documentShim.getElementById("sidecar-providers-list");

function snapshot() {
  const cards = container.querySelectorAll(".sidecar-card");
  const ids = container._walk().map((el) => el.id).filter(Boolean);
  const duplicateIds = ids.filter((id, idx) => ids.indexOf(id) !== idx);
  return {
    cardCount: cards.length,
    cards: cards.map((card) => ({
      id: card.id,
      buttons: card.querySelectorAll("button").map((b) => b.textContent),
      buttonIds: card.querySelectorAll("button").map((b) => b.id),
    })),
    duplicateIds: [...new Set(duplicateIds)],
  };
}

const before = snapshot();

// Rotate must open the credential modal in forced mode.
documentShim.getElementById("btn-rotate-wyze").dispatch("click");
const rotate = {
  display: documentShim.getElementById("modal-credentials").style.display,
  title: documentShim.getElementById("cred-title").textContent,
  force: wizard.forceAuth,
};

// Adopt must prefill from the manifest, then click Add to List.
let adopted = false;
wizard.btnAddCam = {
  click() {
    adopted = true;
  },
};
documentShim.getElementById("btn-adopt-wyze").dispatch("click");
const adopt = {
  url: documentShim.getElementById("cam-url").value,
  cameraId: documentShim.getElementById("cam-id").value,
  cameraName: documentShim.getElementById("cam-name").value,
  adopted,
};

// Submit the forced rotate credentials and capture the request.
documentShim.getElementById("cred-email").value = "smoke@example.com";
documentShim.getElementById("cred-password").value = "pw";
documentShim.getElementById("cred-api-id").value = "smoke-key-id";
documentShim.getElementById("cred-api-key").value = "smoke-api-key";
await wizard.submitCredentials();
const rotateRequest = calls.find((c) => c.url.endsWith("/api/auth/wyze/rotate"));

// Re-render: the cards must not duplicate.
await wizard.checkSidecars();
const after = snapshot();

const result = { before, adopt, rotate, rotateRequest, after };
console.log("DOM_RESULT=" + JSON.stringify(result));
