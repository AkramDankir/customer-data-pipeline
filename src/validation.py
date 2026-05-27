"""
Validation logic for the customer data pipeline.

Currently a SKELETON — just enough structure for the test suite to
import and run. Every class declares the required fields;
every function raises NotImplementedError. This is the canonical
TDD "red" state: tests fail with clear messages, not import errors.

TODO :
  * Pydantic field validators (E.164, hiragana, date formats, ...)
  * Intra-record email uniqueness via @model_validator
  * validate_customer / validate_membership wrappers
  * check_sync_eligibility business rule
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from pydantic import BaseModel


# ---------------------------------------------------------------------------
# Skeleton Pydantic models — no validators yet, just the shape.
# Validators come in the GREEN iteration.
# ---------------------------------------------------------------------------

class CustomerProfile(BaseModel):
    """Skeleton — will gain field validators in the next iteration."""
    source_type: str
    source_id: str
    guest_type: str
    last_name: str
    first_name: str
    etl_metadata: dict   # promoted to a sub-model once validators land


class Membership(BaseModel):
    """Skeleton — all fields required per SPEC, validators to come."""
    source_type: str
    source_id: str
    program_id: int
    program_name: str
    membership_id: str
    rank_name: str
    created_at: str
    status: str
    etl_metadata: dict


# ---------------------------------------------------------------------------
# ValidationResult — auditable structure for excluded records.
# ---------------------------------------------------------------------------

@dataclass
class ValidationResult:
    """Outcome of validating a single record.

    Attributes
    ----------
    is_valid     : whether the record passes ALL validation rules.
    errors       : human-readable error messages (one per violated rule).
    record_ref   : minimal identifier (source_type + source_id) so a
                   so we can trace the excluded records back to the source JSONL file.
    """
    is_valid: bool
    errors: list[str] = field(default_factory=list)
    record_ref: Optional[dict] = None


# ---------------------------------------------------------------------------
# Public API — implementations to come
# ---------------------------------------------------------------------------

def validate_customer(record: dict) -> tuple[Optional[CustomerProfile], ValidationResult]:
    """Validate one CustomerProfile dict. To be implemented."""
    raise NotImplementedError("validate_customer not implemented yet (TDD red phase)")


def validate_membership(record: dict) -> tuple[Optional[Membership], ValidationResult]:
    """Validate one Membership dict. To be implemented."""
    raise NotImplementedError("validate_membership not implemented yet (TDD red phase)")


def check_sync_eligibility(
    customer: CustomerProfile,
    memberships: list[Membership],
) -> tuple[bool, str]:
    """Return (is_eligible, reason). To be implemented."""
    raise NotImplementedError("check_sync_eligibility not implemented yet (TDD red phase)")