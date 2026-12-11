"""Read-only REST endpoint for the configured spatial zone vocabulary."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

router = APIRouter(tags=["zones"])


@router.get("/zones")
async def list_zones(request: Request) -> dict[str, Any]:
    """Return the configured zone id/name/camera list for viewer filters.

    The payload is deliberately narrow: the viewer only needs a stable id, a
    human label and the zone's camera to build its filter dropdown. Geometry
    and every other zone field stay server-side.
    """
    config = getattr(request.app.state, "config", None)
    zones = []
    for zone in getattr(config, "zones", None) or []:
        zones.append(
            {
                "id": zone.id,
                "name": zone.name,
                "camera_id": zone.camera_id,
            }
        )
    return {"zones": zones}
