"""TDD test suite for src/prepare_sync.py.

Coverage strategy
-----------------
Each test pins one piece of behavior. Tests use direct SQL insertion
(via the `insert_customer` / `insert_membership` fixtures from
conftest.py) to set up precise DB states without going through
ingest_*; this keeps prepare_sync tests isolated from ingest-layer
behavior.

* TestSchemaAdditions  - sync_log and sync_rejected created by setup
* TestReadFromDb       - returns current-state rows, JSON parsed
* TestFindEmailConflicts - cross-customer email uniqueness logic
* TestAttachMemberships - denormalization rules (active only, no SCD2)
* TestPrepareSync       - orchestrator end-to-end
"""

import json
from datetime import datetime

import pytest

from src.ingest import setup_schema
from src.prepare_sync import (
    attach_memberships,
    find_email_conflicts,
    prepare_sync,
    read_from_db,
)


# ===========================================================================
# Schema additions
# ===========================================================================


class TestSchemaAdditions:
    """sync_log and sync_rejected must exist after setup_schema."""

    def test_sync_tables_created_by_setup(self, duckdb_conn):
        setup_schema(duckdb_conn)
        rows = duckdb_conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main'"
        ).fetchall()
        names = {r[0] for r in rows}
        assert "sync_log" in names
        assert "sync_rejected" in names

    def test_setup_is_idempotent_with_sync_tables(self, duckdb_conn):
        """Re-running setup_schema after sync tables exist must not raise."""
        setup_schema(duckdb_conn)
        setup_schema(duckdb_conn)  # must not raise


# ===========================================================================
# read_from_db
# ===========================================================================


class TestReadFromDb:
    """Tripla-imposed signature. Returns is_current=TRUE rows only."""

    def test_returns_only_is_current_rows(
        self, insert_customer, insert_membership, initialized_db
    ):
        # Two customer versions: one historical, one current
        insert_customer(
            source_type="opera", source_id="C1",
            is_current=False,
            valid_from=datetime(2025, 1, 1),
            valid_to=datetime(2025, 1, 2),
        )
        insert_customer(
            source_type="opera", source_id="C1",
            is_current=True,
            valid_from=datetime(2025, 1, 2),
        )

        customers, memberships = read_from_db(initialized_db)
        assert len(customers) == 1
        assert customers[0]["source_id"] == "C1"

    def test_returns_empty_lists_when_db_empty(self, initialized_db):
        customers, memberships = read_from_db(initialized_db)
        assert customers == []
        assert memberships == []

    def test_parses_json_columns_into_python_objects(
        self, insert_customer, initialized_db
    ):
        """emails / phones / addresses / tags / etl_metadata stored as
        JSON in the table must come back as Python objects, not strings."""
        insert_customer(
            source_type="opera", source_id="C1",
            emails=[{"is_primary": True, "email": "a@x.jp"}],
        )
        customers, _ = read_from_db(initialized_db)
        assert len(customers) == 1
        assert isinstance(customers[0]["emails"], list)
        assert customers[0]["emails"][0]["email"] == "a@x.jp"
        assert isinstance(customers[0]["etl_metadata"], dict)


# ===========================================================================
# find_email_conflicts
# ===========================================================================


