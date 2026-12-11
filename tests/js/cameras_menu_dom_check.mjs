// DOM harness for the compact camera chips and the searchable Cameras menu.
// Invoked as:
//   node tests/js/cameras_menu_dom_check.mjs <absolute-path-to-static/js>

import { pathToFileURL } from "node:url";

import { createDom } from "./dom_shim.mjs";

const jsDir = process.argv[2];
if (!jsDir) {
  console.error("usage: node cameras_menu_dom_check.mjs <js-dir>");
  process.exit(2);
}

const dynamicImport = (rel) =>
  import(pathToFileURL(`${jsDir}/${rel}`).href).catch((err) => {
    console.error(`failed to import ${rel}:`, err);
    process.exit(1);
  });

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

function pad(value) {
  return String(value).padStart(2, "0");
}

function buildShell(documentShim, body) {
  const trigger = documentShim.createElement("button");
  trigger.id = "cameras-menu-btn";
  body.appendChild(trigger);

  const panel = documentShim.createElement("div");
  panel.id = "cameras-menu";
  panel.hidden = true;
  body.appendChild(panel);

  const countEl = documentShim.createElement("span");
  countEl.id = "cameras-menu-count";
  panel.appendChild(countEl);

  const modeLabel = documentShim.createElement("span");
  modeLabel.id = "cameras-menu-mode";
  panel.appendChild(modeLabel);

  const search = documentShim.createElement("input");
  search.id = "cameras-menu-search";
  panel.appendChild(search);

  const actions = documentShim.createElement("div");
  actions.className = "cameras-menu-actions";
  panel.appendChild(actions);

  const selectAll = documentShim.createElement("button");
  selectAll.id = "cameras-menu-select-all";
  actions.appendChild(selectAll);

  const selectNone = documentShim.createElement("button");
  selectNone.id = "cameras-menu-select-none";
  actions.appendChild(selectNone);

  const summary = documentShim.createElement("div");
  summary.id = "cameras-menu-summary";
  panel.appendChild(summary);

  const list = documentShim.createElement("div");
  list.id = "cameras-menu-list";
  panel.appendChild(list);

  const empty = documentShim.createElement("div");
  empty.id = "cameras-menu-empty";
  empty.hidden = true;
  panel.appendChild(empty);

  return { trigger, panel, actions, search, summary, list, empty };
}

function buildCameras() {
  return Array.from({ length: 20 }, (_, index) => {
    const i = index + 1;
    const cam = {
      id: `cam-${pad(i)}`,
      name: `Camera ${pad(i)}`,
      location: i === 17 ? "Attic" : "",
      enabled: true,
      icon: "📹",
      provider_badge: ["ring", "wyze", "generic"][i % 3],
      stream_mode: ["on_demand", "live_rtc"][i % 2],
      camera_type: "generic",
    };
    if (i === 1) {
      cam.health = {
        last_event_age_seconds: 300,
        consecutive_failures: 2,
        retry_after_seconds: 30,
        backoff_active: true,
      };
    } else if (i === 2) {
      cam.health = { last_event_age_seconds: 7200, silent: true, status: "ok" };
    } else if (i === 3) {
      cam.health = { last_event_age_seconds: 259200, status: "degraded" };
    } else if (i === 4) {
      cam.health = { last_event_age_seconds: 0, status: "ok" };
    }
    return cam;
  });
}

