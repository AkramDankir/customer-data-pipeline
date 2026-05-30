"""TDD test suite for src/ingest.py.

Coverage strategy
-----------------
Each test pins one piece of behavior:

* TestSchema              - all 5 tables exist with the expected shape
* TestRowHash             - deterministic, etl_metadata-insensitive
* TestIngestCustomers     - SCD2 invariants on the customer entity
* TestIngestMemberships   - SCD2 invariants on the membership entity
* TestRejection           - validation failures land in *_rejected
* TestIngestionLog        - every run is recorded with its counters

The tests use the `duckdb_conn` fixture (empty :memory: DB) or the
`initialized_db` fixture (schema already created), defined in
conftest.py. Determinism is achieved by injecting fixed `now` and
`run_id` arguments into ingest_* — no datetime.now() monkey-patching.
"""

from datetime import datetime

import pytest

from src.ingest import (
    compute_row_hash,
    ingest_customers,
    ingest_memberships,
    setup_schema,
)
from src.validation import CustomerProfile, Membership


# ===========================================================================
# Schema setup
# ===========================================================================


class TestSchema:
    """The 5 tables and the indexes must exist after setup_schema()."""

    def test_setup_creates_all_required_tables (self, duckdb_conn):
        """The ingest layer requires 5 tables to exist after setup.
        The schema may legitimately contain additional tables created
        for other layers (e.g. sync_log, sync_rejected from
        prepare_sync); the assertion uses a subset check so future
        additions to schema.sql don't break this test.
        """
        setup_schema(duckdb_conn)
        rows = duckdb_conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main' ORDER BY table_name"
        ).fetchall()
        names = {r[0] for r in rows}
        required = {
            "customer_profile",
            "customer_profile_rejected",
            "ingestion_log",
            "membership",
            "membership_rejected",
        }
        assert required.issubset(names), (
            f"missing required ingest tables: {required - names}"
        )

    def test_setup_is_idempotent(self, duckdb_conn):
        """Calling setup_schema twice must not raise.

        This is the safety net for re-runs of the pipeline against an
        already-initialized database.
        """
        setup_schema(duckdb_conn)
        setup_schema(duckdb_conn)  # must not raise

    def test_customer_profile_has_expected_columns(self, initialized_db):
        """customer_profile must carry the SCD2 columns + row_hash."""
        cols = {
            row[1]
            for row in initialized_db.execute(
                "PRAGMA table_info('customer_profile')"
            ).fetchall()
        }
        # Subset assertion: we don't pin the *exact* column set so
        # additive changes don't break the test, but the SCD2 +
        # delta columns are non-negotiable.
        for required in (
            "source_type", "source_id", "guest_type",
            "etl_metadata", "row_hash",
            "is_current", "valid_from", "valid_to",
        ):
            assert required in cols, f"missing column '{required}'"

    def test_membership_pk_validity(
        self, initialized_db
    ):
        """The membership natural key the 4-tuple
        (source_type, source_id, program_id, membership_id). 
        The PK appends valid_from for SCD2 versioning.
        """
        # DuckDB exposes PK info via duckdb_constraints
        rows = initialized_db.execute(
            "SELECT constraint_column_names FROM duckdb_constraints() "
            "WHERE table_name = 'membership' AND constraint_type = 'PRIMARY KEY'"
        ).fetchall()
        assert rows, "membership has no PRIMARY KEY"
        pk_cols = rows[0][0]  # list of column names
        assert pk_cols == [
            "source_type", "source_id", "program_id",
            "membership_id", "valid_from",
        ], f"unexpected membership PK: {pk_cols}"


# ===========================================================================
# Row hash
# ===========================================================================


