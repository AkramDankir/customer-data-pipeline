"""SHA256 row_hash over the business fields of a Pydantic model.

The hash provides two pipeline properties:

* Delta detection — comparing the new hash to the current SCD2 row's
  hash tells the ingest whether to insert a new version or no-op.
* Idempotency — excluding ``etl_metadata`` from the hash means a
  re-run with a fresh ``processed_at`` is a no-op, not a spurious
  new version.

See SOLUTION.md / Assumptions for the "row = business state, not
raw payload" decision that anchors this design.
"""

from __future__ import annotations
import hashlib
import json
from typing import Optional
from pydantic import BaseModel


# Fields excluded by default. etl_metadata is pipeline plumbing
# (source_file, processed_at) and must not affect delta detection.
_DEFAULT_HASH_EXCLUDE: frozenset[str] = frozenset({"etl_metadata"})


def compute_row_hash(
    model: BaseModel,
    exclude: Optional[set[str]] = None,
) -> str:
    """Return a hex SHA256 over the business fields of a model.

    Serialization uses ``model_dump(mode="json")`` so enums collapse
    to their string values and nested models flatten to plain dicts.
    The JSON encoding is canonical:

    * ``sort_keys=True`` so dict ordering is deterministic.
    * ``separators=(",", ":")`` so whitespace differences don't change
      the hash.
    * ``ensure_ascii=False`` so Japanese characters are preserved as
      single code points (cheaper to hash and identical to upstream).

    Args:
        model: A validated CustomerProfile or Membership.
        exclude: Top-level field names to drop before hashing. Defaults
            to ``{"etl_metadata"}``.

    Returns:
        Lowercase hex-encoded SHA256, 64 characters.

    Note:
        Array element ordering is preserved from the upstream payload.
        If an upstream source re-emits the same emails / phones in a
        different order, the hash will differ and a spurious new
        version will be created. Documented as a Future Improvement
        in SOLUTION.md.
    """
    excluded = exclude if exclude is not None else _DEFAULT_HASH_EXCLUDE
    payload = model.model_dump(mode="json", exclude=excluded)
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()