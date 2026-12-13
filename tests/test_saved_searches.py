"""Domain tests for saved event searches (#292)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from lookout.domain.saved_searches import (
    DuplicateSavedSearchNameError,
    SavedEventSearch,
    SavedSearchError,
    SavedSearchFilters,
    SavedSearchTimeRange,
    duplicated_saved_search,
    filters_from_query_params,
    has_saved_search_params,
    new_saved_search,
    normalize_saved_search_name,
    renamed_saved_search,
    resolve_time_window,
    saved_search_name_key,
)


def test_filters_validate_chip_category_threat_and_unknown_fields() -> None:
    with pytest.raises(SavedSearchError):
        SavedSearchFilters.from_dict({"filter": "courier", "category": "courier"})

    alias = SavedSearchFilters.from_dict({"filter": "manual"})
    category_alias = SavedSearchFilters.from_dict({"category": "manual"})
    assert alias.filter_key == "manual_capture"
    assert category_alias.filter_key == "manual_capture"
    assert SavedSearchFilters.from_dict({"filter": "false_positive"}).filter_key == "ignored"
    assert SavedSearchFilters.from_dict({"filter": "abstained"}).filter_key == "abstained"

    assert SavedSearchFilters.from_dict({"filter": "courier", "min_threat": 0}).min_threat is None
    assert SavedSearchFilters.from_dict({"filter": "courier", "min_threat": 4}).min_threat == 4
    for invalid in (-1, 5, 99):
        with pytest.raises(SavedSearchError):
            SavedSearchFilters.from_dict({"filter": "courier", "min_threat": invalid})

    with pytest.raises(SavedSearchError):
        SavedSearchFilters.from_dict({"filter": "courier", "unknown": True})
    tolerant = SavedSearchFilters.from_dict(
        {"filter": "courier", "unknown": True, "time": {"preset": "24h", "extra": 1}},
        strict=False,
    )
    assert tolerant.filter_key == "courier"
    assert tolerant.time.preset == "24h"

    assert SavedSearchFilters.from_dict({"filter": "all"}).filter_key == "all"
    assert SavedSearchFilters.from_dict({}).filter_key is None
    assert SavedSearchFilters.from_dict({"query": "  delivery   van  "}).query == "delivery van"
    assert SavedSearchFilters.from_dict(
        {"camera_ids": ["cam-front", "cam-front", " cam-side ", ""]}
    ).camera_ids == ("cam-front", "cam-side")


def test_time_range_keeps_relative_tokens_and_normalizes_custom_instants() -> None:
    for preset in ("hour", "day", "24h"):
        with pytest.raises(SavedSearchError):
            SavedSearchTimeRange(preset=preset, start=datetime.now(UTC))
    with pytest.raises(SavedSearchError):
        SavedSearchTimeRange(preset="custom", start=datetime.now(UTC))
    with pytest.raises(SavedSearchError):
        SavedSearchTimeRange(
            preset="custom",
            start=datetime.now(UTC),
            end=datetime.now(UTC) - timedelta(minutes=1),
        )

    start = datetime(2026, 12, 1, 11, 0)
    end = datetime(2026, 12, 1, 13, 0)
    custom = SavedSearchTimeRange(preset="custom", start=start, end=end)
    assert custom.start is not None and custom.start.tzinfo is UTC
    assert custom.end is not None and custom.end.tzinfo is UTC

    now = datetime(2026, 12, 13, 18, 30, tzinfo=UTC)
    hour_start, hour_end = resolve_time_window(SavedSearchTimeRange(preset="hour"), now)
    assert hour_start == now - timedelta(hours=1)
    assert hour_end == now
    day_start, day_end = resolve_time_window(SavedSearchTimeRange(preset="day"), now)
    assert day_start is not None and day_end is not None
    assert day_end - day_start == timedelta(days=1)
    later = now + timedelta(hours=2)
    assert resolve_time_window(SavedSearchTimeRange(preset="hour"), later)[0] != hour_start
    assert resolve_time_window(custom, now) == (custom.start, custom.end)
    assert resolve_time_window(SavedSearchTimeRange(), now) == (None, None)


def test_canonical_query_round_trip_preserves_filters() -> None:
    filters = SavedSearchFilters.from_dict(
        {
            "version": 1,
            "filter": "vehicle",
            "query": "delivery",
            "camera_ids": ["cam-front", "cam-side"],
            "zone_id": "driveway",
            "entity": "Silver Sedan",
            "min_threat": 2,
            "time": {"preset": "24h"},
        }
    )
    query = filters.to_query_string()
    assert query == (
        "filter=vehicle&query=delivery&camera_ids=cam-front&camera_ids=cam-side"
        "&zone_id=driveway&entity=Silver+Sedan&min_threat=2&time=24h&saved=1"
    )
    assert filters_from_query_params(query) == filters
    assert query.split("&")[-1] == "saved=1"
    assert has_saved_search_params(query) is True
    assert has_saved_search_params("filter=vehicle") is False
    assert filters_from_query_params(f"{query}&unexpected=value") == filters

    custom = SavedSearchFilters.from_dict(
        {
            "filter": "courier",
            "time": {
                "preset": "custom",
                "start": "2026-12-01T11:00:00+00:00",
                "end": "2026-12-01T13:00:00+00:00",
            },
        }
    )
    custom_query = custom.to_query_string()
    assert "time=custom" in custom_query
    assert "start_time=" in custom_query
    assert "end_time=" in custom_query
    assert filters_from_query_params(custom_query) == custom


def test_record_factory_name_key_and_duplicate_copy() -> None:
    filters = SavedSearchFilters.from_dict({"filter": "courier"})
    moment = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    search = new_saved_search("  Doorstep   packages ", filters, now=moment)
    assert search.id
    assert search.name == "Doorstep packages"
    assert search.created_at == search.updated_at == moment
    assert saved_search_name_key("Doorstep Packages") == saved_search_name_key("doorstep packages")

    renamed = renamed_saved_search(search, "Doorstep deliveries", now=moment + timedelta(minutes=1))
    assert renamed.id == search.id
    assert renamed.filters == search.filters
    assert renamed.created_at == search.created_at
    assert renamed.updated_at == moment + timedelta(minutes=1)

    duplicate = duplicated_saved_search(search, "Doorstep packages (copy)", now=moment)
    assert duplicate.id != search.id
    assert duplicate.filters == search.filters
    assert duplicate.created_at == moment

    assert duplicate.to_dict()["filters"] == filters.to_dict()
    assert isinstance(duplicate, SavedEventSearch)

    with pytest.raises(SavedSearchError):
        normalize_saved_search_name("   ")
    with pytest.raises(SavedSearchError):
        normalize_saved_search_name("x" * 81)
    with pytest.raises(DuplicateSavedSearchNameError):
        raise DuplicateSavedSearchNameError("duplicate")
