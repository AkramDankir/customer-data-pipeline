"""Command-line entry point: read both JSONL files and ingest them.

This module is the only place that touches the filesystem at the
pipeline level (input files, DB path) and the only place that
configures logging.
"""

from __future__ import annotations
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Iterator
import duckdb

from src.config import DB_PATH, INPUT_DIR, LOG_FORMAT, LOG_LEVEL
from src.ingest.customers import ingest_customers
from src.ingest.memberships import ingest_memberships
from src.ingest.schema import setup_schema


logger = logging.getLogger(__name__)


def iter_jsonl(filepath: Path) -> Iterator[dict]:
    """Yield one decoded dict per non-empty line of a JSONL file.

    Streaming alternative to reading the whole file into memory: O(1)
    memory regardless of file size. The downstream ingest functions
    accept any iterable, so the generator is transparent to callers.

    This replaces the original ``read_jsonl`` stub provided in the
    assignment repository — a bootstrap helper, not an API contract.
    See SOLUTION.md / Code structure for the rationale.

    Args:
        filepath: Path to a JSONL file (one JSON object per line,
            blank lines tolerated).

    Yields:
        One ``dict`` per non-empty line.
    """
    with open(filepath, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                yield json.loads(line)


def main() -> None:
    """Read both upstream JSONL files and ingest them into DuckDB.

    Configures stdlib logging with the project defaults from
    ``src.config``, ensures the DB directory and schema exist, then
    runs the two ingest passes back-to-back with a shared ``now``.
    """
    logging.basicConfig(level=LOG_LEVEL, format=LOG_FORMAT)

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = duckdb.connect(str(DB_PATH))
    try:
        setup_schema(conn)
        now = datetime.now()

        c_counters = ingest_customers(
            conn,
            records=iter_jsonl(INPUT_DIR / "customer_profile.jsonl"),
            source_file="customer_profile.jsonl",
            now=now,
        )
        logger.info(
            "customer_profile: read=%(read)d inserted=%(inserted)d "
            "unchanged=%(unchanged)d rejected=%(rejected)d",
            c_counters,
        )

        m_counters = ingest_memberships(
            conn,
            records=iter_jsonl(INPUT_DIR / "membership.jsonl"),
            source_file="membership.jsonl",
            now=now,
        )
        logger.info(
            "membership: read=%(read)d inserted=%(inserted)d "
            "unchanged=%(unchanged)d rejected=%(rejected)d",
            m_counters,
        )
    finally:
        conn.close()


if __name__ == "__main__":
    main()