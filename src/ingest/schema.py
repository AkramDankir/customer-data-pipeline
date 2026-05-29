"""DDL loading and setup_schema() entry point.

The DDL itself lives in ``src/sql/schema.sql`` so it can be
read without diving through Python source. This module is the
thin bridge between that file and DuckDB.
"""

from __future__ import annotations
import duckdb
from src.config import SQL_DIR


def _load_ddl() -> str:
    """Read the DDL file once, at the time setup_schema() is called."""
    path = SQL_DIR / "schema.sql"
    return path.read_text(encoding="utf-8")


def setup_schema(conn: duckdb.DuckDBPyConnection) -> None:
    """Create the 5 tables and 2 indexes if they don't exist.

    Idempotent: the DDL uses CREATE TABLE IF NOT EXISTS / CREATE
    INDEX IF NOT EXISTS throughout, so calling this twice is safe.

    Args:
        conn: An open DuckDB connection. The schema is created in
            the default ``main`` schema of that connection.

    Tables created:
        * ``customer_profile``           — SCD2 customer business state
        * ``membership``                 — SCD2 membership business state
        * ``ingestion_log``              — per-run audit trail
        * ``customer_profile_rejected``  — validation failures
        * ``membership_rejected``        — validation failures
    """
    conn.execute(_load_ddl())