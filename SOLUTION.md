# Solution

## Prerequisites

- Python 3.11 or newer
- A POSIX-compatible shell (Linux, macOS, or WSL)

## Setup

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Installs (runtime + tooling):

- `duckdb` — embedded analytical SQL engine; the pipeline's storage layer
- `pydantic[email]` — record-level validation, with `EmailStr` and custom
  field / model validators (`[email]` activates RFC 5322 checking)
- `pytest`, `pytest-cov` — test runner and coverage tooling
- `mkdocs`, `mkdocs-material`, `mkdocstrings[python]` — documentation
  pipeline that auto-renders the Python API from docstrings and Pydantic
  metadata. Pinned via `mkdocs-material >= 9.7.5` which transitively
  enforces `mkdocs < 2` for build reproducibility (see "Known
  limitation: MkDocs ecosystem in transition" below).
- `ruff` — code formatter; enables prettier signature rendering by
  mkdocstrings, and would also drive linting in a future CI pipeline.

## Running the pipeline

After setting up the environment (see Setup), the pipeline runs in
two stages, each invoked as a Python module:

```bash
# Stage 1 — ingest upstream JSONL into the DuckDB SCD2 tables
python -m src.ingest

# Stage 2 — produce the sync-ready JSONL output from the DB
python -m src.prepare_sync
```

Each command emits a one-line INFO summary with its counters
(records read, inserted, unchanged, rejected for ingest; customers
read, written, excluded by reason for sync). Re-running either stage
against the same input is idempotent: ingest writes no new business
rows on the second run; prepare_sync produces byte-identical JSONL
output.

Outputs:

- DuckDB database: `src/db/pipeline.duckdb` (created on first ingest)
- Sync-ready JSONL: `src/data/output/sync_output.jsonl`

## Running the test suite

```bash
pytest -v                                     # full suite, verbose
pytest --cov=src --cov-report=term-missing    # with coverage report
```

## Inspecting the DuckDB database

The pipeline produces a persistent DuckDB database at
`src/db/pipeline.duckdb`. To run ad-hoc queries against it after an
ingestion run, choose one of two equivalent paths.

### Option A — DuckDB CLI

The DuckDB command-line shell is the most ergonomic option for
interactive exploration. It is NOT bundled with the Python `duckdb`
package — install it separately:

```bash
# Ubuntu / WSL
sudo snap install duckdb

# macOS
brew install duckdb

# Other platforms: standalone binaries at
# https://duckdb.org/docs/installation/
```

Then:

```bash
duckdb src/db/pipeline.duckdb
# Inside the REPL:
.tables
SELECT COUNT(*) FROM customer_profile WHERE is_current = TRUE;
```

### Option B — Python (no extra install)

The Python `duckdb` package is already a project dependency, so any
query can be run via a one-liner without installing the CLI:

```bash
python <<'PY'
import duckdb
conn = duckdb.connect("src/db/pipeline.duckdb", read_only=True)
print(conn.execute("SELECT COUNT(*) FROM customer_profile").fetchone())
conn.close()
PY
```

Option B fits scripts, CI, and environments without sudo; Option A
fits interactive exploration.

## Code structure

The two original scripts 
(`src/ingest.py`, `src/prepare_sync.py`) are **runnable entry points**.
The first is a package (`src/ingest/`) exposed via `python -m src.ingest`
through a `__main__.py` shim that delegates to `src/ingest/cli.py`;
the package decomposition (`schema.py`, `hashing.py`, `_scd2.py`,
`customers.py`, `memberships.py`, `audit.py`, `cli.py`) factors the
SCD2 algorithm into a single generic helper and keeps each module
focused. The second (`src/prepare_sync.py`) stays as a single file
because its scope is narrower; it contains no duplication to factor,
though a similar package decomposition could be applied in a future
improvement run.

The function signatures provided in the original repo
(`read_jsonl`, `read_from_db`) are bootstrap helpers, not API
contracts. They are refined where the design benefits:

- `read_jsonl` is replaced by `iter_jsonl`, a streaming generator that
  yields one decoded record at a time. Memory usage is O(1)
  regardless of file size; the downstream ingest functions accept
  any iterable, so the change is transparent at the call site.
- `read_from_db` retains its suggested shape, with the JSON-typed
  columns parsed at read time so the caller does not need to know
  the storage representation.

## Table schemas

The pipeline persists data in seven DuckDB tables. The DDL lives in
`src/sql/schema.sql` and is loaded and executed by `setup_schema()`
from `src/ingest/schema.py`.

### Business tables (SCD2)

```sql
customer_profile (
    source_type, source_id,                              -- natural key
    guest_type, last_name, first_name,
    last_name_kana, first_name_kana, birthday, created_at,
    emails, phones, addresses, tags,                     -- JSON arrays
    etl_metadata, row_hash,
    is_current, valid_from, valid_to,                    -- SCD2
    PRIMARY KEY (source_type, source_id, valid_from)
)
INDEX idx_cp_current (source_type, source_id, is_current)

membership (
    source_type, source_id, program_id, membership_id,   -- README 4-tuple
    program_name, rank_name, created_at, status,
    etl_metadata, row_hash,
    is_current, valid_from, valid_to,
    PRIMARY KEY (source_type, source_id, program_id, membership_id, valid_from)
)
INDEX idx_m_current (source_type, source_id, is_current)
```

### Audit tables

```sql
ingestion_log (
    run_id PRIMARY KEY,
    started_at, finished_at,
    source_file, entity,                                 -- 'customer_profile' | 'membership'
    records_read, records_inserted, records_unchanged, records_rejected
)

customer_profile_rejected (
    rejection_id PRIMARY KEY,
    run_id, rejected_at,
    source_type, source_id,                              -- NULL if missing upstream
    raw_record, errors                                   -- full payload + error list
)

membership_rejected (...)                                -- same shape as above

sync_log (
    run_id PRIMARY KEY,
    started_at, finished_at, output_file,
    customers_read, memberships_read,
    customers_excluded_eligibility, customers_excluded_conflict,
    customers_written
)

sync_rejected (
    rejection_id PRIMARY KEY,
    run_id, rejected_at,
    source_type, source_id,
    reason,                                              -- 'sync_ineligible' | 'email_conflict'
    details                                              -- structured context (JSON)
)
```

## History retention — SCD Type 2

The full history of every customer and membership is persisted using
the SCD Type 2 pattern: each business change becomes a new row, and
the previous row is closed by setting `is_current = FALSE` and
`valid_to = now`. The currently authoritative version of any natural
key is the row with `is_current = TRUE` (which also has
`valid_to IS NULL`).

This satisfies the *"every row ingested from JSONL must be preserved"*
requirement while keeping current-state queries fast (one indexed
predicate).

SCD2 is applied on the full row rather than splitting arrays (emails,
phones, addresses) into their own SCD2 tables. The trade-off: one
table per entity keeps the code small and is appropriate for the
volume of this project; per-attribute SCD2 is listed as a Future
Improvement for production scale.

**Time modeling — single-axis (known limitation).** Both `valid_from`
and `valid_to` reflect *system time*: the moment the pipeline observed
the change (`now` at ingest time), not the moment upstream business
activity actually occurred. A more rigorous design would be
bi-temporal: `valid_from` / `valid_to` driven by
`etl_metadata.processed_at` for business validity, plus a separate
`ingested_at` column for system observation — the two can legitimately
differ if upstream batches are processed with a delay. Single-axis
time is used for simplicity; the limit is acknowledged: queries of
the form *"what was X's state at business time T?"* are answered
approximately (assuming negligible upstream-to-pipeline latency).
Bi-temporal modeling is listed as a Future Improvement.

## Delta identification — row_hash

Every persisted row carries a SHA256 of its business fields (`row_hash`
column). It is computed by `compute_row_hash()` with `etl_metadata`
excluded by default; the JSON encoding is canonical (`sort_keys=True`,
no whitespace, `ensure_ascii=False`).

On every ingest, the new row's hash is compared to the current row's
hash for the same natural key. Three branches:

| Old | New | Action |
| --- | --- | --- |
| No current row | any new | INSERT new version |
| `hash_old == hash_new` | identical | NO-OP (no insert, no update) |
| `hash_old != hash_new` | changed | close old, INSERT new |

Excluding `etl_metadata` from the hash means a fresh `processed_at` or
a different `source_file` does NOT create a spurious new version. This
is the cornerstone of the idempotency contract below.

**Order sensitivity (known limitation).** The hash is computed over
arrays (emails, phones, addresses, tags) in the order upstream emits
them. If a source re-emits the same business content with elements
reordered (e.g. swapping the position of two emails), the hash differs
and a spurious new SCD2 version is created. Implementing an
order-agnostic hash via canonical sorting before hashing is
straightforward (~15 LoC, ~3 tests) but is deliberately deferred:
order changes from a well-behaved upstream are rare, and keeping the
hash order-sensitive means this pipeline acts as a detector for
unstable array ordering — a useful diagnostic signal rather than a
silent quirk. Listed as a Future Improvement.

## Idempotency

Re-running `python -m src.ingest` against the same input JSONL does
NOT affect the final business state of the database. Concretely:

* Running twice in a row produces zero new business rows on the
  second run (`records_inserted=0, records_unchanged=N`).
* Re-running with only `etl_metadata` updated (e.g. a new
  `processed_at`) also produces zero new rows — the upstream business
  payload defines the "row", not the pipeline plumbing metadata.

Both branches are pinned by tests (`TestIngestCustomers ::
test_repeat_ingest_same_hash_is_a_noop` and
`test_etl_metadata_change_alone_is_a_noop`).

The audit trail in `ingestion_log` still records the no-op run, so
*"did this pipeline run?"* and *"did it change anything?"* remain two
answerable, independent questions.

**Scope of idempotency.** The idempotency contract above applies to
the *business state* — the SCD2 tables `customer_profile` and
`membership`. The audit tables (`customer_profile_rejected`,
`membership_rejected`, `ingestion_log`, `sync_log`, `sync_rejected`)
are append-only journals: a re-run against the same input adds a new
`ingestion_log` row (which will show `inserted=0, unchanged=N`) and
re-appends the per-record rejections under a new `run_id`.
Deduplicating rejections by `(source_type, source_id, errors_hash)`
is listed as a Future Improvement; until then, downstream queries
should group by `run_id` if they want a single representative copy
per record.

## Partitioning strategy

The SCD2 design exposes **four logical partitioning axes** 
without additional code — every business row carries the columns
these axes need, and each axis is served by an existing 
index or natural ordering.

| Axis | Column(s) | Query pattern | Example predicate |
| --- | --- | --- | --- |
| **Version** | `is_current`, `valid_from`, `valid_to` | Current state / state as of T | `is_current=TRUE` |
| **System-time** | `valid_from`, `valid_to` | Changes observed in window | `valid_from BETWEEN D1 AND D2` |
| **Event-time** | `etl_metadata.processed_at` | Upstream activity in window | `processed_at BETWEEN D1 AND D2` |
| **Source** | `source_type` | Per-source filtering, multi-source ops | `source_type = 'opera'` |

> **Note on the sample dataset.** The examples below are designed to
> work against the provided sample data, which ingests in a single
> batch — every row therefore shares the same `valid_from`
> (system-time) and the same `etl_metadata.processed_at`
> (event-time, `2025-01-01 09:00:00`). The temporal axes are
> exercised at the design level (columns indexed, validity windows
> queryable) rather than by this sample's data; production data
> with multiple ingest batches over time would exercise them
> concretely. Where an example would return zero rows against this
> sample for that reason, it is noted explicitly.

A worked example composing two axes simultaneously — current state
restricted by event-time window:

```sql
-- Current state of all Opera customers whose upstream record was
-- processed during the January 2025 batch. Returns 197 rows on the
-- sample (all current Opera customers share processed_at = 2025-01-01).
SELECT source_type, source_id, last_name
FROM customer_profile
WHERE source_type = 'opera'
  AND is_current = TRUE
  AND json_extract_string(etl_metadata, '$.processed_at')
      BETWEEN '2025-01-01' AND '2025-01-31';
```

Per-axis examples for reference:

```sql
-- Axis 1: current state (587 rows on the sample)
SELECT * FROM customer_profile WHERE is_current = TRUE;

-- Axis 1 (historical variant): state as of a past system-time T.
-- Returns 0 rows on the sample because T = 2025-06-01 is before
-- the single 2026-05-30 ingest — but this is the canonical pattern
-- for point-in-time reconstruction on richer data.
SELECT * FROM customer_profile
WHERE valid_from <= '2025-06-01'
  AND (valid_to >  '2025-06-01' OR valid_to IS NULL);

-- Axis 2: changes observed in a system-time window. Returns 0 rows
-- on the sample because the single ingest happened on 2026-05-30,
-- outside the 2025 window queried here — illustrates the pattern
-- without exercising it on this dataset.
SELECT source_type, source_id, valid_from
FROM customer_profile
WHERE valid_from BETWEEN '2025-01-01' AND '2025-12-31';

-- Axis 3: upstream activity in an event-time window (returns 587
-- rows on the sample — all records processed on 2025-01-01).
SELECT source_type, source_id,
       json_extract_string(etl_metadata, '$.processed_at') AS processed
FROM customer_profile
WHERE json_extract_string(etl_metadata, '$.processed_at')
      BETWEEN '2025-01-01' AND '2025-01-31';

-- Axis 4: per-source count (197 Opera customers on the sample).
SELECT COUNT(*) FROM customer_profile
WHERE source_type = 'opera' AND is_current = TRUE;
```

The composite index `(source_type, source_id, is_current)` covers
the most frequent access pattern (current state by source); the
natural ordering of `valid_from` within each natural key handles
time-windowed queries efficiently. The audit tables (`ingestion_log`,
`sync_log`, `*_rejected`) are also queryable along the same axes
via their own timestamps and `run_id`.

### Physical partitioning — out of scope here, planned at DWH scale

DuckDB stores each table as a single file under
`src/db/pipeline.duckdb`. No physical partitioning (Parquet
`year=2025/month=01/` layout, table sharding) is in place. At this
volume (~600 customers, ~745 memberships) the entire
dataset fits in memory and all four logical axes are served by the
existing indexes; physical partitioning would add operational
complexity (file management, partition pruning, compaction) without
measurable benefit.

### At production scale — a BigQuery partitioning proposal

For a cloud data warehouse deployment — BigQuery used here as a
concrete example, principles transfer to Snowflake or Redshift —
the partitioning strategy maps onto two warehouse-native features:

- **Partition by `DATE(valid_from)`**. Time-partitioned tables prune
  query cost by skipping partitions outside the time range. Most
  SCD2 access patterns are time-windowed (system-time, point-in-
  time as-of) and benefit directly.
- **Cluster by `(source_type, source_id)`**. Clustering co-locates
  rows of the same natural key within a partition, optimizing
  current-state lookups and SCD2 hash comparisons during ingest.

```sql
CREATE TABLE customer_profile (
    source_type STRING NOT NULL,
    source_id   STRING NOT NULL,
    -- ... business columns ...
    valid_from  TIMESTAMP NOT NULL,
    valid_to    TIMESTAMP,
    is_current  BOOL NOT NULL,
    -- ... etl_metadata, row_hash ...
)
PARTITION BY DATE(valid_from)
CLUSTER BY source_type, source_id;
```

The `*_rejected` and `*_log` audit tables would partition by
`rejected_at` / `started_at` with partition expiration policies
(typically 90 days for operational audit, longer for compliance
retention). Event-time queries on `processed_at` would be served
by a materialized view if their frequency justified it.

## Validation approach

Validation happens in two layers with a deliberate separation of
concerns.

**Record-level validation** lives in `src/validation.py` using
Pydantic v2 models. Each entity (`CustomerProfile`, `Membership`) is a
typed model that encodes the SPEC field rules declaratively:

- `EmailStr` for RFC 5322 email format
- Custom `field_validator`s for full-width Hiragana, E.164 country
  codes, and the two distinct date/datetime formats
- A `model_validator` for cross-field rules within one record
  (intra-record email uniqueness)
- Closed `Enum`s for `guest_type`, `category`, and `status`

The public helpers `validate_customer` and `validate_membership` never
raise. They return a `ValidationResult` carrying:

- `is_valid: bool` — pass / fail
- `errors: list[str]` — one human-readable message per violated rule,
  prefixed with the field path (e.g. `emails.0.email: invalid format`)
- `record_ref: dict` — `{source_type, source_id}` so any excluded
  record can be traced back to its line in the upstream JSONL

This structure satisfies the evaluation criterion *"can a reviewer
tell why a given row was excluded?"*: every exclusion is logged with
both a stable identifier and a precise reason.

**Documentation rigor** (in support of auto-generated docs via mkdocs):

- Google-style docstrings throughout, with Attributes: sections on
  Pydantic models and dataclasses, and Args/Returns/Raises sections
  on validators and public helpers.
- Pydantic Field() metadata on every model attribute: description,
  examples drawn from real upstream values (Japanese addresses,
  E.164 codes, rank names). Surfaces in model_json_schema() and is
  consumed by mkdocstrings.

**Cross-record validation** (e.g. email uniqueness across all
customers) requires scanning the entire table and cannot be expressed
at the Pydantic level. It lives in `prepare_sync.py` as DuckDB SQL
and is documented in the "Cross-record validation" section below.

**Why Pydantic and not Great Expectations.** GE offers versioned
expectation suites and HTML Data Docs that are valuable in production.
For a tight timing scope, the setup overhead (DataContext, Checkpoints,
DuckDB integration) is time and effort consuming. Pydantic provides
the same record-level guarantees with far less ceremony while keeping
the rules colocated with the data models. GE is listed as a Future
Improvement.

## Cross-record validation

The record-level validation layer (`src/validation.py`) cannot
express invariants that span multiple customers. Two such invariants
exist in this pipeline and are enforced at sync time, in
`src/prepare_sync.py`:

- **Cross-customer email uniqueness.** Two `is_current=TRUE` customers
  must not share an email address (case-insensitive comparison). When
  a conflict is detected, both involved customers are excluded from
  the sync output, with an entry in `sync_rejected` carrying
  `reason='email_conflict'` and structured `details` listing the
  conflicting emails and other owners. See Assumptions for the
  rationale behind enforcing this at sync time rather than ingest
  time.

- **Sync-eligibility membership join.** A `member` customer is
  sync-eligible only if at least one Membership row with
  `status='active'` exists for them. The join is performed on the
  natural key `(source_type, source_id)`. Customers failing this rule
  are logged to `sync_rejected` with `reason='sync_ineligible'`.

Customers excluded by either rule remain in the SCD2 tables (history
is preserved); they are absent only from the sync feed. The question
*"why was customer X not in the sync output?"* can be answered via:

```sql
SELECT reason, details
FROM sync_rejected
WHERE source_type = ? AND source_id = ?
ORDER BY rejected_at DESC;
```

## Auto-generated technical docs

The Python API of `src/validation.py` is rendered to a static
documentation site by **MkDocs + Material + mkdocstrings**, reading
the Google-style docstrings and the Pydantic `Field(description,
examples)` metadata directly from the source code. No doc
duplication, no drift between code and docs.

The site is **not built into the repository** — it is regenerated on
demand:

```bash
pip install -r requirements.txt
mkdocs serve         # live-reload at http://127.0.0.1:8000
mkdocs build         # static site under ./site/
```

The choice of MkDocs over Sphinx is pragmatic: setup is easy,
Material theme is production-grade out of the box, and
`mkdocstrings[python]` natively understands Pydantic v2 — so adding
a new model in `validation.py` requires zero documentation work to
surface it on the rendered site.

This is the equivalent of **Great Expectations' Data Docs** for this
stack: a discoverable, browsable artifact that lets a data consumer
answer *"what fields does a customer record have, and what rules
must they satisfy?"* without reading Python source.

### Known limitation: MkDocs ecosystem in transition

As of early 2026, the MkDocs ecosystem entered a period of
fragmentation: MkDocs 2.0 was announced as a backward-incompatible
rewrite that removes plugin support, and Material for MkDocs (the
theme used here) declared incompatibility and pivoted to a new tool
called Zensical. The stack chosen here remains functional today —
`mkdocs-material >= 9.7.5` pins `mkdocs < 2` transitively so the
build is reproducible — and Material is committed to bug fixes and
security updates until November 2026.

For a longer-lived version of this project, the documented migration
options are: (a) move to Zensical, (b) switch to Sphinx + sphinx-
autodoc-pydantic, or (c) freeze on the current stack with the
understanding that no new features will be added. Listed as a
Future Improvement.

## Assumptions

These are decisions made to resolve ambiguities in the SPEC. Each is
documented so a reviewer can audit and challenge them.

- **Emails are objects, not strings.** SPEC text reads
  *"emails — array of strings"*, but the inline example and the
  reference output structure both show
  `{is_primary: bool, email: str}`. The upstream sample data uses the
  object form. Following the data, emails are modeled as objects.

- **`rank_name` (string) is emitted, not `rank_id` (integer).** SPEC
  declares `rank_name: string` on Membership; the reference output
  structure shows `rank_id: integer`. The upstream sample data
  contains only `rank_name`; no mapping table is provided. The
  pipeline emits what it receives (`rank_name`). Building a
  `rank_name → rank_id` resolution layer is out of scope and listed as
  a Future Improvement.

- **All `Address` fields are required except `id`.** The SPEC describes
  the address structure as `{id, is_primary, postal_code,
  prefecture_or_state, city, street_address, building_name_and_number,
  full_address}` and explicitly calls out only `id` as optional — it
  could be Null on creation and received later via webhook.
  Following the same convention used for `phones` and `etl_metadata`
  (listed fields treated as required unless called out otherwise),
  every other address field is required. Partial addresses are
  excluded from sync, with the missing field listed in the
  exclusion's error trace for auditability.

- **`non_member` customers with memberships are emitted without their
  memberships.** The SPEC does not address what to do when a customer
  with `guest_type='non_member'` is associated with one or more
  Membership rows in the upstream data. The customer's `guest_type`
  is treated as authoritative: a `non_member` is emitted with an
  empty memberships array, regardless of any rows that may exist in
  the membership table for that `(source_type, source_id)` pair.
  This is consistent with the semantic that `non_member` means
  *"not enrolled in any loyalty program"*. Stale membership rows are
  not surfaced in the sync output, but they remain visible in the
  DuckDB history table for downstream investigation.

- **Hiragana validation is strict.** The kana validator accepts only
  U+3041–U+3096 (hiragana block) and U+309D–U+309E (iteration marks).
  It rejects the prolonged sound mark `ー` (U+30FC), which is in the
  Katakana Unicode block even though it appears in some modern
  hiragana writing. This errs on the side of the SPEC's literal
  wording *"full-width Hiragana only"*. Empirically confirmed on the
  provided sample data: the 5 records rejected on a kana field
  carried genuinely non-Hiragana values (katakana, Latin, mixed
  scripts), with no borderline U+30FC cases observed.

- **`etl_metadata.processed_at` is not format-validated.** The SPEC
  types it as datetime but does not pin a format. It is kept as `str`
  so minor variations (e.g. timezone suffix) do not exclude an
  otherwise valid customer. Strict format validation is a Future
  Improvement.

- **Intra-record email uniqueness is case-insensitive.** RFC 5321
  makes the local-part theoretically case-sensitive, but real-world
  mailbox practice treats it case-insensitively. Comparing emails
  lower-cased catches the typical "duplicate with different casing"
  data quality issue.

- **Pydantic default coercion is accepted.** With `strict=False` (the
  default), Pydantic coerces compatible types — e.g. a `program_id`
  arriving as `"145"` is accepted as `145`. This makes the pipeline
  resilient to upstream serialization quirks. Per-field strictness
  can be re-enabled if a regression demands it.

- **A "row" in the pipeline is the business state, not the upstream
  payload.** Resolves the ambiguity by treating the *business state*
  as the row of record: `row_hash` is computed with `etl_metadata`
  excluded, so the same business data with a different `processed_at`
  produces no new SCD2 version. The `etl_metadata` of the *first*
  ingest that materialized a business state is preserved on the row;
  ingestion events themselves (including no-op idempotent re-runs)
  are tracked separately in `ingestion_log`. This separation
  satisfies all three requirements under both literal ("same bytes")
  and semantic ("same business content") readings of "same input".

- **Cross-customer email uniqueness is enforced at sync time, not at
  ingest time.** The SPEC requires *"Each email address must be unique
  across all customers"*. This constraint is enforced at the sync
  layer (`prepare_sync.py`), not at ingest, for three reasons:
  (a) the SPEC states the invariant on the synced output, not on the
  storage layer; (b) enforcement at ingest makes record acceptance
  dependent on arrival order, which would break determinism under
  upstream re-ordering; (c) two `is_current` customers sharing an
  email is typically a signal of upstream data quality (e.g.
  duplicate profile creation) that warrants manual investigation —
  destroying one of the two at ingest would erase that signal.
  Concretely: both conflicting customers are excluded from the sync
  output, with an entry in `sync_rejected` (reason=`email_conflict`).
  They remain in the SCD2 tables, visible to data stewards.

## Trade-offs

Six design decisions deserve explicit articulation: what was chosen,
what was given up, and why the chosen option is the right fit for
this scope.

### Pydantic record-level validation vs full-SQL ingestion

Validation runs in Python via Pydantic models rather than in pure
DuckDB SQL against a staging table. Full-SQL ingestion would deliver
a ~100× throughput improvement (vectorized COPY FROM JSONL,
bulk-inserted SCD2) and would enforce schema invariants at the
storage layer directly. The trade-off is **expressiveness and audit
granularity**: Pydantic captures RFC 5322 emails, Unicode-block
Hiragana, E.164 phones, and intra-record uniqueness in concise
declarative code — each producing a per-field error path in
`ValidationResult.errors`. Equivalent SQL would be verbose regex
gymnastics with binary pass/fail granularity per rule. At ~1300
records the throughput gap is invisible (sub-second runs); the
richer audit trail directly serves *"why was this row excluded?"*
criterion. At >10M records the calculation would flip,
and a hybrid approach (SQL pre-filter on cheap rules, Pydantic for
the rest) would become necessary — listed as a Future Improvement.

### SCD2 on full row vs per-attribute SCD2

Each customer is versioned as a single SCD2 row with arrays (emails,
phones, addresses) serialized as JSON columns. A per-attribute design
would split each array into its own SCD2 table, halving history bloat
on changes that only touch one sub-object and enabling per-attribute
lineage queries. The trade-off is **code volume and join complexity**:
per-attribute SCD2 would multiply the SCD2 mechanics by four
(`customer_emails`, `customer_phones`, `customer_addresses`, plus the
scalars table), and current-state reconstruction would require four
joins instead of one indexed lookup. For this project's volume and
the absence of per-attribute analytics requirements, the single-row
design is the right size. Per-attribute SCD2 is a Future Improvement
explicitly tied to production scale.

### Order-sensitive vs canonical row_hash

The hash is computed over arrays in the order upstream emits them.
An order-agnostic version would sort array elements by a stable key
(email, phone_number, full_address) before hashing, eliminating
spurious version creation when upstream re-emits the same content in
a different order. The trade-off is **diagnostic signal vs silent
absorption**: an upstream that re-orders arrays between runs is
expressing a real instability worth surfacing, not hiding. Order
changes from a well-behaved source are rare; when they happen, the
visible spurious version is a useful detector. Canonical sorting is
listed as a Future Improvement — easy to implement once an upstream
 instability is observed and confirmed to be benign.

### Single-axis vs bi-temporal time modeling

`valid_from` and `valid_to` reflect system time (`now` at ingest), not
business time (`etl_metadata.processed_at`). A bi-temporal model
would split the two axes: `valid_from` / `valid_to` driven by
`processed_at` (business time), plus an `ingested_at` column for
system observation. The trade-off is **precision vs simplicity**:
single-axis answers *"what is X's current state?"* exactly and
*"what was X's state at time T?"* approximately (assuming
negligible upstream-to-pipeline latency). Bi-temporal answers both
exactly but doubles the temporal columns and requires the SCD2
queries to be explicit about which axis they intend. For this version
of the project single-axis is sufficient. Bi-temporal is a Future Improvement.

### Sync-time vs ingest-time cross-customer email uniqueness

Email uniqueness across customers is enforced in `prepare_sync.py`
(both conflicting customers excluded from the JSONL feed) rather than
in `ingest_customers` (where a conflicting record would be rejected
at storage time). Ingest-time enforcement would be simpler to reason
about (the constraint becomes a storage invariant) but introduces
two failures: **order-dependency** (which customer "wins" depends on
upstream JSONL ordering, breaking determinism) and **signal
destruction** (two `is_current` customers sharing an email is a
real data quality alert that ingest-time rejection would erase
instead of surface). Sync-time enforcement keeps the SCD2 tables as
the system of record, excludes both conflicting customers from the
sync feed in a deterministic way, and preserves the alert for
investigation by data stewards via the `sync_rejected` table. The
trade-off is explicitly documented in Assumptions.

### JSON-serialized arrays vs normalized child tables

Customer arrays (emails, phones, addresses, tags) are stored as JSON
columns within `customer_profile` rather than in separate child
tables linked by foreign keys. JSON columns trade **relational query
power** (no joins, no SQL aggregation across array elements without
DuckDB's JSON functions) for **storage simplicity** (one row per
customer version, no orphan management, atomic updates). For this
pipeline's downstream consumer — a sync JSONL feed that wants the
arrays nested back together — the JSON representation is the
straight-line answer; normalizing into child tables would mean
flattening at ingest then re-nesting at sync, doing work twice for no
gain. Child-table normalization is implied by per-attribute SCD2 (see
above) and would be considered jointly with it.

## Orchestration & production deployment

In its current form, the pipeline runs as two manually-invoked Python
modules. This is intentional for this version but would need
an orchestration layer for production deployment.

The current design already supports production properties like:

- **Idempotent ingest** (row_hash on business fields) makes retries
  and backfills safe — running the pipeline twice yields the same
  business state.
- **Per-run audit** (`ingestion_log`, `sync_log`, `*_rejected` tables)
  provides the observability foundation: every run, every exclusion,
  every counter is queryable from DuckDB.
- **Deterministic output** (md5-stable across consecutive runs) makes
  replay trivially verifiable.

What a production deployment would add on top:

- **Scheduling**: an Airflow/Dagster/Prefect DAG with the two
  stages as dependent tasks; cron-like trigger for batch cadence,
  with manual ad-hoc invocation preserved as an escape hatch.
- **Incremental processing**: watermarks on
  `etl_metadata.processed_at` to avoid re-reading the entire upstream
  file each run. The current full-refresh approach is acceptable at
  this volume but does not scale to multi-GB sources.
- **Failure handling**: stage-level retry with exponential backoff
  for transient infrastructure errors; per-record dead-lettering
  already in place via the `*_rejected` tables; alerting on
  rejection-rate spikes or sync exclusion regressions.
- **Metrics export**: `ingestion_log` and `sync_log` rows shipped to
  Prometheus / Datadog as counters, with SLOs on processing latency
  and acceptable rejection ratios.

These are deliberately not implemented for this version to keep
the deliverable focused on the core pipeline contract; specific items
adjacent to orchestration (structured logging, deduplicated audit)
are also tracked under Future Improvements above.


## Future Improvements

Improvements deliberately deferred. Each is listed with a brief
rationale linking back to where the design currently makes a
conservative choice.

### Storage & history

1. **Per-attribute SCD2.** Split `customer_emails`, `customer_phones`,
   `customer_addresses` into their own SCD2 tables to halve history
   bloat on partial updates and enable per-attribute lineage queries.
   Triggered when production volume justifies it or when
   per-attribute change analytics become a downstream requirement.

2. **Bi-temporal time modeling.** Add an `ingested_at` (system-time)
   column alongside the existing `valid_from` / `valid_to` repurposed
   as business-time (`etl_metadata.processed_at`). Enables exact
   point-in-time business queries even when upstream batches are
   processed with a delay.

3. **Order-agnostic row_hash.** Sort array elements by a stable key
   (email address, `(country_code, phone_number)`, `full_address`)
   before hashing. Adopt once an upstream is observed to re-emit 
   arrays in inconsistent order and the change is confirmed benign.

### Validation

4. **Strict format on `etl_metadata.processed_at`.** Currently
   tolerated as free-form `str` to absorb minor upstream variations.
   Replace with a strict parser once upstream formats stabilize.

5. **`rank_name` → `rank_id` resolution layer.** Add a
   `rank_dimension` table mapping rank names to stable IDs, and emit
   `rank_id` in the sync output to match the SPEC's
   `reference_output_structure.jsonl`. Requires upstream to deliver
   the mapping table.

6. **Great Expectations layer.** Add GE Data Docs on top of the
   Pydantic models for non-developer auditing. Trades setup overhead
   for richer expectation suites and HTML reports. Considered out of
   scope for the time being.

### Performance & throughput

7. **DuckDB Appender API for bulk INSERT.** Replace the per-record
   `INSERT INTO ... VALUES (?, ...)` loop in `_scd2.py` with the
   DuckDB Appender, which batches inserts vectorized in C++. Yields
   ~5-10× ingest throughput at the cost of ~30 LoC of refactor.
   Triggered when ingest exceeds ~10k records / batch.

8. **Native `COPY FROM` JSONL with staging-table validation.**
   Replace `iter_jsonl` + per-record Pydantic with a DuckDB
   `COPY FROM 'file.jsonl' (FORMAT JSON)` into a staging table, then
   apply SQL pre-filters for cheap rules (NOT NULL, enum membership)
   before passing the remainder to Pydantic for rich validation.
   Hybrid approach articulated in the Trade-offs section.

9. **Streaming `read_from_db`.** Currently materializes both customer
   and membership lists in memory at sync time (necessary for
   cross-record analysis on customers). At very high volume,
   membership reads could be streamed with `(source_type, source_id)`
   indexing into the customer iteration.

### Observability & ops

10. **Structured JSON logging.** Replace stdlib `logging` with
    `structlog` or `python-json-logger` for machine-parsable run
    summaries, enabling automated alerting on `records_rejected`
    spikes or `excluded_conflict` regressions.

11. **Deduplicated rejection audit.** Currently `sync_rejected` and
    `*_rejected` grow on every run (append-only audit, per Scope of
    idempotency). Add a `rejection_hash` column on
    `(source_type, source_id, errors_hash)` to enable deduplication
    queries and bounded long-term growth.

12. **MkDocs ecosystem migration.** Plan a migration path off
    MkDocs + Material once Material's November 2026 support window
    closes. Options: Zensical (recommended by the Material team) or
    Sphinx + sphinx-autodoc-pydantic. See "Known limitation: MkDocs
    ecosystem in transition" above.

## AI Assistance

Claude (Anthropic) was used as an assistant for this project:
for architecture validation, TDD scaffolding,
documentation drafting and correction, and trade-off articulation.
Some concepts like Hiragana patterns and validation methods previously
unknown to the author were also researched and understood via AI chat.
Design decisions and assumptions were challenged, and either accepted,
modified, or rejected by the author. The author takes
full responsibility for the submitted artifact and its quality.