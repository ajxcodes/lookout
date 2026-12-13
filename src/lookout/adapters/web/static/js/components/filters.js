/**
 * Taxonomy and category filter chips component.
 *
 * Each chip id is a canonical server-side filter token: the server resolves it
 * to a real predicate (category allow-list, exclusions, minimum threat, or
 * metadata kind) instead of receiving a display label as a category.
 */
export class CategoryFilter {
  constructor({ container, onFilterChange }) {
    this.container = container;
    this.onFilterChange = onFilterChange;
    this.activeFilter = "all";
    this.counts = {};

    this.filters = [
      { id: "all", label: "All" },
      { id: "all_events", label: "All events" },
      { id: "doorbell", label: "Doorbell" },
      { id: "person", label: "Person" },
      { id: "resident", label: "Residents" },
      { id: "vehicle", label: "Vehicles" },
      { id: "courier", label: "Couriers" },
      { id: "food", label: "Food" },
      { id: "package", label: "Packages" },
      { id: "pet", label: "Pets" },
      { id: "known_pet", label: "Known pet" },
      { id: "pet_elimination", label: "Pet Elimination" },
      { id: "wildlife", label: "Wildlife" },
      { id: "threat", label: "Threats" },
      { id: "audio", label: "Audio" },
      { id: "manual_capture", label: "Manual" },
      { id: "ignored", label: "Ignored" },
    ];

    this.render();
  }

  setFilter(filterId, { emit = true } = {}) {
    this.activeFilter = filterId;
    this.render();
    if (emit && this.onFilterChange) {
      this.onFilterChange(filterId);
    }
  }

  /** Store the per-chip membership counts returned by the counts endpoint. */
  setCounts(counts) {
    this.counts = counts && typeof counts === "object" ? { ...counts } : {};
    this.render();
  }

  /** Human label for the active chip, used by filter-specific empty copy. */
  getActiveLabel() {
    const active = this.filters.find((f) => f.id === this.activeFilter);
    return active ? active.label : "All";
  }

  render() {
    if (!this.container) return;
    this.container.innerHTML = "";

    this.filters.forEach((f) => {
      const chip = document.createElement("button");
      chip.className = `filter-chip ${f.id === this.activeFilter ? "active" : ""}`;
      chip.dataset.cat = f.id;
      chip.setAttribute("aria-pressed", f.id === this.activeFilter ? "true" : "false");

      const label = document.createElement("span");
      label.className = "filter-label";
      label.textContent = f.label;
      chip.appendChild(label);

      const count = this.counts[f.id];
      if (typeof count === "number" && Number.isFinite(count)) {
        const badge = document.createElement("span");
        badge.className = "filter-count";
        badge.textContent = String(count);
        chip.appendChild(badge);
      }

      chip.addEventListener("click", () => {
        this.setFilter(f.id);
      });

      this.container.appendChild(chip);
    });
  }
}
