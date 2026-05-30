"""Cross-record validation and sync-ready output generation.

Reads the current-state rows from DuckDB, applies the two cross-record
rules that cannot be expressed at record-level validation:

* sync-eligibility (member with >= 1 active membership; non_member
  always eligible),
* cross-customer email uniqueness (an email shared by 2+ current
  customers excludes all of them, per SOLUTION.md / Assumptions),

then denormalizes the remaining customers (attaches their active
memberships as a nested array, strips SCD2 + row_hash columns) and
writes the result as JSONL under ``src/data/output/``.

Public API
----------
* read_from_db(conn)                  -> (customers, memberships)
* find_email_conflicts(customers)     -> {email: [{st, sid}, ...]}
* attach_memberships(customer, mships) -> denormalized record
* prepare_sync(conn, output_path, ...) -> counters dict
* main()                              -> entry point
"""

from __future__ import annotations
import json
import logging
import uuid
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Optional
import duckdb

from src.config import DB_PATH, LOG_FORMAT, LOG_LEVEL, OUTPUT_DIR
from src.ingest.schema import setup_schema
from src.validation import (
    CustomerProfile,
    Membership,
    check_sync_eligibility,
)

__all__ = [
    "read_from_db",
    "find_email_conflicts",
    "attach_memberships",
    "prepare_sync",
    "main",
]


logger = logging.getLogger(__name__)


# Columns stripped from the denormalized output. SCD2 mechanics and
# row_hash are storage concerns and have no place in the sync feed.
_INTERNAL_CUSTOMER_FIELDS = frozenset({
    "is_current", "valid_from", "valid_to", "row_hash"
})
# Memberships also lose source_type / source_id when nested inside
# their parent customer — they would be redundant with the customer's.
_INTERNAL_MEMBERSHIP_FIELDS = _INTERNAL_CUSTOMER_FIELDS | frozenset({
    "source_type", "source_id"
})

# JSON-typed columns in the schema. DuckDB returns these as strings;
# read_from_db parses them so downstream code sees Python objects.
_CUSTOMER_JSON_COLUMNS = ("emails", "phones", "addresses", "tags", "etl_metadata")
_MEMBERSHIP_JSON_COLUMNS = ("etl_metadata",)


def read_from_db(
    conn: duckdb.DuckDBPyConnection,
) -> tuple[list[dict], list[dict]]:
    """Return the current-state rows for both entities.

    JSON-typed columns (emails, phones, addresses, tags, etl_metadata)
    are parsed into Python objects so the caller does not need to
    know the storage representation. Rows are returned in a
    deterministic order (sorted by natural key) so re-runs produce
    byte-identical output.

    Args:
        conn: DuckDB connection with the schema initialized.

    Returns:
        Tuple ``(customers, memberships)``. Both filtered to
        ``is_current = TRUE``.
    """
    customers = _fetch_current(
        conn,
        table="customer_profile",
        json_columns=_CUSTOMER_JSON_COLUMNS,
        order_by="source_type, source_id",
    )
    memberships = _fetch_current(
        conn,
        table="membership",
        json_columns=_MEMBERSHIP_JSON_COLUMNS,
        order_by="source_type, source_id, program_id, membership_id",
    )
    return customers, memberships


def _fetch_current(
    conn: duckdb.DuckDBPyConnection,
    *,
    table: str,
    json_columns: tuple[str, ...],
    order_by: str,
) -> list[dict]:
    """Fetch is_current rows from one table as a list of dicts.

    The table name and ORDER BY clause are interpolated (not bound)
    because DuckDB does not accept table names or identifiers as
    parameters; this is safe because both come from compile-time
    literals in the caller, not user input.
    """
    result = conn.execute(
        f"SELECT * FROM {table} WHERE is_current = TRUE ORDER BY {order_by}"
    )
    columns = [desc[0] for desc in result.description]

    rows: list[dict] = []
    for raw in result.fetchall():
        record = dict(zip(columns, raw))
        for col in json_columns:
            value = record.get(col)
            # DuckDB may return JSON columns as strings; parse them.
            # Non-string values (None, already-parsed) pass through.
            if isinstance(value, str):
                record[col] = json.loads(value)
        rows.append(record)
    return rows


# ===========================================================================
# Cross-customer email uniqueness
# ===========================================================================