class TestRowHash:
    """The row_hash must be deterministic on business fields only."""

    def test_same_business_data_yields_same_hash(
        self, valid_customer_profile_dict
    ):
        """Two CustomerProfile instances built from the same business
        payload must produce the same hash."""
        a = CustomerProfile.model_validate(valid_customer_profile_dict)
        b = CustomerProfile.model_validate(valid_customer_profile_dict)
        assert compute_row_hash(a) == compute_row_hash(b)

    def test_etl_metadata_change_alone_does_not_affect_hash(
        self, valid_customer_profile_dict
    ):
        """Changing only etl_metadata must NOT change the hash.

        This is the cornerstone of idempotency: a re-ingest of the
        same business data with a fresh processed_at timestamp must
        be a no-op.
        """
        a = CustomerProfile.model_validate(valid_customer_profile_dict)
        bumped = {
            **valid_customer_profile_dict,
            "etl_metadata": {
                **valid_customer_profile_dict["etl_metadata"],
                "processed_at": "2099-12-31 23:59:59",
            },
        }
        b = CustomerProfile.model_validate(bumped)
        assert compute_row_hash(a) == compute_row_hash(b)

    def test_different_business_data_yields_different_hash(
        self, valid_customer_profile_dict
    ):
        """A business field change must change the hash."""
        a = CustomerProfile.model_validate(valid_customer_profile_dict)
        modified = {**valid_customer_profile_dict, "last_name": "高橋"}
        b = CustomerProfile.model_validate(modified)
        assert compute_row_hash(a) != compute_row_hash(b)


# ===========================================================================
# Ingest customers — SCD2 invariants
# ===========================================================================


