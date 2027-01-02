"""CRUD REST endpoints for configured spatial zones (include/exclude masks)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from lookout.adapters.web.routes.cameras import _require_optional_api_key
from lookout.config.schema import PolygonZoneConfig
from lookout.providers.config_io import ConfigWriteError, atomic_write_config

router = APIRouter(tags=["zones"])


def _zone_detail(zone: PolygonZoneConfig) -> dict[str, Any]:
    return {
        "id": zone.id,
        "name": zone.name,
        "camera_id": zone.camera_id,
        "polygon": [[float(x), float(y)] for x, y in zone.polygon],
        "mode": getattr(zone, "mode", "include"),
        "ignore_categories": list(getattr(zone, "ignore_categories", None) or []),
    }


def _zone_summary(zone: Any) -> dict[str, Any]:
    return {
        "id": zone.id,
        "name": zone.name,
        "camera_id": zone.camera_id,
    }


def _require_zones(request: Request) -> tuple[Any, list[Any]]:
    config = getattr(request.app.state, "config", None)
    if config is None:
        raise HTTPException(status_code=500, detail="Configuration not available") from None
    zones = getattr(config, "zones", None)
    if zones is None:
        zones = []
        config.zones = zones
    return config, zones


def _persist_zones(
    request: Request,
    config: Any,
    zones: list[Any],
    before: list[Any],
) -> None:
    config_path = getattr(request.app.state, "config_path", None)
    if not config_path:
        return
    try:
        atomic_write_config(config, config_path)
    except (ConfigWriteError, OSError) as exc:
        zones[:] = before
        raise HTTPException(status_code=422, detail=f"Failed to persist zones: {exc}") from exc


@router.get("/zones")
async def list_zones(
    request: Request,
    detail: bool = Query(False),
) -> dict[str, Any]:
    """List configured zones; the default payload stays the narrow viewer contract."""
    config = getattr(request.app.state, "config", None)
    zones = list(getattr(config, "zones", None) or [])
    if detail:
        return {"zones": [_zone_detail(zone) for zone in zones]}
    return {"zones": [_zone_summary(zone) for zone in zones]}


@router.get("/zones/{zone_id}")
async def get_zone(zone_id: str, request: Request) -> dict[str, Any]:
    """Return one zone's full geometry and filter configuration."""
    _config, zones = _require_zones(request)
    for zone in zones:
        if getattr(zone, "id", None) == zone_id:
            return {"zone": _zone_detail(zone)}
    raise HTTPException(status_code=404, detail=f"Zone '{zone_id}' not found") from None


@router.post("/zones")
async def create_zone(payload: PolygonZoneConfig, request: Request) -> dict[str, Any]:
    """Create and persist one zone."""
    _require_optional_api_key(request)
    config, zones = _require_zones(request)
    if any(getattr(zone, "id", None) == payload.id for zone in zones):
        raise HTTPException(status_code=409, detail=f"Zone '{payload.id}' already exists") from None
    before = list(zones)
    zones.append(payload)
    _persist_zones(request, config, zones, before)
    return {"status": "ok", "zone": _zone_detail(payload)}


@router.put("/zones/{zone_id}")
async def update_zone(zone_id: str, payload: PolygonZoneConfig, request: Request) -> dict[str, Any]:
    """Replace one zone's configuration and persist it."""
    _require_optional_api_key(request)
    if payload.id != zone_id:
        raise HTTPException(
            status_code=422, detail="Body zone id must match the path zone id"
        ) from None
    config, zones = _require_zones(request)
    index = next(
        (i for i, zone in enumerate(zones) if getattr(zone, "id", None) == zone_id),
        None,
    )
    if index is None:
        raise HTTPException(status_code=404, detail=f"Zone '{zone_id}' not found") from None
    before = list(zones)
    zones[index] = payload
    _persist_zones(request, config, zones, before)
    return {"status": "ok", "zone": _zone_detail(payload)}


@router.delete("/zones/{zone_id}")
async def delete_zone(zone_id: str, request: Request) -> dict[str, Any]:
    """Delete one zone and persist the change."""
    _require_optional_api_key(request)
    config, zones = _require_zones(request)
    index = next(
        (i for i, zone in enumerate(zones) if getattr(zone, "id", None) == zone_id),
        None,
    )
    if index is None:
        raise HTTPException(status_code=404, detail=f"Zone '{zone_id}' not found") from None
    before = list(zones)
    zones.pop(index)
    _persist_zones(request, config, zones, before)
    return {"status": "deleted", "id": zone_id}
