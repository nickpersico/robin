"""
One check at a time per Lead List.

The 5-minute scheduler, the "Check now" button and the ``flask`` CLI can all
start a check. A check only records what it did when it finishes, so two
overlapping checks of one list can't see each other's work. This lock makes
sure they never overlap.

On Postgres it is an advisory lock, which also covers other processes such as
``flask`` commands. It lives in a transaction on its own connection, so
Postgres releases it if the process dies, and commits made by the check itself
don't drop it. Other databases (SQLite in tests) use an in-process lock.
"""
import threading
from contextlib import contextmanager

from sqlalchemy import text

from ..extensions import db

_local_guard = threading.Lock()
_locally_held = set()


@contextmanager
def lead_list_lock(lead_list_id: str):
    """
    Yield True if this caller now holds the list's lock, or False if another
    check holds it. Never waits.
    """
    if db.engine.dialect.name == "postgresql":
        with db.engine.connect() as conn, conn.begin():
            yield bool(conn.execute(
                text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"robin:lead-list-check:{lead_list_id}"},
            ).scalar())
        return

    with _local_guard:
        acquired = lead_list_id not in _locally_held
        if acquired:
            _locally_held.add(lead_list_id)
    try:
        yield acquired
    finally:
        if acquired:
            with _local_guard:
                _locally_held.discard(lead_list_id)
