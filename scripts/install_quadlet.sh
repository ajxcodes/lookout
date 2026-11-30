#!/usr/bin/env bash
# Install the tracked Lookout quadlet unit for the current user.
#
# Idempotent: safe to re-run after editing deploy/quadlet/lookout.container.
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "${script_dir}/.." && pwd)"
unit_source="${repo_root}/deploy/quadlet/lookout.container"
unit_dir="${XDG_CONFIG_HOME:-${HOME}/.config}/containers/systemd"
unit_dest="${unit_dir}/lookout.container"

if [[ ! -f "${unit_source}" ]]; then
  echo "Missing quadlet unit: ${unit_source}" >&2
  exit 1
fi

mkdir -p "${unit_dir}"
install -m 0644 "${unit_source}" "${unit_dest}"

# Quadlet generates lookout.service from lookout.container at daemon-reload
# time, so the unit is marked "generated" and `systemctl --user enable` fails
# with "unit is transient or generated" on podman 4.9.x. Boot autostart comes
# from the unit's [Install] WantedBy=default.target, which the generator applies
# automatically; start (not enable) is all the installer needs to do.
systemctl --user daemon-reload
systemctl --user start lookout.service

echo "Installed ${unit_dest}"
echo "Boot autostart comes from [Install] WantedBy=default.target (no enable needed)."
echo "Inspect status with: systemctl --user status lookout.service"
