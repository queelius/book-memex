"""Tombstones for hard-deleted records (memex contract C16).

Every hard-delete path calls :func:`record_tombstones` inside the same
transaction as the delete, so the federation can tell "this record is gone"
from "this record was never indexed". Soft deletes (``archived_at``) write no
tombstone: the record still resolves.
"""
from __future__ import annotations

from typing import Iterable, Tuple

from sqlalchemy.orm import Session

from ..db.models import Tombstone, utc_stamp


def record_tombstones(session: Session, entries: Iterable[Tuple[str, str]]) -> int:
    """Add or refresh a tombstone for each ``(uri, kind)``. Caller commits.

    A URI deleted twice (re-imported in between) keeps one row with the
    latest ``deleted_at``. Returns the number of entries written.
    """
    stamp = utc_stamp()
    count = 0
    for uri, kind in entries:
        session.merge(Tombstone(uri=uri, kind=kind, deleted_at=stamp))
        count += 1
    return count
