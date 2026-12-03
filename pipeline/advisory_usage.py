"""Usage of ICAR advisory POPs (Kisan Sarathi ``popID``) in farmer questions.

The chat backend (bharat-oan-api) posts one event per Knowledge Provider search
(the passages it returned) and one per answer (the passages given to the model).
Only ICAR advisory passages carry a ``pop_id``; passages without one are skipped.
Each event is stored as one ``advisory_usage`` row per passage, so a retried post
adds nothing (the unique key ignores the repeat).
"""

from __future__ import annotations

from datetime import datetime
from typing import Iterable, Optional

from . import db

RETURNED = "returned"
USED = "used"
# search_no stored on "used" rows (they belong to the answer, not to one search).
ANSWER_SEARCH_NO = -1


def _rows(event: dict, received_at: str) -> Iterable[tuple]:
    base = (str(event["event_id"]), str(event["question_id"]))
    for kind, refs, search_no in (
        (RETURNED, event.get("returned") or [], int(event.get("search_no") or 0)),
        (USED, event.get("used") or [], ANSWER_SEARCH_NO),
    ):
        for ref in refs:
            pop_id = str(ref.get("pop_id") or "").strip()
            if not pop_id:
                continue  # not an ICAR advisory passage
            yield (*base, kind, search_no, pop_id, str(ref.get("provider_id") or "").strip(),
                   str(ref.get("chunk_id") or "").strip(), received_at)


def record_events(events: list[dict]) -> int:
    """Store the events' POP passages; returns how many new rows were written."""
    received_at = datetime.utcnow().isoformat()
    rows = [row for event in events for row in _rows(event, received_at)]
    with db._db_lock, db.get_connection() as conn:
        before = conn.total_changes
        conn.executemany(
            """INSERT OR IGNORE INTO advisory_usage
               (event_id, question_id, kind, search_no, pop_id, provider_id, chunk_id, received_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
        conn.commit()
        return conn.total_changes - before


def pop_usage(since: Optional[str] = None, until: Optional[str] = None,
              provider_id: Optional[str] = None) -> list[dict]:
    """One row per (provider_id, pop_id), most called first.

    - questions_asked: distinct questions where KP returned any passage of the POP
    - answered: distinct questions where a passage of the POP was given to the model
    - times_called: KP searches that returned the POP (re-searches and repeat questions count)

    ``since`` / ``until`` are ISO dates or timestamps (UTC); ``until`` is exclusive.
    """
    where, params = [], []
    if since:
        where.append("received_at >= ?")
        params.append(since)
    if until:
        where.append("received_at < ?")
        params.append(until)
    if provider_id:
        where.append("provider_id = ?")
        params.append(provider_id)
    sql = f"""
        SELECT provider_id, pop_id,
               COUNT(DISTINCT CASE WHEN kind = '{RETURNED}' THEN question_id END) AS questions_asked,
               COUNT(DISTINCT CASE WHEN kind = '{USED}' THEN question_id END) AS answered,
               COUNT(DISTINCT CASE WHEN kind = '{RETURNED}' THEN event_id || ':' || search_no END) AS times_called
        FROM advisory_usage
        {"WHERE " + " AND ".join(where) if where else ""}
        GROUP BY provider_id, pop_id
        ORDER BY times_called DESC, provider_id, pop_id
    """
    with db.get_connection() as conn:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