def find_email_conflicts(customers: list[dict]) -> dict[str, list[dict]]:
    """Identify emails shared across 2+ customers.

    Email comparison is case-insensitive. The returned mapping is
    keyed by the lowercased email; the values are the natural keys
    of all customers sharing it.

    Args:
        customers: List of current customer dicts (as from
            ``read_from_db``).

    Returns:
        Mapping ``{lowercased_email: [{"source_type": ...,
        "source_id": ...}, ...]}`` containing only emails owned by
        2 or more customers.
    """
    owners: dict[str, list[dict]] = defaultdict(list)

    for customer in customers:
        # `emails` can be None (field absent upstream) or a list of
        # `{is_primary, email}` dicts (validation-enforced shape).
        emails = customer.get("emails") or []
        for entry in emails:
            key = entry["email"].lower()
            owners[key].append({
                "source_type": customer["source_type"],
                "source_id": customer["source_id"],
            })

    return {email: refs for email, refs in owners.items() if len(refs) >= 2}


# ===========================================================================
# Denormalization
# ===========================================================================


def attach_memberships(
    customer: dict,
    memberships: list[dict],
) -> dict:
    """Build the denormalized output record for one sync-eligible customer.

    Drops SCD2 mechanics (``is_current``, ``valid_from``, ``valid_to``)
    and ``row_hash`` from both the customer and each nested membership.
    Drops ``source_type`` / ``source_id`` from each nested membership
    too (redundant with the parent customer's natural key).

    Only ``status='active'`` memberships are attached. A ``non_member``
    customer is emitted with an empty ``memberships`` array regardless
    of any rows in the membership table — see SOLUTION.md / Assumptions.

    Args:
        customer: One current customer dict.
        memberships: All current memberships sharing this customer's
            ``(source_type, source_id)``. Filtering to active is done
            inside this function.

    Returns:
        A dict ready for JSONL serialization.
    """
    output = {
        k: v for k, v in customer.items()
        if k not in _INTERNAL_CUSTOMER_FIELDS
    }

    if customer.get("guest_type") == "non_member":
        # SOLUTION.md / Assumptions: non_member emits empty array
        # regardless of any membership rows in upstream.
        output["memberships"] = []
    else:
        active = [m for m in memberships if m.get("status") == "active"]
        output["memberships"] = [
            {k: v for k, v in m.items() if k not in _INTERNAL_MEMBERSHIP_FIELDS}
            for m in active
        ]

    return output


# ===========================================================================
# Orchestrator
# ===========================================================================


