"""Canonical export timestamps (workspace contract C17).

Every time an export writes is UTC in one fixed-width form,
``YYYY-MM-DDTHH:MM:SS.ffffffZ``: six fraction digits even when they are zero,
and a ``Z`` suffix. Fixed width keeps string order equal to time order, and
the suffix tells a reader the value is UTC. ``isoformat()`` is wrong here: it
drops the fraction when it is zero and writes no zone for naive values.

Naive datetimes are read as UTC. That is how book-memex stores the columns
these helpers are used for (``created_at``, ``updated_at``, ``archived_at``,
reading-session times; see ``db.models.utc_now``). Source times, such as a
file's filesystem dates, and the legacy local-time ``date_started`` /
``date_finished`` columns are data in their own form: do not pass them here.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

CANONICAL_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def utc_z(dt: Optional[datetime]) -> Optional[str]:
    """Return ``dt`` in the canonical C17 form, or None for None."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime(CANONICAL_FORMAT)


def now_utc_z() -> str:
    """The current time in the canonical C17 form."""
    return utc_z(datetime.now(timezone.utc))