async function main() {
  const { documentShim, body } = createDom();
  globalThis.document = documentShim;
  globalThis.window = globalThis.window || { addEventListener() {} };
  if (!globalThis.window.addEventListener) globalThis.window.addEventListener = () => {};

  const { CameraSwitcher } = await dynamicImport("components/switcher.js");

  const shell = buildShell(documentShim, body);
  const container = documentShim.createElement("nav");
  container.id = "switcher-container";
  body.appendChild(container);

  const cameras = buildCameras();
  const counts = {};
  cameras.forEach((cam, index) => {
    counts[cam.id] = index === 1 ? 0 : index + 4;
  });

  const switcher = new CameraSwitcher({ container });
  switcher.setCameras(cameras);
  switcher.setEventCounts(counts);

  // ---- Compact chips: icon + name + count + compact health dot
  const chips = container.querySelectorAll(".camera-chip");
  assert(chips.length === 20, `expected 20 chips, got ${chips.length}`);
  assert(
    container.querySelectorAll(".badge-provider").length === 0,
    "chips must not render provider badges"
  );
  assert(
    container.querySelectorAll(".badge-stream").length === 0,
    "chips must not render stream badges"
  );
  assert(chips[0].querySelector(".cam-icon") !== null, "chip must keep its icon");
  assert(
    chips[0].querySelector(".cam-name").textContent === "Camera 01",
    "chip must keep its name"
  );
  assert(
    chips[0].querySelector(".badge-count").textContent === "4",
    "chip must render a positive event count"
  );
  assert(
    chips[1].querySelector(".badge-count") === null,
    "a zero-count chip must not render a count badge"
  );

  const dots = container.querySelectorAll(".cam-health");
  assert(dots.length === 4, `expected 4 health dots, got ${dots.length}`);
  assert(dots[0].dataset.health === "backoff", "backoff must win over silence");
  assert(dots[0].textContent === "●", "the chip health dot stays a compact dot");
  assert(dots[0].title.includes("5m ago"), "chip health title must carry the age");
  assert(dots[0].title.includes("Backoff"), "chip health title must carry the detail");
  assert(dots[1].dataset.health === "silent", "silence must win over an ok status");
  assert(dots[2].dataset.health === "degraded", "non-ok status must render degraded");
  assert(dots[3].dataset.health === "ok", "healthy camera must render ok");

  // ---- Chip title/aria-label keep provider, stream, count, and state
  assert(chips[0].title.includes("Wyze"), "chip title must name the provider");
  assert(chips[0].title.includes("Live RTC"), "chip title must name the stream mode");
  assert(chips[0].title.includes("4 events"), "chip title must include the count");
  assert(
    chips[0].getAttribute("aria-label").includes("selected"),
    "grid chip aria-label must report selection"
  );
  assert(
    chips[0].getAttribute("aria-pressed") === "true",
    "grid chips expose aria-pressed"
  );
  assert(
    chips[0].getAttribute("aria-current") === null,
    "grid chips must not expose aria-current"
  );

  // ---- Menu rows: full details, server counts, Grid checkbox roles
  const menuList = documentShim.getElementById("cameras-menu-list");
  const menuRows = menuList.querySelectorAll(".cameras-menu-item");
  assert(menuRows.length === 20, `expected 20 menu rows, got ${menuRows.length}`);
  assert(menuList.getAttribute("role") === "group", "grid list must be a group");
  assert(
    menuRows.every((row) => row.getAttribute("role") === "checkbox"),
    "grid rows must be checkboxes"
  );
  assert(menuRows[0].getAttribute("aria-checked") === "true", "selected row is checked");
  assert(
    menuRows[0].getAttribute("aria-label").includes("selected"),
    "row aria-label must report checked state"
  );
  assert(
    menuRows[0].querySelector(".badge-provider").textContent === "Wyze",
    "menu rows must show the provider"
  );
  assert(
    menuRows[0].querySelector(".badge-stream").textContent === "Live RTC",
    "menu rows must show the stream mode"
  );
  assert(
    menuRows[1].querySelector(".badge-count").textContent === "0",
    "menu rows always render the count, including zero"
  );
  assert(
    menuRows[0].querySelector(".cam-health").textContent.includes("5m ago"),
    "menu rows must show the health age"
  );
  assert(
    documentShim.getElementById("cameras-menu-count").textContent === "20",
    "the trigger count mirrors the catalog size"
  );
  const summary = documentShim.getElementById("cameras-menu-summary");
  assert(
    summary.textContent === "20 of 20 cameras · 20 selected",
    `unexpected grid summary: ${summary.textContent}`
  );

  // ---- Search filtering and the empty state
  const search = shell.search;
  search.value = "Camera 17";
  search.dispatch("input");
  assert(
    menuList.querySelectorAll(".cameras-menu-item").length === 1,
    "a unique name search must narrow the list to one row"
  );
  assert(shell.empty.hidden === true, "empty state stays hidden while rows match");
  search.value = "cam-05";
  search.dispatch("input");
  assert(
    menuList.querySelectorAll(".cameras-menu-item").length === 1,
    "search must also match the camera id"
  );
  search.value = "attic";
  search.dispatch("input");
  assert(
    menuList.querySelectorAll(".cameras-menu-item").length === 1,
    "search must also match the location"
  );
  search.value = "no-such-camera";
  search.dispatch("input");
  assert(
    menuList.querySelectorAll(".cameras-menu-item").length === 0,
    "a miss must render no rows"
  );
  assert(shell.empty.hidden === false, "the empty state must show on a miss");
  search.value = "";
  search.dispatch("input");
  assert(
    menuList.querySelectorAll(".cameras-menu-item").length === 20,
    "clearing the search must restore every row"
  );

  // ---- Bulk actions operate on the whole catalog
  documentShim.getElementById("cameras-menu-select-none").click();
  assert(
    switcher.getSelectedCameraIds().length === 0,
    "Select none must empty the grid selection"
  );
  assert(
    summary.textContent === "20 of 20 cameras · 0 selected",
    `unexpected summary after select none: ${summary.textContent}`
  );
  assert(
    menuList
      .querySelectorAll(".cameras-menu-item")
      .filter((row) => row.getAttribute("aria-checked") === "true").length === 0,
    "no row may stay checked after Select none"
  );
  documentShim.getElementById("cameras-menu-select-all").click();
  assert(
    switcher.getSelectedCameraIds().length === 20,
    "Select all must restore every camera"
  );

  // ---- Open, keyboard focus, and Escape focus return
  shell.trigger.click();
  assert(shell.panel.hidden === false, "the trigger must open the panel");
  assert(
    shell.trigger.getAttribute("aria-expanded") === "true",
    "opening must flip aria-expanded"
  );
  assert(documentShim.activeElement === search, "opening must focus the search input");
  search.dispatch("keydown", { key: "ArrowDown" });
  assert(
    documentShim.activeElement === menuList.querySelectorAll(".cameras-menu-item")[0],
    "ArrowDown must focus the first visible row"
  );
  search.dispatch("keydown", { key: "Escape" });
  assert(shell.panel.hidden === true, "Escape must close the panel");
  assert(
    shell.trigger.getAttribute("aria-expanded") === "false",
    "closing must reset aria-expanded"
  );
  assert(documentShim.activeElement === shell.trigger, "Escape must return focus to the trigger");
  assert(search.value === "", "closing must clear the search input");

  // ---- Focus mode: radio rows, single-select semantics, auto-close
  switcher.setMode("focus");
  assert(menuList.getAttribute("role") === "radiogroup", "focus list must be a radiogroup");
  assert(
    menuList.querySelectorAll(".cameras-menu-item")[0].getAttribute("role") === "radio",
    "focus rows must be radios"
  );
  assert(shell.actions.hidden === true, "bulk actions must hide in Focus mode");
  const firstChip = container.querySelectorAll(".camera-chip")[0];
  assert(firstChip.getAttribute("aria-current") === "true", "active chip exposes aria-current");
  assert(firstChip.getAttribute("aria-pressed") === null, "focus chips drop aria-pressed");
  assert(firstChip.className.includes("active"), "active chip carries the active class");

  shell.trigger.click();
  menuList.querySelectorAll(".cameras-menu-item")[2].click();
  assert(switcher.activeCameraId === cameras[2].id, "row activation focuses the camera");
  assert(shell.panel.hidden === true, "focus activation must close the menu");
  assert(documentShim.activeElement === shell.trigger, "focus activation returns the focus");
  const focusedChip = container.querySelectorAll(".camera-chip")[2];
  assert(focusedChip.getAttribute("aria-current") === "true", "focused chip exposes aria-current");
  assert(
    container.querySelectorAll(".camera-chip")[0].getAttribute("aria-current") === "false",
    "only the focused chip reports aria-current=true"
  );
  assert(focusedChip.className.includes("active"), "the focused chip carries the active class");

  console.log(
    "OK compact chips, menu rows, search, bulk select, Grid/Focus ARIA, Escape focus"
  );
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
