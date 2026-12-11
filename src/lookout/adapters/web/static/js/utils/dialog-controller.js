/**
 * Shared dialog accessibility primitives.
 *
 * The viewer keeps its three main dialogs on the existing `.modal-backdrop`
 * markup, so this module owns the parts that must be identical everywhere:
 * focusable discovery, Tab wrapping, truthful `hidden`/`inert` state, and an
 * open/close controller that moves focus in, closes on Escape and restores the
 * trigger. It only touches `document` through an injectable reference so the
 * headless DOM harness can drive it without a browser.
 */

const FOCUSABLE_SELECTOR =
  'button, a[href], input, select, textarea, [tabindex]:not([tabindex="-1"])';

/** Return the dialog's focusable elements in document order. */
export function dialogFocusableElements(dialog, { documentRef, windowRef } = {}) {
  if (!dialog) return [];
  const doc =
    documentRef ||
    dialog.ownerDocument ||
    (typeof document !== "undefined" ? document : null);
  const view =
    windowRef ||
    (doc && doc.defaultView) ||
    (typeof window !== "undefined" ? window : null);
  return Array.from(dialog.querySelectorAll(FOCUSABLE_SELECTOR)).filter((el) => {
    if (el.disabled) return false;
    if (el.hidden) return false;
    if (el.getAttribute && el.getAttribute("aria-hidden") === "true") return false;
    if (view && typeof view.getComputedStyle === "function") {
      const style = view.getComputedStyle(el);
      if (style && (style.display === "none" || style.visibility === "hidden")) {
        return false;
      }
    }
    if (typeof el.getClientRects !== "function") return true;
    return el.getClientRects().length > 0;
  });
}

/** Wrap Tab/Shift+Tab at the dialog edges and recover escaped focus. */
export function trapTabKey(event, dialog, { first, last, focusables, shiftKey } = {}) {
  if (!dialog) return;
  const list = focusables || dialogFocusableElements(dialog);
  if (!list.length) return;
  const firstEl = first || list[0];
  const lastEl = last || list[list.length - 1];
  const backward = shiftKey === undefined ? Boolean(event.shiftKey) : Boolean(shiftKey);
  const doc =
    dialog.ownerDocument || (typeof document !== "undefined" ? document : null);
  const active = doc ? doc.activeElement : null;
  if (backward && active === firstEl) {
    if (typeof event.preventDefault === "function") event.preventDefault();
    lastEl.focus();
  } else if (!backward && active === lastEl) {
    if (typeof event.preventDefault === "function") event.preventDefault();
    firstEl.focus();
  } else if (active && !dialog.contains(active)) {
    if (typeof event.preventDefault === "function") event.preventDefault();
    firstEl.focus();
  }
}

/** Toggle the truthful open/closed state of a `.modal-backdrop` dialog. */
export function setDialogVisibility(dialog, open) {
  if (!dialog) return;
  if (open) {
    dialog.hidden = false;
    dialog.classList.add("open");
    setDialogInert(dialog, false);
  } else {
    dialog.classList.remove("open");
    dialog.hidden = true;
    setDialogInert(dialog, true);
  }
}

function setDialogInert(dialog, inert) {
  if (inert) {
    dialog.setAttribute("inert", "");
  } else {
    dialog.removeAttribute("inert");
  }
  // The property reflects the attribute in modern engines; assigning it keeps
  // the headless shim and engines without reflection equally truthful.
  try {
    dialog.inert = inert;
  } catch (_error) {
    // The attribute above remains authoritative when the property is readonly.
  }
}

/** Open/close lifecycle for one dialog element. */
export class DialogController {
  constructor({
    dialog,
    onClose = null,
    initialFocus = null,
    restoreFocus = true,
    documentRef = null,
  } = {}) {
    this.dialog = dialog || null;
    this.onClose = onClose;
    this.initialFocus = initialFocus;
    this.restoreFocus = restoreFocus;
    this.documentRef =
      documentRef ||
      (dialog && dialog.ownerDocument) ||
      (typeof document !== "undefined" ? document : null);
    this._open = false;
    this._lastFocused = null;
    this._handleKeydown = this._handleKeydown.bind(this);
  }

  get isOpen() {
    return this._open;
  }

  open() {
    if (!this.dialog || this._open) return;
    // Store the trigger before any focus move so restoration is deterministic.
    this._lastFocused = this.documentRef ? this.documentRef.activeElement : null;
    setDialogVisibility(this.dialog, true);
    this._open = true;
    if (this.documentRef) {
      this.documentRef.addEventListener("keydown", this._handleKeydown);
    }
    this.focusFirst();
  }

  close() {
    if (!this.dialog || !this._open) return;
    this._open = false;
    if (this.documentRef) {
      this.documentRef.removeEventListener("keydown", this._handleKeydown);
    }
    setDialogVisibility(this.dialog, false);
    if (typeof this.onClose === "function") this.onClose();
    const trigger = this._lastFocused;
    this._lastFocused = null;
    if (
      this.restoreFocus &&
      trigger &&
      trigger.isConnected !== false &&
      typeof trigger.focus === "function"
    ) {
      trigger.focus();
    }
  }

  focusFirst() {
    if (!this.dialog) return;
    const initial = this._resolveInitialFocus();
    if (initial && typeof initial.focus === "function") {
      initial.focus();
      return;
    }
    const focusables = dialogFocusableElements(this.dialog);
    if (focusables.length) {
      focusables[0].focus();
      return;
    }
    this.dialog.setAttribute("tabindex", "-1");
    if (typeof this.dialog.focus === "function") this.dialog.focus();
  }

  _resolveInitialFocus() {
    const initial = this.initialFocus;
    if (!initial) return null;
    if (typeof initial === "string") {
      return this.dialog ? this.dialog.querySelector(initial) : null;
    }
    return initial;
  }

  _handleKeydown(event) {
    if (!this.dialog || !this._open) return;
    if (event.key === "Escape") {
      if (typeof event.preventDefault === "function") event.preventDefault();
      this.close();
    } else if (event.key === "Tab") {
      trapTabKey(event, this.dialog);
    }
  }
}
