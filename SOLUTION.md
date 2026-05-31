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