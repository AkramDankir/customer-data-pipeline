"""Centralized configuration: paths, logging defaults.

Collects values that vary across environments and should
Does NOT contain "constants of the domain"
like regex patterns or hash exclusion lists — those live with the
code they describe (validation rules in src/validation.py, hash
defaults in src/ingest/hashing.py).
"""

from __future__ import annotations

from pathlib import Path


# Repository root, derived from this file's location.
_PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent

# Upstream JSONL files.
INPUT_DIR: Path = _PROJECT_ROOT / "src" / "data" / "input"

# Sync-ready output written by prepare_sync.py.
OUTPUT_DIR: Path = _PROJECT_ROOT / "src" / "data" / "output"

# DuckDB persistent file. Created on first run; `.gitignored`.
DB_PATH: Path = _PROJECT_ROOT / "src" / "db" / "pipeline.duckdb"

# SQL assets — DDL and any future query files.
SQL_DIR: Path = _PROJECT_ROOT / "src" / "sql"

# Logging defaults used by main() entry points.
# Structured JSON logging is listed as a Future Improvement.
LOG_LEVEL: str = "INFO"
LOG_FORMAT: str = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"