/**
 * Render the read-only "Why this match" explanation (#294).
 *
 * The payload is a projection of the matcher's decision: a matched box shows
 * the winning score/source/threshold, the ambiguity margin, and the exact
 * reference the matcher used; an unknown box shows a named rejection reason and
 * the ranked candidates. Only a matched box with a verified ``reference`` ever
 * creates an ``<img>``, so a rejected candidate can never display a saved
 * resident's photo.
 *
 * Every node is built with ``createElement``/``textContent``; payload strings
 * never reach ``innerHTML``.
 */
import { resolveUrl } from "./url.js";

const _SOURCE_FALLBACK = "recognition provider";

/** Classify the explanation state for an event payload. */
export function matchExplanationState(eventItem) {
  const block = eventItem && eventItem.match_explanation;
  if (!block || typeof block !== "object") return "absent";
  if (block.status === "matched") return "matched";
  if (block.status === "unknown") return "unknown";
  return "not_applicable";
}

function _formatScore(value) {
  const number = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(number)) return "—";
  return number.toFixed(3);
}

function _title(value) {
  const node = document.createElement("h4");
  node.className = "match-explanation-title";
  node.textContent = value;
  return node;
}

function _verdict(value) {
  const node = document.createElement("p");
  node.className = "match-explanation-verdict";
  node.textContent = value;
  return node;
}

function _warning(value) {
  const node = document.createElement("p");
  node.className = "match-explanation-warning";
  node.textContent = value;
  return node;
}

function _detail(value) {
  const node = document.createElement("p");
  node.className = "match-explanation-detail";
  node.textContent = value;
  return node;
}

function _reason(value) {
  const node = document.createElement("p");
  node.className = "match-explanation-reason";
  node.textContent = value;
  return node;
}

function _facts() {
  const node = document.createElement("dl");
  node.className = "match-explanation-facts";
  return node;
}

function _candidateList() {
  const node = document.createElement("ul");
  node.className = "match-explanation-candidates";
  node.setAttribute("aria-label", "Evaluated candidates");
  return node;
}

function _actions() {
  const node = document.createElement("div");
  node.className = "match-explanation-actions";
  return node;
}

function _fact(list, term, value) {
  const dt = document.createElement("dt");
  dt.className = "match-explanation-detail";
  dt.textContent = term;
  const dd = document.createElement("dd");
  dd.className = "match-explanation-detail";
  dd.textContent = value;
  list.appendChild(dt);
  list.appendChild(dd);
}

function _renderMatchedBox(node, box, block, options, resolve) {
  const name = typeof box.entity_name === "string" && box.entity_name ? box.entity_name : "Matched entity";

  if (typeof box.reference === "string" && box.reference) {
    const img = document.createElement("img");
    img.className = "match-explanation-photo";
    img.src = resolve(box.reference);
    img.alt = `${name} reference photo`;
    node.appendChild(img);
  }

  node.appendChild(_verdict(`Matched ${name}`));

  const facts = _facts();
  _fact(facts, "Score", _formatScore(box.score));
  _fact(facts, "Source", box.source_label || box.source || _SOURCE_FALLBACK);
  _fact(facts, "Threshold", _formatScore(box.threshold));
  _fact(facts, "Ambiguity margin", _formatScore(block.ambiguity_margin));
  node.appendChild(facts);

  if (box.threshold_met === false || box.margin_met === false) {
    const reasons = [];
    if (box.threshold_met === false) reasons.push("it stayed below the confidence threshold");
    if (box.margin_met === false) reasons.push("it did not lead the runner-up by the ambiguity margin");
    node.appendChild(_warning(`This match is weak: ${reasons.join(" and ")}.`));
  }

  const candidates = Array.isArray(box.candidates) ? box.candidates : [];
  const runnerUp = candidates
    .filter((candidate) => !candidate.accepted)
    .sort((a, b) => Number(b.score) - Number(a.score))[0];
  if (runnerUp) {
    node.appendChild(
      _detail(`Runner-up: ${runnerUp.name || "unknown"} (${_formatScore(runnerUp.score)})`)
    );
  }

  const actions = _actions();

  if (typeof box.entity_id === "string" && box.entity_id) {
    const anchor = document.createElement("a");
    anchor.className = "match-explanation-action";
    anchor.href = `?open=settings&section=entity-catalog&entity=${encodeURIComponent(box.entity_id)}`;
    anchor.textContent = "View catalog entry";
    anchor.setAttribute("aria-label", `Open ${name} in the entity catalog`);
    if (typeof options.onOpenCatalog === "function") {
      anchor.addEventListener("click", (event) => {
        if (event && typeof event.preventDefault === "function") event.preventDefault();
        options.onOpenCatalog(box.entity_id);
      });
    }
    actions.appendChild(anchor);
  }

  if (typeof options.correctionIndexFor === "function" && typeof options.onCorrectMatch === "function") {
    const index = options.correctionIndexFor(name);
    if (Number.isInteger(index) && index >= 0) {
      const button = document.createElement("button");
      button.className = "match-explanation-action";
      button.type = "button";
      button.textContent = "Correct this match";
      button.setAttribute("aria-label", `Correct the match for ${name}`);
      button.addEventListener("click", () => options.onCorrectMatch(index));
      actions.appendChild(button);
    }
  }

  if (actions.children.length > 0) node.appendChild(actions);
}

function _renderUnknownBox(node, box) {
  node.appendChild(_verdict("Not matched"));
  node.appendChild(_reason(box.reason_label || box.reason || "No confident match"));

  const candidates = Array.isArray(box.candidates) ? box.candidates : [];
  if (candidates.length > 0) {
    const list = _candidateList();
    candidates.forEach((candidate) => {
      const item = document.createElement("li");
      item.textContent = `${candidate.name || "Unknown"} — ${_formatScore(candidate.score)} (${
        candidate.source_label || candidate.source || _SOURCE_FALLBACK
      })`;
      list.appendChild(item);
    });
    node.appendChild(list);
  }
}

/**
 * Render the explanation into ``container`` and return the state.
 *
 * Options: ``resolveUrlFn``, ``correctionIndexFor(entityName)``,
 * ``onCorrectMatch(index)``, ``onOpenCatalog(entityId)``.
 */
export function renderMatchExplanation(container, eventItem, options = {}) {
  if (!container) return "absent";
  container.innerHTML = "";
  const state = matchExplanationState(eventItem);
  const block = eventItem && eventItem.match_explanation;
  const boxes = block && Array.isArray(block.boxes) ? block.boxes : [];
  if (state === "absent" || state === "not_applicable" || boxes.length === 0) {
    container.hidden = true;
    return state;
  }
  container.hidden = false;

  const resolve = typeof options.resolveUrlFn === "function" ? options.resolveUrlFn : resolveUrl;
  container.appendChild(_title("Why this match"));

  boxes.forEach((box) => {
    if (!box || typeof box !== "object") return;
    const node = document.createElement("div");
    node.className = "match-explanation-box";
    if (box.status !== "matched") {
      node.classList.add("match-explanation-rejected");
      _renderUnknownBox(node, box);
    } else {
      _renderMatchedBox(node, box, block, options, resolve);
    }
    container.appendChild(node);
  });

  return state;
}