class TestFindEmailConflicts:
    """Email uniqueness across all current customers (case-insensitive)."""

    def test_no_conflicts_yields_empty_dict(self):
        customers = [
            {"source_type": "opera", "source_id": "A",
             "emails": [{"is_primary": True, "email": "a@x.jp"}]},
            {"source_type": "opera", "source_id": "B",
             "emails": [{"is_primary": True, "email": "b@x.jp"}]},
        ]
        assert find_email_conflicts(customers) == {}

    def test_conflict_returns_both_natural_keys(self):
        customers = [
            {"source_type": "opera", "source_id": "A",
             "emails": [{"is_primary": True, "email": "shared@x.jp"}]},
            {"source_type": "opera", "source_id": "B",
             "emails": [{"is_primary": True, "email": "shared@x.jp"}]},
        ]
        result = find_email_conflicts(customers)
        assert "shared@x.jp" in result
        owners = result["shared@x.jp"]
        assert len(owners) == 2
        owner_ids = {(o["source_type"], o["source_id"]) for o in owners}
        assert owner_ids == {("opera", "A"), ("opera", "B")}

    def test_case_insensitive_match(self):
        """RFC 5321 makes the local-part theoretically case-sensitive
        but mailbox practice does not. We compare case-insensitively."""
        customers = [
            {"source_type": "opera", "source_id": "A",
             "emails": [{"is_primary": True, "email": "Shared@X.jp"}]},
            {"source_type": "opera", "source_id": "B",
             "emails": [{"is_primary": True, "email": "shared@x.jp"}]},
        ]
        result = find_email_conflicts(customers)
        assert len(result) == 1
        owner_ids = {(o["source_type"], o["source_id"])
                     for o in next(iter(result.values()))}
        assert owner_ids == {("opera", "A"), ("opera", "B")}

    def test_conflict_via_any_email_in_a_multi_email_record(self):
        """A customer with multiple emails conflicts via any one of them."""
        customers = [
            {"source_type": "opera", "source_id": "A",
             "emails": [
                 {"is_primary": True,  "email": "primary@x.jp"},
                 {"is_primary": False, "email": "secondary@x.jp"},
             ]},
            {"source_type": "opera", "source_id": "B",
             "emails": [{"is_primary": True, "email": "secondary@x.jp"}]},
        ]
        result = find_email_conflicts(customers)
        assert "secondary@x.jp" in result
        assert "primary@x.jp" not in result


# ===========================================================================
# attach_memberships — denormalization rules
# ===========================================================================


class TestAttachMemberships:
    """The output record has memberships nested, SCD2 columns dropped."""

    def _base_customer(self) -> dict:
        return {
            "source_type": "opera", "source_id": "C1",
            "guest_type": "member",
            "last_name": "山田", "first_name": "太郎",
            "emails": [{"is_primary": True, "email": "c1@x.jp"}],
            "phones": None, "addresses": None, "tags": None,
            "etl_metadata": {"source_system": "opera",
                             "source_file": "f.jsonl",
                             "processed_at": "2025-01-01 09:00:00"},
            "row_hash": "abc",
            "is_current": True,
            "valid_from": datetime(2025, 1, 1),
            "valid_to": None,
            "last_name_kana": None, "first_name_kana": None,
            "birthday": None, "created_at": None,
        }

    def _base_membership(self, status: str = "active") -> dict:
        return {
            "source_type": "opera", "source_id": "C1",
            "program_id": 1, "program_name": "P1",
            "membership_id": "MBR_1", "rank_name": "Gold",
            "created_at": "2022-01-01", "status": status,
            "etl_metadata": {"source_system": "opera",
                             "source_file": "m.jsonl",
                             "processed_at": "2025-01-01 09:00:00"},
            "row_hash": "xyz",
            "is_current": True,
            "valid_from": datetime(2025, 1, 1),
            "valid_to": None,
        }

    def test_active_memberships_attached_inactive_filtered(self):
        customer = self._base_customer()
        memberships = [
            self._base_membership(status="active"),
            {**self._base_membership(status="inactive"),
             "membership_id": "MBR_2"},
        ]
        result = attach_memberships(customer, memberships)
        assert len(result["memberships"]) == 1
        assert result["memberships"][0]["membership_id"] == "MBR_1"

    def test_scd2_and_row_hash_columns_stripped(self):
        """The output must not leak internal storage columns."""
        customer = self._base_customer()
        result = attach_memberships(customer, [self._base_membership()])

        # Customer-level stripped fields
        for field in ("is_current", "valid_from", "valid_to", "row_hash"):
            assert field not in result, f"customer leaked {field}"

        # Membership-level stripped fields
        for field in ("is_current", "valid_from", "valid_to", "row_hash"):
            assert field not in result["memberships"][0], (
                f"membership leaked {field}"
            )

    def test_non_member_gets_empty_memberships_array(self):
        """Per SOLUTION.md, a non_member with memberships in upstream
        is emitted with an empty memberships array."""
        customer = {**self._base_customer(), "guest_type": "non_member"}
        result = attach_memberships(
            customer,
            [self._base_membership(status="active")],
        )
        assert result["memberships"] == []


