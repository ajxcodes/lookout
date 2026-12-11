/**
 * Human-readable event category labels.
 *
 * The DOM must never expose a raw token such as `known_pet`. Known categories
 * map to their display label; unknown tokens are title-cased with underscores
 * replaced, so a new server category still renders as prose.
 */

export const CATEGORY_LABELS = {
  all: "All",
  all_events: "All events",
  doorbell: "Doorbell",
  person: "Person",
  resident: "Resident",
  verified_resident: "Verified resident",
  vehicle: "Vehicle",
  courier: "Courier",
  courier_delivery: "Courier delivery",
  food: "Food",
  food_delivery: "Food delivery",
  package: "Package",
  package_event: "Package",
  pet: "Pet",
  known_pet: "Known pet",
  pet_elimination: "Pet elimination",
  animal_wildlife: "Wildlife",
  wildlife: "Wildlife",
  threat: "Threat",
  security_intrusion: "Security intrusion",
  unknown_visitor: "Unknown visitor",
  audio: "Audio",
  acoustic_anomaly: "Acoustic anomaly",
  manual_capture: "Manual capture",
  false_positive: "False positive",
  abstained: "Unclassified",
  ignored: "Ignored",
};

function titleCase(token) {
  if (!token) return "";
  return token.charAt(0).toUpperCase() + token.slice(1);
}

export function humanizeCategory(category) {
  const key = String(category ?? "")
    .trim()
    .toLowerCase();
  if (!key) return "Unknown";
  if (Object.prototype.hasOwnProperty.call(CATEGORY_LABELS, key)) {
    return CATEGORY_LABELS[key];
  }
  return key
    .split(/[_\s]+/)
    .filter(Boolean)
    .map(titleCase)
    .join(" ");
}
