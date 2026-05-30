-- Pipeline schema for the customer data pipeline.
--
-- Owned by src.ingest.schema:setup_schema(), which reads this file
-- and executes it against a DuckDB connection. Every CREATE statement
-- uses IF NOT EXISTS so setup is idempotent — re-running the pipeline
-- against an already-initialized database is safe.

-- ===========================================================================
-- customer_profile
-- ===========================================================================
-- SCD2 over the full customer business state. Arrays (emails, phones,
-- addresses, tags) are serialized as JSON; they are unpacked in
-- prepare_sync.py at output time.
-- PK is source_type + source_id + valid_from for SCD2 versioning 
CREATE TABLE IF NOT EXISTS customer_profile (
    source_type        VARCHAR NOT NULL,
    source_id          VARCHAR NOT NULL,

    guest_type         VARCHAR NOT NULL,
    last_name          VARCHAR NOT NULL,
    first_name         VARCHAR NOT NULL,
    last_name_kana     VARCHAR,
    first_name_kana    VARCHAR,
    birthday           VARCHAR,
    created_at         VARCHAR,

    emails             JSON,
    phones             JSON,
    addresses          JSON,
    tags               JSON,

    etl_metadata       JSON NOT NULL,
    row_hash           VARCHAR NOT NULL,

    is_current         BOOLEAN NOT NULL,
    valid_from         TIMESTAMP NOT NULL,
    valid_to           TIMESTAMP,

    PRIMARY KEY (source_type, source_id, valid_from)
);

CREATE INDEX IF NOT EXISTS idx_cp_current
    ON customer_profile (source_type, source_id, is_current);


-- ===========================================================================
-- membership
-- ===========================================================================
-- PK is a 4-tuple + valid_from for SCD2 versioning.
-- A single customer can hold multiple memberships across programs.
CREATE TABLE IF NOT EXISTS membership (
    source_type        VARCHAR NOT NULL,
    source_id          VARCHAR NOT NULL,
    program_id         INTEGER NOT NULL,
    program_name       VARCHAR NOT NULL,
    membership_id      VARCHAR NOT NULL,
    rank_name          VARCHAR NOT NULL,
    created_at         VARCHAR NOT NULL,
    status             VARCHAR NOT NULL,

    etl_metadata       JSON NOT NULL,
    row_hash           VARCHAR NOT NULL,

    is_current         BOOLEAN NOT NULL,
    valid_from         TIMESTAMP NOT NULL,
    valid_to           TIMESTAMP,

    PRIMARY KEY (source_type, source_id, program_id, membership_id, valid_from)
);

CREATE INDEX IF NOT EXISTS idx_m_current
    ON membership (source_type, source_id, is_current);


-- ===========================================================================
-- ingestion_log
-- ===========================================================================
-- One row per pipeline run, including no-op (idempotent) runs.
-- Decouples "did the pipeline run?" from "did business state change?".
CREATE TABLE IF NOT EXISTS ingestion_log (
    run_id             VARCHAR PRIMARY KEY,
    started_at         TIMESTAMP NOT NULL,
    finished_at        TIMESTAMP,
    source_file        VARCHAR NOT NULL,
    entity             VARCHAR NOT NULL,
    records_read       INTEGER NOT NULL,
    records_inserted   INTEGER NOT NULL,
    records_unchanged  INTEGER NOT NULL,
    records_rejected   INTEGER NOT NULL
);


-- ===========================================================================
-- customer_profile_rejected
-- ===========================================================================
-- Records that failed record-level validation in src.validation are
-- routed here with their full raw payload and the list of errors,
-- so excluded rows remain auditable.
CREATE TABLE IF NOT EXISTS customer_profile_rejected (
    rejection_id       VARCHAR PRIMARY KEY,
    run_id             VARCHAR NOT NULL,
    rejected_at        TIMESTAMP NOT NULL,
    source_type        VARCHAR,
    source_id          VARCHAR,
    raw_record         JSON NOT NULL,
    errors             JSON NOT NULL
);


-- ===========================================================================
-- membership_rejected
-- ===========================================================================
-- Same shape and purpose as customer_profile_rejected, for the
-- membership entity.
CREATE TABLE IF NOT EXISTS membership_rejected (
    rejection_id       VARCHAR PRIMARY KEY,
    run_id             VARCHAR NOT NULL,
    rejected_at        TIMESTAMP NOT NULL,
    source_type        VARCHAR,
    source_id          VARCHAR,
    raw_record         JSON NOT NULL,
    errors             JSON NOT NULL
);


-- ===========================================================================
-- sync_log
-- ===========================================================================
-- One row per prepare_sync run. Mirror of ingestion_log for the sync
-- layer. Records how many customers/memberships were read, how many
-- were excluded (split by reason), and how many ended up in the
-- output JSONL.
CREATE TABLE IF NOT EXISTS sync_log (
    run_id                          VARCHAR PRIMARY KEY,
    started_at                      TIMESTAMP NOT NULL,
    finished_at                     TIMESTAMP,
    output_file                     VARCHAR NOT NULL,
    customers_read                  INTEGER NOT NULL,
    memberships_read                INTEGER NOT NULL,
    customers_excluded_eligibility  INTEGER NOT NULL,
    customers_excluded_conflict     INTEGER NOT NULL,
    customers_written               INTEGER NOT NULL
);


-- ===========================================================================
-- sync_rejected
-- ===========================================================================
-- Records that passed ingest-time validation but are excluded from
-- the sync output at prepare_sync time. Reasons:
--   * 'sync_ineligible' — member with no active membership
--   * 'email_conflict'  — at least one email shared with another
--                         current customer
-- Independent from customer_profile_rejected / membership_rejected,
-- which track *ingest-time* validation failures.
CREATE TABLE IF NOT EXISTS sync_rejected (
    rejection_id   VARCHAR PRIMARY KEY,
    run_id         VARCHAR NOT NULL,
    rejected_at    TIMESTAMP NOT NULL,
    source_type    VARCHAR NOT NULL,
    source_id      VARCHAR NOT NULL,
    reason         VARCHAR NOT NULL,
    details        JSON NOT NULL
);