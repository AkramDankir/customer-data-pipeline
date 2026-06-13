"""
Integration tests for the full data pipeline.

These tests cover boundaries between layers that the unit-level tests
don't reach: validation → ingest → SCD2 persistence → prepare_sync read
→ cross-record validation → JSONL output. Each test exercises one
specific cross-layer property in isolation.

Strategy:
    - Each test gets a clean tmp_path and a monkeypatched config so
      the real CLI entry points (cli.main and prepare_sync.main) run
      end-to-end against fixture data without touching the real
      src/db/ or src/data/ directories.
    - Fixtures are inline Python dicts written to JSONL on the fly,
      so what each test asserts is visible in the same screen as
      what it sets up.
    - Assertions target observable artifacts: the sync_output.jsonl
      content, the customer_profile / sync_rejected / ingestion_log
      tables. We don't assert on logs or stdout — those are side
      channels, not data contracts.
"""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest


# ----------------------------------------------------------------------
# Shared pipeline-environment fixture
# ----------------------------------------------------------------------

@pytest.fixture
def pipeline_env(tmp_path, monkeypatch):
    """
    Create an isolated pipeline environment under tmp_path and rewire
    the production paths to point at it.

    Each invocation produces a fresh directory layout:

        tmp_path/
            input/      ← customer_profile.jsonl, membership.jsonl
            output/     ← sync_output.jsonl after sync runs
            db/         ← pipeline.duckdb after ingest runs

    Why we patch both src.config AND each importing module:
        `from src.config import DB_PATH` in src/ingest/cli.py creates
        a binding `src.ingest.cli.DB_PATH` that's a separate name from
        `src.config.DB_PATH`. They point at the same object initially,
        but rebinding the source doesn't rebind the destination — so
        patching only src.config would leave cli.py pointing at the
        original production paths.

        `raising=False` on the prepare_sync patches lets the test
        survive if those attributes don't exist (in case prepare_sync
        keeps OUTPUT_DIR as its own module-level constant rather than
        importing it). The patch is best-effort defensive.

    Yields:
        dict with the four paths each test needs.
    """
    # Build the directory layout for this test
    input_dir = tmp_path / "input"
    output_dir = tmp_path / "output"
    db_dir = tmp_path / "db"
    input_dir.mkdir()
    output_dir.mkdir()
    db_dir.mkdir()

    db_path = db_dir / "pipeline.duckdb"
    output_file = output_dir / "sync_output.jsonl"

    # Patch the source-of-truth module
    monkeypatch.setattr("src.config.DB_PATH", db_path, raising=False)
    monkeypatch.setattr("src.config.INPUT_DIR", input_dir, raising=False)
    monkeypatch.setattr("src.config.OUTPUT_DIR", output_dir, raising=False)

    # Patch the bindings in each module that imports these names
    monkeypatch.setattr("src.ingest.cli.DB_PATH", db_path, raising=False)
    monkeypatch.setattr("src.ingest.cli.INPUT_DIR", input_dir, raising=False)
    monkeypatch.setattr("src.prepare_sync.DB_PATH", db_path, raising=False)
    monkeypatch.setattr("src.prepare_sync.OUTPUT_DIR", output_dir, raising=False)

    return {
        "input_dir": input_dir,
        "output_dir": output_dir,
        "db_path": db_path,
        "output_file": output_file,
    }


# ----------------------------------------------------------------------
# Fixture data helpers
# ----------------------------------------------------------------------

def _write_jsonl(path: Path, records: list[dict]) -> None:
    """
    Write a list of dicts to a JSONL file, one JSON object per line.

    ensure_ascii=False keeps Japanese characters as multi-byte UTF-8,
    matching production input format. Without it, kana characters
    would be written as \\uXXXX escapes — still valid JSONL but
    unnecessarily different from how the real upstream serializes.
    """
    with open(path, "w", encoding="utf-8") as f:
        for record in records:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _valid_customer(
    source_id: str,
    guest_type: str = "member",
    source_type: str = "opera",
) -> dict:
    """
    Minimal-valid customer payload.

    Only fields required by validation are populated; optional fields
    (emails, phones, addresses, tags, etc.) stay absent
    to keep the fixture lean. If a test needs a specific optional
    field, it merges it in at the call site.
    """
    return {
        "source_type": source_type,
        "source_id": source_id,
        "guest_type": guest_type,
        "last_name": "山田",
        "first_name": "太郎",
        "last_name_kana": "やまだ",
        "first_name_kana": "たろう",
        "etl_metadata": {
            "source_system": source_type,
            "source_file": "test_customers.jsonl",
            "processed_at": "2025-01-01 09:00:00",
        },
    }


