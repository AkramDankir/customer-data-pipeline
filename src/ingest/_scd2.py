"""Generic SCD2 versioning algorithm.

Both ``ingest_customers`` and ``ingest_memberships`` follow the same
three-branch logic:

  current row absent       -> INSERT new version
  current row, same hash   -> NO-OP (idempotency)
  current row, diff hash   -> close old, INSERT new

This module captures that algorithm once. The two entity-specific
modules (``customers.py``, ``memberships.py``) supply the SQL
fragments (table name, natural-key WHERE clause, INSERT column list)
and the row-building function — they remain thin orchestrators.
"""

from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Sequence
import duckdb


@dataclass(frozen=True)
class Scd2Spec:
    """Configuration object describing how to SCD2-version one entity.

    Attributes:
        table: Target SCD2 table name (e.g. ``customer_profile``).
        natural_key_where: SQL fragment matching the natural key, with
            ``?`` placeholders. Always combined with
            ``AND is_current = TRUE`` by the caller.
        natural_key_params: Callable that extracts the natural-key
            parameters from a validated model, in the order they
            appear in ``natural_key_where``.
        insert_columns: Column names of the INSERT statement, in order.
        insert_params: Callable that builds the parameter tuple for the
            INSERT, in the order declared by ``insert_columns``.
    """

    table: str
    natural_key_where: str
    natural_key_params: Callable[[Any], Sequence[Any]]
    insert_columns: tuple[str, ...]
    insert_params: Callable[[Any, str, datetime], Sequence[Any]]


def apply_scd2(
    conn: duckdb.DuckDBPyConnection,
    spec: Scd2Spec,
    model: Any,
    row_hash: str,
    now: datetime,
) -> str:
    """Apply the SCD2 versioning algorithm for one validated record.

    Args:
        conn: DuckDB connection with the schema created.
        spec: Entity-specific SCD2 configuration.
        model: A validated Pydantic model instance.
        row_hash: Pre-computed row_hash for ``model``.
        now: Reference timestamp; used as both the closing
            ``valid_to`` of the old version (if any) and the opening
            ``valid_from`` of the new version.

    Returns:
        Outcome label: ``"inserted"`` if a new version was written,
        ``"unchanged"`` if nothing changed (idempotent no-op).
    """
    key_params = list(spec.natural_key_params(model))

    current = conn.execute(
        f"SELECT row_hash FROM {spec.table} "
        f"WHERE {spec.natural_key_where} AND is_current = TRUE",
        key_params,
    ).fetchone()

    if current is not None and current[0] == row_hash:
        # Idempotent re-ingest: same natural key, same business hash.
        return "unchanged"

    if current is not None:
        # Real change: close the previous version at `now`.
        conn.execute(
            f"UPDATE {spec.table} "
            "SET is_current = FALSE, valid_to = ? "
            f"WHERE {spec.natural_key_where} AND is_current = TRUE",
            [now, *key_params],
        )

    # Insert the new (or first) version.
    placeholders = ", ".join("?" for _ in spec.insert_columns)
    conn.execute(
        f"INSERT INTO {spec.table} ({', '.join(spec.insert_columns)}) "
        f"VALUES ({placeholders})",
        list(spec.insert_params(model, row_hash, now)),
    )
    return "inserted"