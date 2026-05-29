"""SCD2 ingestion of upstream customer and membership JSONL files.

This package versions validated upstream records into DuckDB using
SCD Type 2, routes invalid records to dedicated rejection tables,
and records every run in an ``ingestion_log`` so the audit trail is
complete even when no business state changes.

The public API exposed at the package level is intentionally narrow.
Internal modules (``_scd2``, ``audit``, etc.) are not part of the
contract and may change without notice.

Module layout
-------------
* ``schema``      : DDL loaded from ``src/sql/schema.sql``; setup_schema().
* ``hashing``     : compute_row_hash() over business fields.
* ``_scd2``       : the generic SCD2 algorithm shared by both entities.
* ``customers``   : ingest_customers().
* ``memberships`` : ingest_memberships().
* ``audit``       : private helpers writing to *_rejected and ingestion_log.
* ``cli``         : main() entry point, logging configuration.

See SOLUTION.md for the design narrative.
"""

from src.ingest.cli import main
from src.ingest.customers import ingest_customers
from src.ingest.hashing import compute_row_hash
from src.ingest.memberships import ingest_memberships
from src.ingest.schema import setup_schema

__all__ = [
    "setup_schema",
    "compute_row_hash",
    "ingest_customers",
    "ingest_memberships",
    "main",
]