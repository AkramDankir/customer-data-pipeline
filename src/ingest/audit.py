"""Private inserters for the audit tables.

Centralizes the side-table writes used by both entities:

* ``_insert_rejection``    — append to ``*_rejected``.
* ``_insert_ingestion_log`` — append to ``ingestion_log``.
"""

from __future__ import annotations
import json
import uuid
from datetime import datetime
import duckdb


def insert_rejection(
    conn: duckdb.DuckDBPyConnection,
    *,
    table: str,
    run_id: str,
    now: datetime,
    ref: dict,
    raw: dict,
    errors: list[str],
) -> None:
    """Append one row to a *_rejected table.

    Args:
        conn: DuckDB connection.
        table: Rejection table name. Interpolated, not parameterized.
        run_id: Run identifier; FK to ``ingestion_log.run_id``.
        now: Rejection timestamp.
        ref: Minimal record reference from ValidationResult.record_ref.
            Either key (``source_type``, ``source_id``) may be None
            when the upstream payload was incomplete.
        raw: The full upstream payload.
        errors: List of error messages from ValidationResult.errors.
    """
    conn.execute(
        f"INSERT INTO {table} "
        "(rejection_id, run_id, rejected_at, source_type, source_id, "
        " raw_record, errors) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            uuid.uuid4().hex,
            run_id, now,
            ref.get("source_type"), ref.get("source_id"),
            json.dumps(raw, ensure_ascii=False),
            json.dumps(errors, ensure_ascii=False),
        ],
    )


def insert_ingestion_log(
    conn: duckdb.DuckDBPyConnection,
    *,
    run_id: str,
    started_at: datetime,
    source_file: str,
    entity: str,
    counters: dict,
) -> None:
    """Append one ingestion_log row summarizing one run.

    Args:
        conn: DuckDB connection.
        run_id: Run identifier.
        started_at: Run start timestamp (injectable for testing).
        source_file: Upstream file name being ingested.
        entity: Either ``customer_profile`` or ``membership``.
        counters: Dict with keys ``read``, ``inserted``, ``unchanged``,
            ``rejected``.

    Note:
        ``finished_at`` is recorded as ``datetime.now()`` at insert
        time. The small batches in this assignment make
        ``finished_at`` and ``started_at`` effectively identical; a
        real production pipeline would capture ``finished_at``
        explicitly after all processing completes.
    """
    conn.execute(
        "INSERT INTO ingestion_log "
        "(run_id, started_at, finished_at, source_file, entity, "
        " records_read, records_inserted, records_unchanged, records_rejected) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            run_id, started_at, datetime.now(),
            source_file, entity,
            counters["read"],
            counters["inserted"],
            counters["unchanged"],
            counters["rejected"],
        ],
    )