class TestIngestCustomers:
    """SCD2 behavior on the customer_profile table."""

    def test_first_ingest_creates_one_current_row(
        self, initialized_db, valid_customer_profile_dict
    ):
        """A brand-new customer becomes one is_current=TRUE row with
        valid_to NULL."""
        counters = ingest_customers(
            initialized_db,
            records=[valid_customer_profile_dict],
            source_file="customer_profile.jsonl",
            run_id="run-001",
            now=datetime(2025, 1, 1, 9, 0, 0),
        )
        assert counters == {
            "read": 1, "inserted": 1, "unchanged": 0, "rejected": 0
        }

        rows = initialized_db.execute(
            "SELECT source_type, source_id, is_current, valid_to "
            "FROM customer_profile"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "opera"
        assert rows[0][1] == "12345"
        assert rows[0][2] is True
        assert rows[0][3] is None  # valid_to NULL while current

    def test_repeat_ingest_same_hash_is_a_noop(
        self, initialized_db, valid_customer_profile_dict
    ):
        """Re-ingesting the exact same payload must not create a new row.

        This is THE idempotency contract.
        """
        ingest_customers(
            initialized_db, [valid_customer_profile_dict],
            source_file="customer_profile.jsonl",
            run_id="run-001",
            now=datetime(2025, 1, 1, 9, 0, 0),
        )
        counters = ingest_customers(
            initialized_db, [valid_customer_profile_dict],
            source_file="customer_profile.jsonl",
            run_id="run-002",
            now=datetime(2025, 1, 2, 9, 0, 0),
        )
        assert counters == {
            "read": 1, "inserted": 0, "unchanged": 1, "rejected": 0
        }

        (n,) = initialized_db.execute(
            "SELECT COUNT(*) FROM customer_profile"
        ).fetchone()
        assert n == 1, "no new version should have been created"

    def test_etl_metadata_change_alone_is_a_noop(
        self, initialized_db, valid_customer_profile_dict
    ):
        """A re-ingest where ONLY etl_metadata changed must be a no-op.

        This pins the SOLUTION.md assumption that 'row' is defined by
        business state, not by raw payload.
        """
        ingest_customers(
            initialized_db, [valid_customer_profile_dict],
            source_file="customer_profile.jsonl",
            run_id="run-001",
            now=datetime(2025, 1, 1, 9, 0, 0),
        )
        bumped = {
            **valid_customer_profile_dict,
            "etl_metadata": {
                **valid_customer_profile_dict["etl_metadata"],
                "processed_at": "2099-12-31 23:59:59",
                "source_file": "re_emission.jsonl",
            },
        }
        counters = ingest_customers(
            initialized_db, [bumped],
            source_file="re_emission.jsonl",
            run_id="run-002",
            now=datetime(2025, 1, 2, 9, 0, 0),
        )
        assert counters["unchanged"] == 1
        assert counters["inserted"] == 0
        (n,) = initialized_db.execute(
            "SELECT COUNT(*) FROM customer_profile"
        ).fetchone()
        assert n == 1

    def test_business_change_creates_new_version_and_closes_old(
        self, initialized_db, valid_customer_profile_dict
    ):
        """A change in business data closes the old version (sets
        is_current=FALSE, valid_to=now) and opens a new one
        (is_current=TRUE, valid_from=now)."""
        t1 = datetime(2025, 1, 1, 9, 0, 0)
        t2 = datetime(2025, 1, 2, 9, 0, 0)
        ingest_customers(
            initialized_db, [valid_customer_profile_dict],
            source_file="customer_profile.jsonl",
            run_id="run-001", now=t1,
        )

        modified = {**valid_customer_profile_dict, "last_name": "高橋"}
        counters = ingest_customers(
            initialized_db, [modified],
            source_file="customer_profile.jsonl",
            run_id="run-002", now=t2,
        )
        assert counters["inserted"] == 1
        assert counters["unchanged"] == 0

        rows = initialized_db.execute(
            "SELECT last_name, is_current, valid_from, valid_to "
            "FROM customer_profile "
            "ORDER BY valid_from"
        ).fetchall()
        assert len(rows) == 2

        # Old version: closed at t2
        assert rows[0][0] == "山田"
        assert rows[0][1] is False
        assert rows[0][2] == t1
        assert rows[0][3] == t2

        # New version: open at t2
        assert rows[1][0] == "高橋"
        assert rows[1][1] is True
        assert rows[1][2] == t2
        assert rows[1][3] is None

    def test_batch_with_mix_of_new_changed_unchanged(
        self, initialized_db, valid_customer_profile_dict
    ):
        """One batch can mix three outcomes: new customer, change on
        an existing one, no-op on another existing one."""
        t1 = datetime(2025, 1, 1, 9, 0, 0)

        alice = {**valid_customer_profile_dict, "source_id": "ALICE"}
        bob = {**valid_customer_profile_dict, "source_id": "BOB"}

        ingest_customers(
            initialized_db, [alice, bob],
            source_file="customer_profile.jsonl",
            run_id="run-001", now=t1,
        )

        t2 = datetime(2025, 1, 2, 9, 0, 0)
        alice_changed = {**alice, "last_name": "佐藤"}
        carol = {**valid_customer_profile_dict, "source_id": "CAROL"}

        counters = ingest_customers(
            initialized_db,
            [alice_changed, bob, carol],  # change, no-op, new
            source_file="customer_profile.jsonl",
            run_id="run-002", now=t2,
        )
        assert counters == {
            "read": 3, "inserted": 2, "unchanged": 1, "rejected": 0
        }


# ===========================================================================
# Ingest memberships — SCD2 invariants
# ===========================================================================


class TestIngestMemberships:
    """SCD2 behavior on the membership table. Smaller suite because the
    SCD2 mechanics are shared with customer_profile and already tested."""

    def test_first_ingest_creates_one_current_row(
        self, initialized_db, valid_membership_dict
    ):
        counters = ingest_memberships(
            initialized_db, [valid_membership_dict],
            source_file="membership.jsonl",
            run_id="run-m-001",
            now=datetime(2025, 1, 1, 9, 0, 0),
        )
        assert counters == {
            "read": 1, "inserted": 1, "unchanged": 0, "rejected": 0
        }

    def test_status_change_creates_new_version(
        self, initialized_db, valid_membership_dict
    ):
        """active -> inactive is a real business change and must
        produce a new SCD2 version."""
        t1 = datetime(2025, 1, 1, 9, 0, 0)
        ingest_memberships(
            initialized_db, [valid_membership_dict],
            source_file="membership.jsonl",
            run_id="run-m-001", now=t1,
        )
        t2 = datetime(2025, 1, 2, 9, 0, 0)
        deactivated = {**valid_membership_dict, "status": "inactive"}
        counters = ingest_memberships(
            initialized_db, [deactivated],
            source_file="membership.jsonl",
            run_id="run-m-002", now=t2,
        )
        assert counters["inserted"] == 1
        assert counters["unchanged"] == 0

    def test_idempotency_on_repeat_ingest(
        self, initialized_db, valid_membership_dict
    ):
        ingest_memberships(
            initialized_db, [valid_membership_dict],
            source_file="membership.jsonl",
            run_id="run-m-001",
            now=datetime(2025, 1, 1, 9, 0, 0),
        )
        counters = ingest_memberships(
            initialized_db, [valid_membership_dict],
            source_file="membership.jsonl",
            run_id="run-m-002",
            now=datetime(2025, 1, 2, 9, 0, 0),
        )
        assert counters == {
            "read": 1, "inserted": 0, "unchanged": 1, "rejected": 0
        }


# ===========================================================================
# Rejection tables
# ===========================================================================


class TestRejection:
    """Invalid records must land in the *_rejected tables, with full
    context (run_id, raw_record, errors)."""

    def test_invalid_customer_goes_to_customer_profile_rejected(
        self, initialized_db, valid_customer_profile_dict
    ):
        bad = {**valid_customer_profile_dict, "guest_type": "vip_member"}  # not in enum

        counters = ingest_customers(
            initialized_db, [bad],
            source_file="customer_profile.jsonl",
            run_id="run-001",
            now=datetime(2025, 1, 1, 9, 0, 0),
        )
        assert counters == {
            "read": 1, "inserted": 0, "unchanged": 0, "rejected": 1
        }

        # The invalid record must NOT be in the main table.
        (n_main,) = initialized_db.execute(
            "SELECT COUNT(*) FROM customer_profile"
        ).fetchone()
        assert n_main == 0

        # It must be in the rejected table.
        rejected = initialized_db.execute(
            "SELECT run_id, source_type, source_id, errors "
            "FROM customer_profile_rejected"
        ).fetchall()
        assert len(rejected) == 1
        assert rejected[0][0] == "run-001"
        assert rejected[0][1] == "opera"
        assert rejected[0][2] == "12345"
        # `errors` is a JSON list of strings; it must mention the
        # offending field so a reviewer can tell why the row was excluded.
        assert "guest_type" in str(rejected[0][3])

    def test_invalid_membership_goes_to_membership_rejected(
        self, initialized_db, valid_membership_dict
    ):
        bad = {**valid_membership_dict, "status": "pending"}  # not in enum

        counters = ingest_memberships(
            initialized_db, [bad],
            source_file="membership.jsonl",
            run_id="run-m-001",
            now=datetime(2025, 1, 1, 9, 0, 0),
        )
        assert counters["rejected"] == 1

        rejected = initialized_db.execute(
            "SELECT errors FROM membership_rejected"
        ).fetchall()
        assert len(rejected) == 1
        assert "status" in str(rejected[0][0])


# ===========================================================================
# Ingestion log
# ===========================================================================


class TestIngestionLog:
    """Every pipeline run must be recorded in ingestion_log, even no-ops."""

    def test_run_recorded_with_correct_counters(
        self, initialized_db, valid_customer_profile_dict
    ):
        t1 = datetime(2025, 1, 1, 9, 0, 0)
        ingest_customers(
            initialized_db, [valid_customer_profile_dict],
            source_file="customer_profile.jsonl",
            run_id="run-001", now=t1,
        )
        rows = initialized_db.execute(
            "SELECT run_id, source_file, entity, "
            "       records_read, records_inserted, "
            "       records_unchanged, records_rejected "
            "FROM ingestion_log"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0] == (
            "run-001", "customer_profile.jsonl", "customer_profile",
            1, 1, 0, 0,
        )

    def test_noop_re_run_is_still_logged(
        self, initialized_db, valid_customer_profile_dict
    ):
        """A pure no-op re-run leaves a trace in ingestion_log so the
        audit knows the pipeline ran, even if no business state changed."""
        ingest_customers(
            initialized_db, [valid_customer_profile_dict],
            source_file="customer_profile.jsonl",
            run_id="run-001",
            now=datetime(2025, 1, 1, 9, 0, 0),
        )
        ingest_customers(
            initialized_db, [valid_customer_profile_dict],
            source_file="customer_profile.jsonl",
            run_id="run-002",
            now=datetime(2025, 1, 2, 9, 0, 0),
        )

        rows = initialized_db.execute(
            "SELECT run_id, records_inserted, records_unchanged "
            "FROM ingestion_log ORDER BY started_at"
        ).fetchall()
        assert len(rows) == 2
        assert rows[1] == ("run-002", 0, 1)

    def test_started_and_finished_timestamps_present(
        self, initialized_db, valid_customer_profile_dict
    ):
        """started_at must equal the injected `now`; finished_at must
        be set (>= started_at) once ingest returns."""
        t1 = datetime(2025, 1, 1, 9, 0, 0)
        ingest_customers(
            initialized_db, [valid_customer_profile_dict],
            source_file="customer_profile.jsonl",
            run_id="run-001", now=t1,
        )
        row = initialized_db.execute(
            "SELECT started_at, finished_at FROM ingestion_log"
        ).fetchone()
        started, finished = row
        assert started == t1
        assert finished is not None
        assert finished >= started