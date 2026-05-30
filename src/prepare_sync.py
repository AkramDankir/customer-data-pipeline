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

Skeleton — every helper raises NotImplementedError.
"""

from __future__ import annotations
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional
import duckdb


__all__ = [
    "read_from_db",
    "find_email_conflicts",
    "attach_memberships",
    "prepare_sync",
    "main",
]


logger = logging.getLogger(__name__)


def read_from_db(
    conn: duckdb.DuckDBPyConnection,
) -> tuple[list[dict], list[dict]]:
    """Return the current-state rows for both entities.

    The returned dicts have their JSON columns 
    (emails, phones, addresses, tags, etl_metadata)
    parsed into Python objects, not left as strings.

    Args:
        conn: DuckDB connection with the schema initialized.

    Returns:
        Tuple ``(customers, memberships)``. Both filtered to
        ``is_current = TRUE``.
    """
    raise NotImplementedError("read_from_db not implemented yet (TDD red phase)")


def find_email_conflicts(customers: list[dict]) -> dict[str, list[dict]]:
    """Find emails shared across 2+ customers.

    Email comparison is case-insensitive (RFC 5321 local-part is
    technically case-sensitive but mailbox practice is not).

    Args:
        customers: List of current customer dicts (as returned by
            ``read_from_db``).

    Returns:
        Mapping from lowercased email to the list of natural keys
        ``[{"source_type": ..., "source_id": ...}, ...]`` of the
        customers sharing it. Only emails with 2+ owners are included.
    """
    raise NotImplementedError(
        "find_email_conflicts not implemented yet (TDD red phase)"
    )


def attach_memberships(
    customer: dict,
    memberships: list[dict],
) -> dict:
    """Build the denormalized output record for one sync-eligible customer.

    Drops SCD2 columns (``is_current``, ``valid_from``, ``valid_to``)
    and ``row_hash``. Preserves ``etl_metadata`` for both the customer
    and each attached membership. Only ``status='active'`` memberships
    are attached.

    Args:
        customer: One current customer dict.
        memberships: All current memberships sharing this customer's
            ``(source_type, source_id)``. The function filters to
            active ones.

    Returns:
        A dict ready for JSONL serialization, with shape matching
        ``reference_output_structure.jsonl``.
    """
    raise NotImplementedError(
        "attach_memberships not implemented yet (TDD red phase)"
    )


def prepare_sync(
    conn: duckdb.DuckDBPyConnection,
    output_path: Path,
    run_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Run the full sync pass and write the JSONL output.

    Algorithm:

    1. Read current customers and memberships from DuckDB.
    2. Compute email conflicts across all current customers.
    3. For each customer, in order:
       - reconstruct Pydantic models from the dict
       - reconstruct each linked membership too
       - call check_sync_eligibility(); if False, log to sync_rejected
         with reason='sync_ineligible' and skip
       - else if their emails appear in conflicts, log to sync_rejected
         with reason='email_conflict' and skip
       - else attach_memberships() and append to the output JSONL
    4. Insert one summary row into sync_log.

    Args:
        conn: DuckDB connection with the schema initialized.
        output_path: Destination JSONL file.
        run_id: Identifier for this run. Defaults to ``uuid4().hex``.
        now: Reference timestamp. Defaults to ``datetime.now()``.

    Returns:
        Counters dict::

            {
                "customers_read", "memberships_read",
                "excluded_eligibility", "excluded_conflict",
                "written"
            }
    """
    raise NotImplementedError("prepare_sync not implemented yet (TDD red phase)")


def main() -> None:
    """Entry point. Configures logging, runs prepare_sync.

    Implemented along with the helpers above.
    """
    raise NotImplementedError("main not implemented yet (TDD red phase)")


if __name__ == "__main__":
    main()