def _valid_membership(
    source_id: str,
    program_id: int = 1,
    membership_id: str = "MBR0001",
    source_type: str = "opera",
    status: str = "active",
) -> dict:
    """
    Minimal-valid membership payload tied to a customer via
    (source_type, source_id).
    """
    return {
        "source_type": source_type,
        "source_id": source_id,
        "program_id": program_id,
        "program_name": "Test Program",
        "membership_id": membership_id,
        "rank_name": "Gold",
        "created_at": "2024-01-01",
        "status": status,
        "etl_metadata": {
            "source_system": source_type,
            "source_file": "test_memberships.jsonl",
            "processed_at": "2025-01-01 09:00:00",
        },
    }


# ----------------------------------------------------------------------
# Test 1 — Happy path end-to-end
# ----------------------------------------------------------------------

class TestPipelineHappyPath:
    """
    Validate that valid input flows through every layer end-to-end:

        JSONL files → ingest.main() → SCD2 tables
                    → prepare_sync.main() → sync_output.jsonl

    Catches: regressions at the layer boundaries that unit tests miss.
    Specifically, that the output of validation feeds correctly into
    ingest, that ingest's DB state feeds correctly into prepare_sync's
    read_from_db, and that prepare_sync's denormalization writes
    correctly to JSONL.

    Does NOT catch: correctness of validators, SCD2 logic, or
    denormalization details — those are unit-test territory.
    """

    def test_two_members_with_memberships_flow_end_to_end(self, pipeline_env):
        """
        Two member customers from different source systems, each with
        one active membership. Both should appear in sync_output.jsonl,
        ordered by natural key, with memberships denormalized as
        nested arrays.
        """
        customers = [
            _valid_customer("000001", source_type="opera"),
            _valid_customer("000002", source_type="nehops"),
        ]
        memberships = [
            _valid_membership(
                "000001", source_type="opera", membership_id="MBR0001"
            ),
            _valid_membership(
                "000002", source_type="nehops", membership_id="MBR0002"
            ),
        ]
        _write_jsonl(
            pipeline_env["input_dir"] / "customer_profile.jsonl", customers
        )
        _write_jsonl(
            pipeline_env["input_dir"] / "membership.jsonl", memberships
        )

        # Run the real CLI entry points — exactly as the user would
        from src.ingest.cli import main as ingest_main
        from src.prepare_sync import main as sync_main

        ingest_main()
        sync_main()

        # Assertion 1 — output file exists
        output_file = pipeline_env["output_file"]
        assert output_file.exists(), (
            "sync_output.jsonl should exist after pipeline runs"
        )

        # Assertion 2 — correct number of customer lines
        lines = output_file.read_text(encoding="utf-8").strip().split("\n")
        assert len(lines) == 2, (
            f"expected 2 sync output lines, got {len(lines)}"
        )

        # Assertion 3 — each line is valid JSON with expected structure
        records = [json.loads(line) for line in lines]
        for record in records:
            assert "source_type" in record
            assert "source_id" in record
            assert "memberships" in record, (
                "expected denormalized memberships array on each record"
            )

        # Assertion 4 — natural-key ordering (determinism check)
        # nehops < opera alphabetically, so 000002 should come first.
        keys = [(r["source_type"], r["source_id"]) for r in records]
        assert keys == sorted(keys), (
            f"output is not natural-key ordered: {keys}"
        )

        # Assertion 5 — memberships correctly attached to their owners.
        # The denormalized membership representation strips source_type
        # and source_id (they're implicit in the parent customer record).
        # We identify memberships by their unique membership_id and
        # verify the join attached the right one to the right owner.
        expected_membership_ids = {
            ("opera", "000001"): "MBR0001",
            ("nehops", "000002"): "MBR0002",
        }
        for record in records:
            key = (record["source_type"], record["source_id"])
            assert len(record["memberships"]) == 1, (
                f"customer {key} should have exactly 1 membership, "
                f"got {len(record['memberships'])}"
            )
            membership = record["memberships"][0]
            assert membership["membership_id"] == expected_membership_ids[key], (
                f"customer {key}: expected membership "
                f"{expected_membership_ids[key]}, got "
                f"{membership['membership_id']}"
            )


# ----------------------------------------------------------------------
# Test 2 — Idempotency across runs
# ----------------------------------------------------------------------

