/**
 * Promise-returning destructive-action confirmation.
 *
 * The dialog is built into `#confirm-layer` (or an injected layer), traps focus
 * on Cancel, closes on Escape or a backdrop click, restores the previously
 * focused element, and resolves exactly once.
 */
export function confirmDestructive({
  title = "Are you sure?",
  body = "",
  confirmLabel = "Delete",
  cancelLabel = "Cancel",
  layer = null,
  documentRef = globalThis.document,
} = {}) {
  return new Promise((resolve) => {
    if (!documentRef) {
      resolve(false);
      return;
    }
    const host =
      layer ||
      documentRef.getElementById("confirm-layer") ||
      documentRef.body;
    if (!host) {
      resolve(false);
      return;
    }

    const previousFocus = documentRef.activeElement || null;
    const dialog = documentRef.createElement("div");
    dialog.className = "confirm-dialog";
    dialog.setAttribute("role", "dialog");
    dialog.setAttribute("aria-modal", "true");
    dialog.setAttribute("aria-labelledby", "confirm-dialog-title");
    dialog.setAttribute("aria-describedby", "confirm-dialog-body");

    const titleEl = documentRef.createElement("div");
    titleEl.className = "confirm-title";
    titleEl.id = "confirm-dialog-title";
    titleEl.textContent = title;
    dialog.appendChild(titleEl);

    const bodyEl = documentRef.createElement("div");
    bodyEl.className = "confirm-body";
    bodyEl.id = "confirm-dialog-body";
    bodyEl.textContent = body;
    dialog.appendChild(bodyEl);

    const actions = documentRef.createElement("div");
    actions.className = "confirm-actions";
    const cancelBtn = documentRef.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.className = "btn confirm-cancel";
    cancelBtn.textContent = cancelLabel;
    const confirmBtn = documentRef.createElement("button");
    confirmBtn.type = "button";
    confirmBtn.className = "btn btn-danger confirm-confirm";
    confirmBtn.textContent = confirmLabel;
    actions.appendChild(cancelBtn);
    actions.appendChild(confirmBtn);
    dialog.appendChild(actions);

    host.hidden = false;
    host.appendChild(dialog);

    let settled = false;
    const settle = (value) => {
      if (settled) return;
      settled = true;
      if (typeof documentRef.removeEventListener === "function") {
        documentRef.removeEventListener("keydown", onKeydown);
      }
      if (dialog.parentNode) dialog.parentNode.removeChild(dialog);
      if (typeof host.replaceChildren === "function") host.replaceChildren();
      else host.innerHTML = "";
      host.hidden = true;
      if (previousFocus && typeof previousFocus.focus === "function") {
        previousFocus.focus();
      }
      resolve(value);
    };

    const onKeydown = (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        settle(false);
      }
    };

    cancelBtn.addEventListener("click", () => settle(false));
    confirmBtn.addEventListener("click", () => settle(true));
    dialog.addEventListener("keydown", onKeydown);
    if (typeof documentRef.addEventListener === "function") {
      documentRef.addEventListener("keydown", onKeydown);
    }
    host.addEventListener("click", (event) => {
      if (event.target === host) settle(false);
    });

    if (typeof cancelBtn.focus === "function") cancelBtn.focus();
  });
}
