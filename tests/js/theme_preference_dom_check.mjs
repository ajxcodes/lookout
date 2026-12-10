// Headless harness for the persisted System/Light/Dark theme preference
// (issue #208). Drives the real utils/theme.js with an injectable root and
// storage so the storage/attribute contract is proven without a browser.
//   node theme_preference_dom_check.mjs <js-dir>

import { pathToFileURL } from "node:url";
import { createDom, El } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node theme_preference_dom_check.mjs <js-dir>");
  process.exit(2);
}

const { documentShim } = createDom();
globalThis.document = documentShim;

const theme = await import(pathToFileURL(`${jsDir}/utils/theme.js`).href);

const store = new Map();
const storage = {
  getItem(key) {
    return store.has(key) ? store.get(key) : null;
  },
  setItem(key, value) {
    store.set(key, String(value));
  },
  removeItem(key) {
    store.delete(key);
  },
};

const root = new El("html");

theme.setThemePreference("dark", { root, storage });
const afterDark = {
  stored: store.get(theme.THEME_STORAGE_KEY),
  attr: root.getAttribute("data-theme"),
};

theme.setThemePreference("system", { root, storage });
const afterSystem = {
  stored: store.get(theme.THEME_STORAGE_KEY),
  attr: root.getAttribute("data-theme"),
};

storage.setItem(theme.THEME_STORAGE_KEY, "neon");
const invalid = theme.readThemePreference(storage);

const throwingStorage = {
  getItem() {
    throw new Error("storage unavailable");
  },
  setItem() {
    throw new Error("storage unavailable");
  },
};
const throwingRead = theme.readThemePreference(throwingStorage);
const throwingApplied = theme.setThemePreference("light", {
  root,
  storage: throwingStorage,
});
const throwingAttr = root.getAttribute("data-theme");

storage.setItem(theme.THEME_STORAGE_KEY, "light");
const initialized = theme.initTheme({ root, storage });
const initAttr = root.getAttribute("data-theme");

const missingRoot = theme.applyThemePreference("dark", { root: null });

const result = {
  storageKey: theme.THEME_STORAGE_KEY,
  afterDark,
  afterSystem,
  invalid,
  throwingRead,
  throwingApplied,
  throwingAttr,
  initialized,
  initAttr,
  missingRoot,
};

console.log("DOM_RESULT=" + JSON.stringify(result));
