"""Customer-profile ingest: validate, route, SCD2-version, log.

This module is the thin orchestrator for the customer entity.
SCD2 mechanics live in ``_scd2.py``; rejection / log inserters
live in ``audit.py``. Only customer-specific logic here is:

* The CustomerProfile validator from src.validation.
* The natural-key WHERE clause (source_type, source_id).
* The INSERT column list and the row-building function that
  serializes the array fields (emails, phones, addresses, tags)
  as JSON.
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
from src.validation import validate_customer


logger = logging.getLogger(__name__)


# INSERT column list — declared once so the column names and the
# parameter tuple stay synchronized.
_CUSTOMER_COLUMNS: tuple[str, ...] = (
    "source_type", "source_id",
    "guest_type", "last_name", "first_name",
    "last_name_kana", "first_name_kana",
    "birthday", "created_at",
    "emails", "phones", "addresses", "tags",
    "etl_metadata", "row_hash",
    "is_current", "valid_from", "valid_to",
)


def _json_dump_or_none(items: Optional[list]) -> Optional[str]:
    """Serialize a list of Pydantic models to a JSON string, or None.

    None means "field absent upstream"; an empty list is a distinct,
    valid value that we preserve as ``[]``.
    """
    if items is None:
        return None
    return json.dumps(
        [m.model_dump(mode="json") for m in items],
        ensure_ascii=False,
    )


def _customer_row_params(
    model: Any,
    row_hash: str,
    now: datetime,
) -> tuple:
    """Build the parameter tuple for a customer_profile INSERT."""
    return (
        model.source_type, model.source_id,
        model.guest_type.value, model.last_name, model.first_name,
        model.last_name_kana, model.first_name_kana,
        model.birthday, model.created_at,
        _json_dump_or_none(model.emails),
        _json_dump_or_none(model.phones),
        _json_dump_or_none(model.addresses),
        json.dumps(model.tags, ensure_ascii=False) if model.tags else None,
        json.dumps(model.etl_metadata.model_dump(mode="json"), ensure_ascii=False),
        row_hash,
        True, now, None,
    )


# SCD2 specification for the customer_profile entity.
_CUSTOMER_SCD2 = Scd2Spec(
    table="customer_profile",
    natural_key_where="source_type = ? AND source_id = ?",
    natural_key_params=lambda m: (m.source_type, m.source_id),
    insert_columns=_CUSTOMER_COLUMNS,
    insert_params=_customer_row_params,
)


def ingest_customers(
    conn: duckdb.DuckDBPyConnection,
    records: Iterable[dict],
    source_file: str,
    run_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Ingest a batch of customer records into the SCD2 table.

    Accepts any iterable of dicts — typically a list (tests) or a
    streaming generator (production via iter_jsonl). The ``read``
    counter is incremented as we iterate, so we never need to
    materialize the input.

    Algorithm:

    1. Validate each raw dict against CustomerProfile.
    2. Invalid records -> customer_profile_rejected.
    3. Valid records -> compute row_hash, apply SCD2 versioning.
    4. Write one ingestion_log row at the end.

    Counters returned sum exactly to ``len(records)``.

    Args:
        conn: DuckDB connection with the schema initialized.
        records: Raw upstream dicts as read from the JSONL file.
        source_file: Source file name, recorded in ingestion_log.
        run_id: Run identifier. Defaults to ``uuid4().hex``.
        now: Pipeline reference timestamp. Defaults to ``datetime.now()``.

    Returns:
        ``{"read", "inserted", "unchanged", "rejected"}``.
    """
    run_id = run_id or uuid.uuid4().hex
    now = now or datetime.now()

    counters = {"read": 0, "inserted": 0, "unchanged": 0, "rejected": 0}

    for raw in records:
        counters["read"] += 1
        model, result = validate_customer(raw)

        if not result.is_valid:
            insert_rejection(
                conn,
                table="customer_profile_rejected",
                run_id=run_id, now=now,
                ref=result.record_ref or {},
                raw=raw, errors=result.errors,
            )
            counters["rejected"] += 1
            continue

        row_hash = compute_row_hash(model)
        outcome = apply_scd2(conn, _CUSTOMER_SCD2, model, row_hash, now)
        counters[outcome] += 1

    insert_ingestion_log(
        conn,
        run_id=run_id, started_at=now,
        source_file=source_file, entity="customer_profile",
        counters=counters,
    )
    return counters