def prepare_sync(
    conn: duckdb.DuckDBPyConnection,
    output_path: Path,
    run_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Run the full sync pass and write the JSONL output.

    Algorithm:

    1. Read current customers and memberships.
    2. Compute cross-customer email conflicts.
    3. For each customer (in natural-key order):
       - reconstruct CustomerProfile and Membership Pydantic models;
       - check_sync_eligibility — if False, log to sync_rejected
         (reason='sync_ineligible') and skip;
       - else if any of their emails appears in conflicts, log to
         sync_rejected (reason='email_conflict') and skip;
       - else denormalize via attach_memberships and append to JSONL.
    4. Insert one summary row in sync_log.

    Args:
        conn: DuckDB connection with the schema initialized.
        output_path: Destination JSONL file. Parent directory created
            if missing.
        run_id: Identifier for this run. Defaults to ``uuid4().hex``.
        now: Reference timestamp. Defaults to ``datetime.now()``.

    Returns:
        Counters dict::

            {
                "customers_read", "memberships_read",
                "excluded_eligibility", "excluded_conflict", "written"
            }
    """
    run_id = run_id or uuid.uuid4().hex
    now = now or datetime.now()

    customers, memberships = read_from_db(conn)
    email_conflicts = find_email_conflicts(customers)

    # Group memberships by natural key for O(1) lookup per customer.
    memberships_by_owner: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for m in memberships:
        memberships_by_owner[(m["source_type"], m["source_id"])].append(m)

    counters = {
        "customers_read": len(customers),
        "memberships_read": len(memberships),
        "excluded_eligibility": 0,
        "excluded_conflict": 0,
        "written": 0,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        for customer in customers:
            key = (customer["source_type"], customer["source_id"])
            owned = memberships_by_owner.get(key, [])

            # Reconstruct Pydantic models for the eligibility check.
            # Data has already been validated at ingest, so this is
            # the cost of using the same business-rule entry point.
            customer_model = CustomerProfile.model_validate(customer)
            membership_models = [Membership.model_validate(m) for m in owned]

            eligible, reason = check_sync_eligibility(
                customer_model, membership_models
            )
            if not eligible:
                _insert_sync_rejection(
                    conn,
                    run_id=run_id, now=now,
                    source_type=customer["source_type"],
                    source_id=customer["source_id"],
                    reason="sync_ineligible",
                    details={"eligibility_reason": reason},
                )
                counters["excluded_eligibility"] += 1
                continue

            customer_emails_lower = [
                e["email"].lower()
                for e in (customer.get("emails") or [])
            ]
            colliding = [
                e for e in customer_emails_lower if e in email_conflicts
            ]
            if colliding:
                _insert_sync_rejection(
                    conn,
                    run_id=run_id, now=now,
                    source_type=customer["source_type"],
                    source_id=customer["source_id"],
                    reason="email_conflict",
                    details={
                        "conflicting_emails": colliding,
                        "other_owners": [
                            ref for email in colliding
                            for ref in email_conflicts[email]
                            if (ref["source_type"], ref["source_id"]) != key
                        ],
                    },
                )
                counters["excluded_conflict"] += 1
                continue

            output_record = attach_memberships(customer, owned)
            f.write(
                json.dumps(output_record, ensure_ascii=False, default=str)
                + "\n"
            )
            counters["written"] += 1

    _insert_sync_log(
        conn,
        run_id=run_id, started_at=now,
        output_file=str(output_path), counters=counters,
    )
    return counters


# ===========================================================================
# Private inserters for the sync audit tables
# ===========================================================================


def _insert_sync_rejection(
    conn: duckdb.DuckDBPyConnection,
    *,
    run_id: str,
    now: datetime,
    source_type: str,
    source_id: str,
    reason: str,
    details: dict,
) -> None:
    """Append one row to sync_rejected with structured details."""
    conn.execute(
        "INSERT INTO sync_rejected "
        "(rejection_id, run_id, rejected_at, source_type, source_id, "
        " reason, details) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            uuid.uuid4().hex,
            run_id, now,
            source_type, source_id,
            reason,
            json.dumps(details, ensure_ascii=False, default=str),
        ],
    )


def _insert_sync_log(
    conn: duckdb.DuckDBPyConnection,
    *,
    run_id: str,
    started_at: datetime,
    output_file: str,
    counters: dict,
) -> None:
    """Append one summary row to sync_log.

    The dict-key vs SQL-column naming differs: counters use short
    keys (``written``, ``excluded_*``) inside this module, while the
    SQL table prefixes them with ``customers_`` for clarity in
    multi-entity contexts. This function maps between the two.
    """
    conn.execute(
        "INSERT INTO sync_log "
        "(run_id, started_at, finished_at, output_file, "
        " customers_read, memberships_read, "
        " customers_excluded_eligibility, customers_excluded_conflict, "
        " customers_written) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            run_id, started_at, datetime.now(), output_file,
            counters["customers_read"],
            counters["memberships_read"],
            counters["excluded_eligibility"],
            counters["excluded_conflict"],
            counters["written"],
        ],
    )


# ===========================================================================
# CLI entry point
# ===========================================================================


def main() -> None:
    """Read DuckDB, produce the sync-ready JSONL output."""
    logging.basicConfig(level=LOG_LEVEL, format=LOG_FORMAT)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    output_path = OUTPUT_DIR / "sync_output.jsonl"

    conn = duckdb.connect(str(DB_PATH))
    try:
        # setup_schema is idempotent; harmless if ingest has already run.
        setup_schema(conn)
        counters = prepare_sync(conn, output_path=output_path)
        logger.info(
            "sync: customers_read=%(customers_read)d "
            "memberships_read=%(memberships_read)d "
            "written=%(written)d "
            "excluded_eligibility=%(excluded_eligibility)d "
            "excluded_conflict=%(excluded_conflict)d",
            counters,
        )
    finally:
        conn.close()


if __name__ == "__main__":
    main()