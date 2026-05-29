"""SCD2 ingestion of upstream customer and membership JSONL files.

Skeleton — public API declared, helpers raise NotImplementedError to
make the RED phase of TDD explicit. The next commit implements
the SCD2 logic, the row_hash, the rejection routing, and the
ingestion_log accounting.

Public API
----------
* setup_schema(conn)                                    -> creates 5 tables
* compute_row_hash(model, exclude=None)                 -> SHA256
* ingest_customers(conn, records, source_file, ...)     -> counters dict
* ingest_memberships(conn, records, source_file, ...)   -> counters dict
* main()                                                -> entry point
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

import duckdb
from pydantic import BaseModel

logger = logging.getLogger(__name__)


INPUT_DIR = Path(__file__).parent / "data" / "input"
DB_PATH = Path(__file__).parent / "db" / "pipeline.duckdb"


def read_jsonl(filepath: Path) -> list[dict]:
    """Read a JSONL file into a list of dicts.

    Kept from the original Tripla stub; do not change the signature.
    """
    records: list[dict] = []
    with open(filepath, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


# ===========================================================================
# Public API — skeletons that raise NotImplementedError.
# ===========================================================================


def setup_schema(conn: duckdb.DuckDBPyConnection) -> None:
    """Create the 5 tables and indexes if they don't exist.

    Idempotent: safe to call multiple times.

    Tables: customer_profile, membership, ingestion_log,
    customer_profile_rejected, membership_rejected.
    """
    raise NotImplementedError("setup_schema not implemented yet (TDD red phase)")


def compute_row_hash(
    model: BaseModel,
    exclude: Optional[set[str]] = None,
) -> str:
    """SHA256 over the business fields of a Pydantic model.

    Args:
        model: A validated CustomerProfile or Membership instance.
        exclude: Field names to exclude from the hash. Defaults to
            {"etl_metadata"} — the pipeline-plumbing field that must
            not affect delta detection (see SOLUTION.md / Assumptions).

    Returns:
        Hex-encoded SHA256 string.
    """
    raise NotImplementedError("compute_row_hash not implemented yet (TDD red phase)")


def ingest_customers(
    conn: duckdb.DuckDBPyConnection,
    records: list[dict],
    source_file: str,
    run_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Ingest a batch of customer records into the SCD2 table.

    Args:
        conn: DuckDB connection with the schema already created.
        records: Raw upstream dicts from the JSONL file.
        source_file: Source file name, recorded in ingestion_log.
        run_id: UUID-like string for this run. Injectable for testing;
            defaults to a fresh uuid4().hex.
        now: Pipeline reference timestamp. Injectable for testing;
            defaults to datetime.now().

    Returns:
        Counters: {"read", "inserted", "unchanged", "rejected"}.

    Side effects:
        - INSERT / UPDATE rows in customer_profile (SCD2 versioning).
        - INSERT rejected rows in customer_profile_rejected.
        - INSERT one summary row in ingestion_log.
    """
    raise NotImplementedError(
        "ingest_customers not implemented yet (TDD red phase)"
    )


def ingest_memberships(
    conn: duckdb.DuckDBPyConnection,
    records: list[dict],
    source_file: str,
    run_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Mirror of ingest_customers for the membership entity.

    See :func:`ingest_customers` for argument and return semantics.
    """
    raise NotImplementedError(
        "ingest_memberships not implemented yet (TDD red phase)"
    )



# ===========================================================================
# CLI entry point
# ===========================================================================


def main():
    customer_profiles = read_jsonl(INPUT_DIR / "customer_profile.jsonl")
    memberships = read_jsonl(INPUT_DIR / "membership.jsonl")

    print(f"Loaded {len(customer_profiles)} customer_profile records")
    print(f"Loaded {len(memberships)} membership records")


if __name__ == "__main__":
    main()
