"""Shallow metadata merge policy for native event replays (issue #185).

A native event can be polled again inside the lookback window, e.g. after a
container restart. The replay must not discard what the canonical row already
holds. The policy is:

* the merge is shallow — stored-only keys survive and incoming keys win on
  conflict;
* nested maps are replaced, not deep-merged (the incoming value wins);
* the bookmark is sticky across replays. Once an event is bookmarked a replay
  cannot clear it; a bookmark is only ever cleared through the explicit
  ``bookmark_event(id, False)`` path.
"""

from __future__ import annotations

from typing import Any


def merge_replay_state(
    stored_metadata: dict[str, Any] | None,
    stored_bookmarked: bool,
    incoming_metadata: dict[str, Any] | None,
    incoming_bookmarked: bool,
) -> tuple[dict[str, Any], bool]:
    """Merge stored replay state with an incoming native payload.

    Returns the merged metadata and the sticky bookmark flag. The incoming
    values win on key conflicts; the bookmark flag is true when either side was
    bookmarked, and ``metadata["bookmarked"]`` is set to ``True`` to match.
    """
    merged: dict[str, Any] = {**(stored_metadata or {}), **(incoming_metadata or {})}
    bookmarked = bool(stored_bookmarked or incoming_bookmarked)
    if bookmarked:
        merged["bookmarked"] = True
    return merged, bookmarked
