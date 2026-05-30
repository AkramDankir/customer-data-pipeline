"""Membership ingest: validate, route, SCD2-version, log.

This module is the thin orchestrator for the membership entity.
SCD2 mechanics live in ``_scd2.py``; rejection / log inserters
live in ``audit.py``. Only membership-specific logic here is:

* The validator is validate_membership.
* The natural-key WHERE clause is the 4-tuple
  (source_type, source_id, program_id, membership_id).
* There are no JSON array columns (all membership fields are scalars).
"""

from __future__ import annotations
import json
import logging
import uuid
from datetime import datetime
from typing import Any, Optional, Iterable
import duckdb

from src.ingest._scd2 import Scd2Spec, apply_scd2
from src.ingest.audit import insert_ingestion_log, insert_rejection
from src.ingest.hashing import compute_row_hash
from src.validation import validate_membership


logger = logging.getLogger(__name__)


_MEMBERSHIP_COLUMNS: tuple[str, ...] = (
    "source_type", "source_id",
    "program_id", "program_name", "membership_id",
    "rank_name", "created_at", "status",
    "etl_metadata", "row_hash",
    "is_current", "valid_from", "valid_to",
)


def _membership_row_params(
    model: Any,
    row_hash: str,
    now: datetime,
) -> tuple:
    """Build the parameter tuple for a membership INSERT."""
    return (
        model.source_type, model.source_id,
        model.program_id, model.program_name, model.membership_id,
        model.rank_name, model.created_at, model.status.value,
        json.dumps(model.etl_metadata.model_dump(mode="json"), ensure_ascii=False),
        row_hash,
        True, now, None,
    )


# SCD2 specification for the membership entity.
# Natural key is the README 4-tuple — same customer can enroll in
# multiple programs, and the same membership_id can exist across
# source types.
_MEMBERSHIP_SCD2 = Scd2Spec(
    table="membership",
    natural_key_where=(
        "source_type = ? AND source_id = ? "
        "AND program_id = ? AND membership_id = ?"
    ),
    natural_key_params=lambda m: (
        m.source_type, m.source_id, m.program_id, m.membership_id,
    ),
    insert_columns=_MEMBERSHIP_COLUMNS,
    insert_params=_membership_row_params,
)


def ingest_memberships(
    conn: duckdb.DuckDBPyConnection,
    records: Iterable[dict],
    source_file: str,
    run_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Ingest a batch of membership records into the SCD2 table.

    Accepts any iterable of dicts — typically a list (tests) or a
    streaming generator (production via iter_jsonl). The ``read``
    counter is incremented as we iterate, so we never need to
    materialize the input.

    See :func:`src.ingest.customers.ingest_customers` for the full
    algorithm — this function is the membership-entity twin.

    Args:
        conn: DuckDB connection with the schema initialized.
        records: Raw upstream dicts.
        source_file: Source file name, recorded in ingestion_log.
        run_id: Defaults to ``uuid4().hex``.
        now: Defaults to ``datetime.now()``.

    Returns:
        ``{"read", "inserted", "unchanged", "rejected"}``.
    """
    run_id = run_id or uuid.uuid4().hex
    now = now or datetime.now()

    counters = {"read": 0, "inserted": 0, "unchanged": 0, "rejected": 0}

    for raw in records:
        counters["read"] += 1
        model, result = validate_membership(raw)

        if not result.is_valid:
            insert_rejection(
                conn,
                table="membership_rejected",
                run_id=run_id, now=now,
                ref=result.record_ref or {},
                raw=raw, errors=result.errors,
            )
            counters["rejected"] += 1
            continue

        row_hash = compute_row_hash(model)
        outcome = apply_scd2(conn, _MEMBERSHIP_SCD2, model, row_hash, now)
        counters[outcome] += 1

    insert_ingestion_log(
        conn,
        run_id=run_id, started_at=now,
        source_file=source_file, entity="membership",
        counters=counters,
    )
    return counters