# ===========================================================================
# prepare_sync — end-to-end orchestrator
# ===========================================================================


class TestPrepareSync:
    """Orchestrator: reads DB, applies cross-record rules, writes JSONL,
    populates sync_log and sync_rejected."""

    def test_happy_path_writes_eligible_customers_to_jsonl(
        self, insert_customer, insert_membership, initialized_db, tmp_path
    ):
        # One eligible member with an active membership
        insert_customer(
            source_type="opera", source_id="C1",
            guest_type="member",
            emails=[{"is_primary": True, "email": "c1@x.jp"}],
        )
        insert_membership(
            source_type="opera", source_id="C1",
            membership_id="MBR_1", status="active",
        )

        output = tmp_path / "sync.jsonl"
        counters = prepare_sync(
            initialized_db, output_path=output,
            run_id="run-1", now=datetime(2025, 2, 1, 9, 0, 0),
        )

        assert counters["written"] == 1
        assert counters["excluded_eligibility"] == 0
        assert counters["excluded_conflict"] == 0

        lines = output.read_text(encoding="utf-8").strip().split("\n")
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["source_id"] == "C1"
        assert len(record["memberships"]) == 1

    def test_sync_ineligible_logged_to_sync_rejected(
        self, insert_customer, initialized_db, tmp_path
    ):
        """A member with no active membership is excluded and logged."""
        insert_customer(
            source_type="opera", source_id="C2",
            guest_type="member",
            emails=[{"is_primary": True, "email": "c2@x.jp"}],
        )
        # No membership inserted for C2.

        output = tmp_path / "sync.jsonl"
        counters = prepare_sync(
            initialized_db, output_path=output,
            run_id="run-2", now=datetime(2025, 2, 1, 9, 0, 0),
        )

        assert counters["written"] == 0
        assert counters["excluded_eligibility"] == 1

        rows = initialized_db.execute(
            "SELECT run_id, source_id, reason "
            "FROM sync_rejected WHERE run_id = 'run-2'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][1] == "C2"
        assert rows[0][2] == "sync_ineligible"

    def test_email_conflict_excludes_both_customers(
        self, insert_customer, insert_membership, initialized_db, tmp_path
    ):
        """Two current customers sharing an email -> both excluded."""
        shared = [{"is_primary": True, "email": "shared@x.jp"}]
        insert_customer(
            source_type="opera", source_id="A",
            guest_type="non_member", emails=shared,
        )
        insert_customer(
            source_type="opera", source_id="B",
            guest_type="non_member", emails=shared,
        )

        output = tmp_path / "sync.jsonl"
        counters = prepare_sync(
            initialized_db, output_path=output,
            run_id="run-3", now=datetime(2025, 2, 1, 9, 0, 0),
        )

        assert counters["written"] == 0
        assert counters["excluded_conflict"] == 2

        rows = initialized_db.execute(
            "SELECT source_id, reason FROM sync_rejected "
            "WHERE run_id = 'run-3' ORDER BY source_id"
        ).fetchall()
        assert [r[0] for r in rows] == ["A", "B"]
        assert all(r[1] == "email_conflict" for r in rows)

    def test_sync_log_records_all_counters(
        self, insert_customer, insert_membership, initialized_db, tmp_path
    ):
        """sync_log must contain one row per run with the counters
        matching the orchestrator return value."""
        insert_customer(
            source_type="opera", source_id="X",
            guest_type="non_member",
            emails=[{"is_primary": True, "email": "x@x.jp"}],
        )

        output = tmp_path / "sync.jsonl"
        prepare_sync(
            initialized_db, output_path=output,
            run_id="run-4", now=datetime(2025, 2, 1, 9, 0, 0),
        )

        row = initialized_db.execute(
            "SELECT customers_read, customers_written, "
            "customers_excluded_eligibility, customers_excluded_conflict "
            "FROM sync_log WHERE run_id = 'run-4'"
        ).fetchone()
        assert row == (1, 1, 0, 0)