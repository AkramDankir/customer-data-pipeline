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

Installs:

- `duckdb` — embedded analytical SQL engine; the pipeline's storage layer
- `pydantic[email]` — record-level validation, with `EmailStr` and custom
  field / model validators
- `pytest`, `pytest-cov` — test runner and coverage tooling

## Running the test suite

```bash
pytest -v                                     # full suite, verbose
pytest --cov=src --cov-report=term-missing    # with coverage report
```