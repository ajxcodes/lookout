/**
 * Shared quiet-hours window DOM helpers.
 *
 * Used by both the global Notifications controls and the per-camera override
 * UI. Windows are `{start, end, days}` objects where days are weekday integers
 * (0 = Monday .. 6 = Sunday); an empty days list means every day.
 */

export const WEEKDAYS = [
  { value: 0, label: "Mon" },
  { value: 1, label: "Tue" },
  { value: 2, label: "Wed" },
  { value: 3, label: "Thu" },
  { value: 4, label: "Fri" },
  { value: 5, label: "Sat" },
  { value: 6, label: "Sun" },
];

function createDayControl(day, selected) {
  const label = document.createElement("label");
  label.className = "quiet-window-day";
  const input = document.createElement("input");
  input.type = "checkbox";
  input.value = String(day.value);
  input.checked = Boolean(selected && selected.includes(day.value));
  const text = document.createElement("span");
  text.textContent = day.label;
  label.appendChild(input);
  label.appendChild(text);
  return label;
}

export function createQuietWindowRow(windowData = {}) {
  const row = document.createElement("div");
  row.className = "quiet-window-row";

  const start = document.createElement("input");
  start.className = "quiet-window-start";
  start.type = "text";
  start.placeholder = "22:00";
  start.value = windowData.start || "";
  start.setAttribute("aria-label", "Quiet window start (HH:MM)");

  const end = document.createElement("input");
  end.className = "quiet-window-end";
  end.type = "text";
  end.placeholder = "06:00";
  end.value = windowData.end || "";
  end.setAttribute("aria-label", "Quiet window end (HH:MM)");

  const days = document.createElement("div");
  days.className = "quiet-window-days";
  const selectedDays = Array.isArray(windowData.days) ? windowData.days : [];
  WEEKDAYS.forEach((day) => {
    days.appendChild(createDayControl(day, selectedDays));
  });

  const remove = document.createElement("button");
  remove.className = "quiet-window-remove";
  remove.type = "button";
  remove.textContent = "Remove";
  remove.addEventListener("click", () => {
    row.remove();
  });

  row.appendChild(start);
  row.appendChild(end);
  row.appendChild(days);
  row.appendChild(remove);
  return row;
}

export function appendQuietWindow(container, windowData = {}) {
  if (!container) return null;
  const row = createQuietWindowRow(windowData);
  container.appendChild(row);
  return row;
}

export function renderQuietWindows(container, windows = []) {
  if (!container) return;
  container.textContent = "";
  for (const windowData of windows || []) {
    container.appendChild(createQuietWindowRow(windowData || {}));
  }
}

export function collectQuietWindows(container) {
  if (!container) return [];
  const rows = container.querySelectorAll(".quiet-window-row");
  const result = [];
  for (const row of rows) {
    const start = (row.querySelector(".quiet-window-start")?.value || "").trim();
    const end = (row.querySelector(".quiet-window-end")?.value || "").trim();
    const days = [];
    row.querySelectorAll(".quiet-window-day").forEach((dayLabel) => {
      const input = dayLabel.querySelector("input");
      if (input && input.checked) days.push(Number(input.value));
    });
    if (!start && !end && days.length === 0) continue;
    if (!start || !end) {
      throw new Error("Quiet-hours window requires both a start and an end time");
    }
    result.push({ start, end, days });
  }
  return result;
}
