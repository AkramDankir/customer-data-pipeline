# Customer Data Pipeline

End-to-end batch pipeline that ingests upstream customer and
membership JSONL files into DuckDB and produces a sync-ready,
denormalized JSONL output containing only valid, sync-eligible
customers.

This site documents the **Python API** of the pipeline, rendered
directly from the Pydantic models, docstrings, and `Field(...)`
metadata in the source code. It is regenerated on every change —
no manual maintenance, no drift between code and docs.

## What you'll find here

- **[Schemas](schemas.md)** — every data model in the pipeline
  (`CustomerProfile`, `Membership`, and nested types) with field
  descriptions, types, examples drawn from real upstream values,
  and the validation rules enforced on each attribute.
- **[Validators](validators.md)** — the public helpers
  (`validate_customer`, `validate_membership`,
  `check_sync_eligibility`) and the `ValidationResult` structure
  that carries auditable validation outcomes.

## Where the rest lives

This auto-generated site covers the *technical contract* of the
validation layer. The *design narrative* — Data modeling choices,
 why row_hash, why two validation layers, the assumptions made
 to resolve SPEC ambiguities, and the trade-offs — lives in
[`SOLUTION.md`](https://github.com/) at the root of the repository.

## Running locally

```bash
pip install -r requirements.txt
mkdocs serve
```

Then open <http://127.0.0.1:8000>.