class TestPipelineIdempotency:
    """
    Validate that running ingest twice against identical input is a
    no-op for business state:

      - customer_profile row count is unchanged between runs
      - ingestion_log records the second run as inserted=0,
        unchanged=N

    Catches: any regression in row_hash logic that would cause the
    second run to misidentify unchanged records as new.
    """

    def test_second_ingest_run_inserts_nothing_new(self, pipeline_env):
        """
        Same fixture, two consecutive ingest.main() calls. After
        run 2, customer_profile must contain exactly the same rows
        as after run 1 — no duplicates, no new SCD2 versions.
        """
        customers = [_valid_customer("000001"), _valid_customer("000002")]
        memberships = [
            _valid_membership("000001", membership_id="MBR0001"),
            _valid_membership("000002", membership_id="MBR0002"),
        ]
        _write_jsonl(
            pipeline_env["input_dir"] / "customer_profile.jsonl", customers
        )
        _write_jsonl(
            pipeline_env["input_dir"] / "membership.jsonl", memberships
        )

        from src.ingest.cli import main as ingest_main

        # First run
        ingest_main()

        conn = duckdb.connect(str(pipeline_env["db_path"]))
        try:
            row_count_first = conn.execute(
                "SELECT COUNT(*) FROM customer_profile"
            ).fetchone()[0]
            assert row_count_first == 2, (
                f"expected 2 customer rows after first run, "
                f"got {row_count_first}"
            )
        finally:
            conn.close()

        # Second run on identical input — must be a business no-op
        ingest_main()

        conn = duckdb.connect(str(pipeline_env["db_path"]))
        try:
            row_count_second = conn.execute(
                "SELECT COUNT(*) FROM customer_profile"
            ).fetchone()[0]
            assert row_count_second == row_count_first, (
                f"row count changed across runs: "
                f"{row_count_first} → {row_count_second}. "
                f"Idempotency contract broken."
            )

            # Inspect the most recent ingestion_log entry for customer_profile
            # — it should reflect the second run as a complete no-op.
            # NOTE: column names below assume ingestion_log has columns
            # (table_name, started_at, records_inserted, records_unchanged).
            # If your schema uses different names, adjust the SELECT.
            log_row = conn.execute(
                "SELECT records_inserted, records_unchanged "
                "FROM ingestion_log "
                "WHERE entity = 'customer_profile' "
                "ORDER BY started_at DESC "
                "LIMIT 1"
            ).fetchone()
            inserted, unchanged = log_row
            assert inserted == 0, (
                f"second run should insert 0 records, got {inserted}"
            )
            assert unchanged == 2, (
                f"second run should mark 2 records as unchanged, "
                f"got {unchanged}"
            )
        finally:
            conn.close()


# ----------------------------------------------------------------------
# Test 3 — Cross-layer exclusion
# ----------------------------------------------------------------------

class TestCrossLayerExclusion:
    """
    Validate that a customer can pass ingest validation but be
    excluded at sync time — and that the exclusion is properly
    recorded across both the DB audit table and the sync output.

    A member customer without any active membership is the simplest
    case: passes record-level validation cleanly, lands in
    customer_profile, but fails sync eligibility when no matching
    membership row exists.

    This test asserts on three artifacts:
      - customer_profile (ingest layer)
      - sync_rejected (audit layer)
      - sync_output.jsonl (output layer)

    No unit test can cover this property — by definition it spans
    the layer boundary.
    """

    def test_member_without_membership_excluded_at_sync(self, pipeline_env):
        """
        Two member customers; only one has an active membership.
        The membership-less customer should pass ingest, fail sync
        eligibility, and end up in sync_rejected with the appropriate
        reason — never in sync_output.jsonl.
        """
        customers = [
            _valid_customer("000001", guest_type="member"),  # has membership
            _valid_customer("000002", guest_type="member"),  # has no membership
        ]
        memberships = [
            # Only customer 000001 has a membership.
            # Customer 000002 is a member but has no active membership row
            # → must be excluded at sync with reason 'sync_ineligible'.
            _valid_membership("000001", membership_id="MBR0001"),
        ]
        _write_jsonl(
            pipeline_env["input_dir"] / "customer_profile.jsonl", customers
        )
        _write_jsonl(
            pipeline_env["input_dir"] / "membership.jsonl", memberships
        )

        from src.ingest.cli import main as ingest_main
        from src.prepare_sync import main as sync_main

        ingest_main()
        sync_main()

        conn = duckdb.connect(str(pipeline_env["db_path"]))
        try:
            # Both customers must be in customer_profile — ingest passed
            ingested = conn.execute(
                "SELECT source_id FROM customer_profile "
                "WHERE is_current = TRUE "
                "ORDER BY source_id"
            ).fetchall()
            assert ingested == [("000001",), ("000002",)], (
                f"both customers should pass ingest validation, "
                f"got {ingested}"
            )

            # The membership-less member must be in sync_rejected
            # NOTE: column name 'reason' assumed; adjust if your schema
            # uses a different name (e.g. 'exclusion_reason').
            rejections = conn.execute(
                "SELECT source_id, reason FROM sync_rejected"
            ).fetchall()
            rejection_map = {row[0]: row[1] for row in rejections}
            assert "000002" in rejection_map, (
                "member-without-membership should be in sync_rejected"
            )
            assert rejection_map["000002"] == "sync_ineligible", (
                f"expected exclusion reason 'sync_ineligible', "
                f"got '{rejection_map['000002']}'"
            )
        finally:
            conn.close()

        # And confirm the excluded customer is NOT in the JSONL output
        output_lines = (
            pipeline_env["output_file"]
            .read_text(encoding="utf-8")
            .strip()
            .split("\n")
        )
        output_records = [json.loads(line) for line in output_lines]
        source_ids_in_output = {r["source_id"] for r in output_records}

        assert "000001" in source_ids_in_output, (
            "sync-eligible customer should appear in output"
        )
        assert "000002" not in source_ids_in_output, (
            "sync-ineligible customer should NOT appear in output"
        )