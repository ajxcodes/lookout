// Minimal, dependency-free DOM shim shared by the headless provider-card harnesses.
// It supports just enough of the browser surface for the real ES modules under
// test: createElement, className/classList, textContent/innerHTML, style,
// dataset, listeners, id lookup, and a tiny selector engine.

export class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.id = "";
    this.dataset = {};
    this.style = {
      _properties: {},
      setProperty(name, value) {
        this._properties[name] = String(value);
      },
      getPropertyValue(name) {
        return this._properties[name] ?? "";
      },
    };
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
  dispatch(type, init) {
    const e = {
      type,
      target: this,
      key: "",
      shiftKey: false,
      stopPropagation() {
        e._stopped = true;
      },
      preventDefault() {},
    };
    if (init && typeof init === "object") Object.assign(e, init);
    (this.listeners[type] || []).forEach((fn) => fn(e));
    return e;
  }
  click() {
    return this.dispatch("click");
  }
  focus() {
    if (this.ownerDocument) this.ownerDocument.activeElement = this;
  }
  getClientRects() {
    return [];
  }
  setAttribute(name, val) {
    this[name] = String(val);
  }
  getAttribute(name) {
    return this[name] ?? null;
  }
  removeAttribute(name) {
    delete this[name];
  }
  matches(sel) {
    const selector = String(sel).trim();
    if (selector.includes(",")) {
      return selector
        .split(",")
        .map((part) => part.trim())
        .filter(Boolean)
        .some((part) => this.matches(part));
    }
    if (selector.startsWith(".")) return this.classList.contains(selector.slice(1));
    if (selector.startsWith("#")) return this.id === selector.slice(1);
    const tabIndexNot = selector.match(
      /^\[tabindex\]:not\(\[tabindex="(-?\d+)"\]\)$/
    );
    if (tabIndexNot) {
      return this.tabIndex !== undefined && String(this.tabIndex) !== tabIndexNot[1];
    }
    const tagWithAttr = selector.match(/^([A-Za-z][\w-]*)\[([a-z-]+)\]$/);
    if (tagWithAttr) {
      const value = this[tagWithAttr[2]];
      return this.tagName === tagWithAttr[1].toUpperCase() && value !== undefined && value !== null;
    }
    if (selector.startsWith("[")) {
      const m = selector.match(/^\[data-([a-z-]+)(?:=["']?([^"'\]]+)["']?)?\]$/);
      if (m) {
        const key = m[1].replace(/-([a-z])/g, (_, c) => c.toUpperCase());
        if (!(key in this.dataset)) return false;
        return m[2] === undefined || this.dataset[key] === m[2];
      }
      return false;
    }
    return this.tagName === selector.toUpperCase();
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

/** Build a document shim with a detached-element fallback keyed by id. */
export function createDom() {
  const body = new El("body");
  const detached = new Map();

  const documentShim = {
    hidden: true,
    body,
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
      const find = (root) => {
        if (root.id === id) return root;
        return root._walk().find((e) => e.id === id) || null;
      };
      const attached = find(body);
      if (attached) return attached;
      if (!detached.has(id)) {
        const el = new El("div");
        el.id = id;
        el.ownerDocument = documentShim;
        detached.set(id, el);
      }
      return detached.get(id);
    },
    addEventListener() {},
  };

  return { body, documentShim };
}
