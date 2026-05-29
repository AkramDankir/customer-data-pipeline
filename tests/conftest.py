"""
Customer Data Pipeline's test suite shared pytest fixtures

Notes :
These dict-shaped fixtures mirror the JSONL records emitted and sent by upstream sources.
They are not to be mutated in place but rather spread ((`{**fixture, ...}`))
These fixtures represent the Happy-Path.
"""

import pytest


# CustomerProfile baseline - All required fields + representative subset of optional fiels are populated

@pytest.fixture
def valid_customer_profile_dict() -> dict:
    """
    A complient CustomerProfile dict (happy path).
    """
    return {
        # Required fields
        "source_type": "opera",
        "source_id": "12345",
        "guest_type": "member",           # enum: member | non_member
        "last_name": "山田",              # native script 
        "first_name": "太郎",
        "etl_metadata": {                 # required object
            "source_system": "opera",
            "source_file": "customer_profile_20250101.jsonl",
            "processed_at": "2025-01-01 09:00:00"
        },
        # Optional fields, for validation
        "last_name_kana": "やまだ",        # full-width hiragana only
        "first_name_kana": "たろう",       # YYYY-MM-DD
        "birthday": "1975-04-12",
        "emails": [
            {
                "is_primary": True,
                "email": "yamada.taro001@example.com"
            }
        ],
        "phones": [
            {
                "is_primary": True,
                "category": "mobile",     # enum: home | mobile
                "phone_number": "9012345678",
                "country_code": "+81"     # E.164 normalized
            }
        ],
        "addresses": [
            {
                "is_primary": True,
                "postal_code": "150-0001",
                "prefecture_or_state": "東京都",
                "city": "渋谷区",
                "street_address": "1-2-3",
                "building_name_and_number": "Sample Bldg 101",
                "full_address": "東京都渋谷区1-2-3 Sample Bldg 101"
            }
        ],
        "tags": ["FrequentGuest"],
        "created_at": "2024-08-14 15:19:39" # SPEC: YYYY-MM-DD HH:mm:ss

    }

# Membership baseline — All fields are required (no optionals).

@pytest.fixture
def valid_membership_dict() -> dict:
    """A compliant Membership dict (happy path).

    Key callouts:
    * `rank_name` is a STRING in SPEC (the reference output structure
      shows `rank_id` as integer; documented as an assumption gap).
    * `created_at` is a DATE (YYYY-MM-DD) here, unlike CustomerProfile
      where it is a DATETIME. Easy to confuse — the two validators
      must stay distinct.
    """
    return {
        "source_type": "opera",
        "source_id": "12345",
        "program_id": 2,                        # integer in SPEC
        "program_name": "Star Rewards",
        "membership_id": "MBR00000001",
        "rank_name": "Platinum",                # string in SPEC
        "created_at": "2021-08-10",             # YYYY-MM-DD only
        "status": "active",                     # enum: active | inactive
        "etl_metadata": {
            "source_system": "opera",
            "source_file": "membership_20250101.jsonl",
            "processed_at": "2025-01-01 09:00:00",
        },
    }


# DuckDB fixture — in-memory, isolated per test

import duckdb


@pytest.fixture
def duckdb_conn():
    """In-memory DuckDB connection, scoped to the test.

    Every test starts with a fresh, empty database; the :memory:
    instance disappears with the connection close. No filesystem
    side effects, no cross-test pollution.
    """
    conn = duckdb.connect(":memory:")
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def initialized_db(duckdb_conn):
    """In-memory DuckDB connection with the full schema created.

    Convenience fixture for tests that want to skip the setup_schema
    step and go straight to ingest behavior testing.
    """
    from src.ingest import setup_schema

    setup_schema(duckdb_conn)
    return duckdb_conn