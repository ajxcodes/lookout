"""Unit tests for the native event replay merge policy (issue #185)."""

from lookout.domain.replay_merge import merge_replay_state


def test_merge_replay_state_merges_shallowly_and_keeps_bookmark_sticky() -> None:
    """TR-4: merge_replay_state merges metadata shallowly and keeps a bookmark sticky."""
    merged, bookmarked = merge_replay_state(
        {"enrichment": "tags", "kind": "motion", "bookmarked": True},
        True,
        {"kind": "person"},
        False,
    )
    assert merged["enrichment"] == "tags"
    assert merged["kind"] == "person"
    assert merged["bookmarked"] is True
    assert bookmarked is True

    nested, nested_bookmarked = merge_replay_state(
        {"nested": {"a": 1}},
        False,
        {"nested": {"b": 2}},
        False,
    )
    assert nested["nested"] == {"b": 2}
    assert nested_bookmarked is False

    first_ingest, first_ingest_bookmarked = merge_replay_state(
        None, False, {"nested": {"b": 2}}, False
    )
    assert first_ingest == {"nested": {"b": 2}}
    assert first_ingest_bookmarked is False
