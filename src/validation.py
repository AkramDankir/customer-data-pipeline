"""Record-level validation for the customer data pipeline.

This module is the single source of truth for *"what makes a record
valid at the entity level"*. It declares Pydantic data
models that describe upstream customer and membership records, the
field validators that enforce the SPEC's rules, and the public helpers
that wrap validation into traceable outcomes.

Architecture:
    Two validation layers are intentionally separated:

    * Record-level (here): Pydantic models with ``field_validator`` and
      ``model_validator`` decorators. Fast, parallelizable, declarative.
    * Cross-record (``prepare_sync.py``): DuckDB SQL queries that scan
      whole tables. Efficient on volume, expressive on joins.

    The public entry points (``validate_customer``,
    ``validate_membership``) never raise. They return a
    :class:`ValidationResult` carrying both the boolean outcome and a
    list of human-readable error messages, so excluded records remain
    auditable.

See Also:
    SOLUTION.md — design decisions, assumptions, and trade-offs.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional

from pydantic import (
    BaseModel,
    EmailStr,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

# ---------------------------------------------------------------------------
# Module logger
# ---------------------------------------------------------------------------
logger = logging.getLogger(__name__)


# ===========================================================================
# Module-level regex constants
# ===========================================================================
# Reused by validators below. Kept at module scope because 
# Pydantic v2 would otherwise interpret them as model fields.

# Hiragana characters (U+3041 ぁ to U+3096 ゖ) plus iteration marks
# (U+309D ゝ and U+309E ゞ). Excludes the prolonged sound mark "ー"
# (U+30FC) which is in the Katakana block — interpreting "full-width
# Hiragana only" in the SPEC strictly. See SOLUTION.md / Assumptions.
_HIRAGANA_RE = re.compile(r"^[\u3041-\u3096\u309D\u309E]+$")

# Strict date and datetime patterns. We check the literal shape with
# regex AND parse with datetime.strptime so impossible dates like
# 2024-02-30 are rejected.
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

# E.164 phone country_code: leading "+", first digit 1-9 (no leading
# zero), then up to 14 more digits (total 1-15 digits per the standard).
_E164_RE = re.compile(r"^\+[1-9]\d{0,14}$")


# ===========================================================================
# Enums — closed sets of values declared by the SPEC.
# ===========================================================================
# Subclassing ``str`` makes them JSON-serializable without extra work and
# lets us compare directly with raw strings if needed.


class GuestType(str, Enum):
    """enum: whether a customer is a loyalty member."""

    member = "member"
    non_member = "non_member"


class PhoneCategory(str, Enum):
    """enum: phone category."""

    home = "home"
    mobile = "mobile"


class MembershipStatus(str, Enum):
    """enum: status of a Membership row."""

    active = "active"
    inactive = "inactive"


# ===========================================================================
# Nested Pydantic models — building blocks of CustomerProfile and Membership.
# ===========================================================================


class EtlMetadata(BaseModel):
    """Pipeline metadata attached to every upstream record.

    The SPEC types ``processed_at`` as datetime but does not pin a
    format string. keeping it as ``str`` for resilience.

    Attributes:
        source_system: Name of the system that produced the record
            (typically the same value as the entity's ``source_type``).
        source_file: Name of the upstream JSONL file the record was
            read from.
        processed_at: Timestamp at which the upstream pipeline emitted
            the record. Kept as ``str`` for format-flexibility.
    """

    source_system: str = Field(
        ...,
        description="Name of the upstream source system.",
        examples=["opera", "nehops"],
    )
    source_file: str = Field(
        ...,
        description="Name of the upstream JSONL file.",
        examples=["customer_profile_20250101.jsonl"],
    )
    processed_at: str = Field(
        ...,
        description="Upstream emission timestamp. Stored as str (format lenient).",
        examples=["2025-01-01 09:00:00"],
    )


class Email(BaseModel):
    """One email entry in a customer's ``emails`` array.

    Attributes:
        is_primary: Whether this address is the customer's primary
            contact email.
        email: The address itself, validated against RFC 5322.
    """

    is_primary: bool = Field(
        ...,
        description="Whether this is the customer's primary email.",
        examples=[True, False],
    )
    email: EmailStr = Field(
        ...,
        description="RFC 5322-valid email address.",
        examples=["yamada.taro001@example.com"],
    )


class Phone(BaseModel):
    """One phone number with E.164-normalized country code.

    Attributes:
        is_primary: Whether this phone is the customer's primary
            contact number.
        category: Either ``home`` or ``mobile`` (enum).
        phone_number: Subscriber number, without country code or
            leading zero. Kept as ``str`` to preserve any leading
            digits that would be lost as an integer.
        country_code: E.164 prefix including the ``+`` sign, normalized
            at ingest. Validated to start with ``+`` and contain 1 to
            15 digits with no leading zero.
    """

    is_primary: bool = Field(
        ...,
        description="Whether this is the customer's primary phone.",
        examples=[True, False],
    )
    category: PhoneCategory = Field(
        ...,
        description="Phone usage category.",
        examples=["home", "mobile"],
    )
    phone_number: str = Field(
        ...,
        description="Subscriber number; kept as str to preserve leading digits.",
        examples=["9012345678"],
    )
    country_code: str = Field(
        ...,
        description="E.164 country code with leading '+'.",
        examples=["+81", "+1", "+886"],
    )

    @field_validator("country_code")
    @classmethod
    def _validate_e164(cls, v: str) -> str:
        """Reject any ``country_code`` not in E.164 format.

        Args:
            v: Raw ``country_code`` value from the upstream JSONL.

        Returns:
            The value unchanged once its shape is validated.

        Raises:
            ValueError: If ``v`` does not match E.164 (``+`` followed
                by 1-15 digits, first digit non-zero).
        """
        if not _E164_RE.fullmatch(v):
            raise ValueError(
                f"country_code '{v}' must be in E.164 format "
                "(starts with '+', then 1-15 digits, no leading zero)"
            )
        return v


class Address(BaseModel):
    """One postal address.

    SPEC explicitly calls out only ``id`` as optional.

    Following the same convention used for ``Phone`` and
    ``EtlMetadata`` (fields listed in the Structure are required
    unless called out otherwise), every other address field is
    required. Partial addresses (e.g. only ``postal_code`` filled) are
    therefore excluded by validation, with the missing field included
    in the exclusion's error trace.

    Attributes:
        is_primary: Whether this is the customer's primary address.
        postal_code: Postal / ZIP code.
        prefecture_or_state: Prefecture (Japan) or state-equivalent.
        city: City name.
        street_address: Street-level address (numbered street).
        building_name_and_number: Building name and unit number.
        full_address: Single-string representation of the full
            address, typically built upstream by concatenation.
        id: Optional identifier. Required when updating an existing address.
    """

    is_primary: bool = Field(
        ...,
        description="Whether this is the customer's primary address.",
        examples=[True, False],
    )
    postal_code: str = Field(
        ...,
        description="Postal / ZIP code.",
        examples=["150-0043"],
    )
    prefecture_or_state: str = Field(
        ...,
        description="Prefecture (Japan) or state-equivalent.",
        examples=["東京都"],
    )
    city: str = Field(
        ...,
        description="City name.",
        examples=["渋谷区"],
    )
    street_address: str = Field(
        ...,
        description="Street-level address.",
        examples=["道玄坂1-2-3"],
    )
    building_name_and_number: str = Field(
        ...,
        description="Building name and unit number.",
        examples=["渋谷マークシティ"],
    )
    full_address: str = Field(
        ...,
        description="Single-string representation of the full address.",
        examples=["東京都渋谷区道玄坂1-2-3 渋谷マークシティ"],
    )

    # ``id`` Placed last for readability.
    id: Optional[int] = Field(
        default=None,
        description=(
            "Id that might be absent at creation, would be populated by Tripla."
            "required on subsequent updates."
        ),
        examples=[1001, 1002],
    )


# ===========================================================================
# Top-level entities — CustomerProfile and Membership.
# ===========================================================================


class CustomerProfile(BaseModel):
    """Master record for one customer.

    Identified externally by the natural key
    ``(source_type, source_id)``. Stateful: represents the current
    consolidated view of a customer profile, including their primary
    contact channels and addresses.

    Note:
        ``created_at`` here is a DATETIME (YYYY-MM-DD HH:mm:ss), unlike
        ``Membership.created_at`` which is a DATE. The two validators
        are deliberately kept separate so an upstream typo on one
        entity does not silently pass the other.

    Note:
        Cross-customer email uniqueness (the requirement *"Each
        email address must be unique across all customers"*) is NOT
        checked here — it requires scanning all current customers and
        lives in ``prepare_sync.py``.

    Attributes:
        source_type: Source system name; composes the natural key with
            ``source_id``.
        source_id: Source-system identifier of the customer.
        guest_type: Either ``member`` or ``non_member``. A ``member``
            requires at least one ``active`` Membership to be
            sync-eligible (see :func:`check_sync_eligibility`).
        last_name: Last name in native script (Kanji, English,
            Chinese, etc.).
        first_name: First name in native script.
        etl_metadata: Pipeline-side metadata attached at ingest.
        last_name_kana: Optional last name in full-width Hiragana,
            used for phonetic matching.
        first_name_kana: Optional first name in full-width Hiragana.
        birthday: Optional date of birth, YYYY-MM-DD.
        emails: Optional list of email entries. Intra-record uniqueness
            is enforced (case-insensitive).
        phones: Optional list of phone entries.
        addresses: Optional list of postal addresses.
        tags: Optional list of free-form segmentation tags.
        created_at: Optional creation timestamp,
            YYYY-MM-DD HH:mm:ss (datetime).
    """

    # ---- Required ----

    source_type: str = Field(
        ...,
        description="Source system name; composes the natural key with source_id.",
        examples=["opera", "nehops", "bv_manager"],
    )
    source_id: str = Field(
        ...,
        description="Source-system identifier of the customer.",
        examples=["10000001", "000051"],
    )
    guest_type: GuestType = Field(
        ...,
        description="`member` (needs >= 1 active Membership) or `non_member`.",
        examples=["member", "non_member"],
    )
    last_name: str = Field(
        ...,
        description="Last name in native script (Kanji, English, Chinese, ...).",
        examples=["山田"],
    )
    first_name: str = Field(
        ...,
        description="First name in native script.",
        examples=["太郎"],
    )
    etl_metadata: EtlMetadata = Field(
        ...,
        description="Pipeline-side metadata attached at ingest.",
    )

    # ---- Optional ----

    last_name_kana: Optional[str] = Field(
        default=None,
        description="Last name in full-width Hiragana, for phonetic matching.",
        examples=["やまだ"],
    )
    first_name_kana: Optional[str] = Field(
        default=None,
        description="First name in full-width Hiragana.",
        examples=["たろう"],
    )
    birthday: Optional[str] = Field(
        default=None,
        description="Date of birth in YYYY-MM-DD format.",
        examples=["1980-05-15"],
    )
    emails: Optional[list[Email]] = Field(
        default=None,
        description=(
            "Email entries. Intra-record uniqueness enforced here; "
            "cross-customer uniqueness enforced in prepare_sync.py."
        ),
    )
    phones: Optional[list[Phone]] = Field(
        default=None,
        description="Phone entries.",
    )
    addresses: Optional[list[Address]] = Field(
        default=None,
        description="Postal addresses.",
    )
    tags: Optional[list[str]] = Field(
        default=None,
        description="Free-form segmentation tags.",
        examples=[["FrequentGuest"]],
    )
    created_at: Optional[str] = Field(
        default=None,
        description="Creation timestamp in YYYY-MM-DD HH:mm:ss format.",
        examples=["2024-08-14 15:19:39"],
    )

    # -----------------------------------------------------------------
    # Field validators
    # -----------------------------------------------------------------

    @field_validator("last_name_kana", "first_name_kana")
    @classmethod
    def _validate_hiragana(cls, v: Optional[str]) -> Optional[str]:
        """Reject any character outside the full-width Hiragana range.

        Args:
            v: Raw kana value (``last_name_kana`` or ``first_name_kana``).

        Returns:
            The value unchanged once validated; ``None`` passes through.

        Raises:
            ValueError: If ``v`` contains any character outside
                U+3041-U+3096 or U+309D-U+309E (notably Katakana,
                Latin, or the prolonged sound mark ``ー``).
        """
        if v is None:
            return v
        if not _HIRAGANA_RE.fullmatch(v):
            raise ValueError(
                f"'{v}' must contain full-width Hiragana characters only"
            )
        return v

    @field_validator("birthday")
    @classmethod
    def _validate_birthday(cls, v: Optional[str]) -> Optional[str]:
        """Enforce strict YYYY-MM-DD shape AND calendar validity.

        Args:
            v: Raw birthday value.

        Returns:
            The value unchanged once validated; ``None`` passes through.

        Raises:
            ValueError: If ``v`` does not match YYYY-MM-DD, or is not
                a real calendar date (e.g. ``1980-02-30``).
        """
        if v is None:
            return v
        if not _DATE_RE.fullmatch(v):
            raise ValueError(f"birthday '{v}' must match YYYY-MM-DD")
        try:
            datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            raise ValueError(f"birthday '{v}' is not a valid calendar date")
        return v

    @field_validator("created_at")
    @classmethod
    def _validate_created_at(cls, v: Optional[str]) -> Optional[str]:
        """Enforce strict YYYY-MM-DD HH:mm:ss shape AND calendar validity.

        Distinct from :meth:`Membership._validate_created_at_date_only`
        which expects date-only.

        Args:
            v: Raw ``created_at`` value.

        Returns:
            The value unchanged once validated; ``None`` passes through.

        Raises:
            ValueError: If ``v`` does not match the datetime shape or
                is not a valid calendar datetime.
        """
        if v is None:
            return v
        if not _DATETIME_RE.fullmatch(v):
            raise ValueError(f"created_at '{v}' must match YYYY-MM-DD HH:mm:ss")
        try:
            datetime.strptime(v, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            raise ValueError(f"created_at '{v}' is not a valid datetime")
        return v

    @model_validator(mode="after")
    def _no_duplicate_emails_within_record(self) -> "CustomerProfile":
        """Reject any record where two emails are equal case-insensitively.

        SPEC: *"Duplicate email addresses within the same record are
        not permitted."* This is a cross-field rule (inspects the whole
        ``emails`` list) so it lives in a ``model_validator`` rather
        than a per-field one. Comparison is case-insensitive: RFC 5322
        makes the local part theoretically case-sensitive but mailbox
        practice does not.

        Returns:
            The model instance unchanged once validated.

        Raises:
            ValueError: If two or more emails compare equal after
                lower-casing.
        """
        if self.emails:
            seen: set[str] = set()
            for entry in self.emails:
                key = entry.email.lower()
                if key in seen:
                    raise ValueError(
                        f"duplicate email '{entry.email}' within the same record"
                    )
                seen.add(key)
        return self
    
    @model_validator(mode="after")
    def _at_most_one_primary_per_contact_list(self) -> "CustomerProfile":
        """
        Enforce the 'at most one primary contact' invariant across emails,
        phones, and addresses.

        Each of these lists represents a heterogeneous set of contact methods
        where exactly one may be marked as primary. Zero primaries is permitted
        (the list may exist with no designated primary entry); two or more
        is a contract violation that could be silently mishandled downstream.

        The check is in 'after' mode because it depends on each individual 
        contact item being already validated and parsed into it's typed model
        (Email, Phone, Address) - accessing .is_primary wouldn't be safe on 
        a raw dict otherwise.

        Returns:
            The model instance unchanged once validated.

        Raises:
            ValueError: If any of the contact lists contains more than one item
            with is_primary=True. The error names the offending list so the 
            rejection audit can pinpoint the cause.
        """

        # The lists that carry an is_primary boolean per item
        _CONTACT_LIST_FIELDS = ("emails", "phones", "addresses")

        for field_name in _CONTACT_LIST_FIELDS:
            # getattr handles the case where the field is Optional and not populated
            items = getattr(self, field_name, None)

            # None or empty list: no violation, skip
            if not items:
                continue

            # Count is_primary=True items
            primary_count = sum(1 for item in items if item.is_primary)

            # The invariant: at most one primary per list
            if primary_count > 1:
                raise ValueError(
                    f"multiple is_primary=True entries detected in '{field_name}' "
                    f"(found {primary_count}, expected at most 1)"
                )
        
        return self



class Membership(BaseModel):
    """A loyalty-program membership belonging to one customer.

    A single customer (identified by ``source_type`` + ``source_id``)
    can hold multiple memberships in different programs. The natural
    key of a Membership row is ``membership_id`` alone (globally unique
    in upstream data); the foreign key to CustomerProfile is the pair
    ``(source_type, source_id)``.

    Note:
        ``created_at`` is a DATE (YYYY-MM-DD), unlike
        ``CustomerProfile.created_at`` which is a DATETIME. The two
        validators are kept separate so an upstream typo on one entity
        does not silently pass the other.

    Attributes:
        source_type: Source system name; composes the foreign key to
            CustomerProfile together with ``source_id``.
        source_id: Source-system identifier of the customer.
        program_id: Unique integer identifier of the loyalty program.
        program_name: Human-readable name of the loyalty program.
        membership_id: Identifier of the member within this program.
        rank_name: Member rank within the program (e.g. ``Gold``).
            SPEC types this as a string while the reference output
            structure shows an integer ``rank_id``; see SOLUTION.md /
            Assumptions.
        created_at: Enrollment date, YYYY-MM-DD (no time component).
        status: ``active`` or ``inactive``. Only ``active`` makes the
            owning customer sync-eligible.
        etl_metadata: Pipeline-side metadata attached at ingest time.
    """

    source_type: str = Field(
        ...,
        description="Source system name; composes the FK with source_id.",
        examples=["opera", "nehops", "bv_manager"],
    )
    source_id: str = Field(
        ...,
        description="Source-system identifier of the customer.",
        examples=["10000001"],
    )
    program_id: int = Field(
        ...,
        description="Unique integer identifier of the loyalty program.",
        examples=[2, 145],
    )
    program_name: str = Field(
        ...,
        description="Human-readable name of the loyalty program.",
        examples=["Star Rewards", "Best Loyalty"],
    )
    membership_id: str = Field(
        ...,
        description="Identifier of the member within this program.",
        examples=["MBR00000001"],
    )
    rank_name: str = Field(
        ...,
        description=(
            "Member rank within the program. SPEC says string; "
            "reference output shows integer rank_id."
        ),
        examples=["Platinum", "Gold", "Silver", "Bronze", "Diamond"],
    )
    created_at: str = Field(
        ...,
        description="Enrollment date, YYYY-MM-DD (no time component).",
        examples=["2022-10-01"],
    )
    status: MembershipStatus = Field(
        ...,
        description="Only `active` makes the owning customer sync-eligible.",
        examples=["active", "inactive"],
    )
    etl_metadata: EtlMetadata = Field(
        ...,
        description="Pipeline-side metadata attached at ingest time.",
    )

    @field_validator("created_at")
    @classmethod
    def _validate_created_at_date_only(cls, v: str) -> str:
        """Reject any ``created_at`` that is not strictly YYYY-MM-DD.

        Distinct from :meth:`CustomerProfile._validate_created_at`
        which expects a datetime. An upstream typo that puts a time
        on a Membership date must fail loudly here.

        Args:
            v: Raw ``created_at`` value.

        Returns:
            The value unchanged once shape and calendar validity are
            confirmed.

        Raises:
            ValueError: If ``v`` doesn't match YYYY-MM-DD or is not a
                valid calendar date (e.g. ``2024-02-30``).
        """
        if not _DATE_RE.fullmatch(v):
            raise ValueError(
                f"created_at '{v}' must match YYYY-MM-DD (date only, no time)"
            )
        try:
            datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            raise ValueError(f"created_at '{v}' is not a valid calendar date")
        return v


# ===========================================================================
# ValidationResult — the auditable outcome of one validation call.
# ===========================================================================


@dataclass
class ValidationResult:
    """Outcome of validating a single record.

    This dataclass is the audit channel of the validation layer. Every
    excluded record carries its identifier (``record_ref``) and the
    precise list of violated rules (``errors``), so a downstream
    auditor can answer the evaluation criterion *"why was this row
    excluded?"*.

    Attributes:
        is_valid: Whether the record passes all validation rules.
        errors: Human-readable error messages, one per violated rule.
            Each message starts with the field path (e.g.
            ``emails.0.email``) so the failing location is explicit.
        record_ref: Minimal identifier ``{source_type, source_id}`` so
            the excluded record can be traced back to its line in the
            upstream JSONL. ``None`` values mean the upstream payload
            was missing those identifiers — itself an informative
            signal.
    """

    is_valid: bool
    errors: list[str] = field(default_factory=list)
    record_ref: Optional[dict] = None


# ===========================================================================
# Private helpers — implementation details of validate_customer / _membership.
# ===========================================================================


def _record_ref(record: dict) -> dict:
    """Extract the minimal identifier from a raw upstream dict.

    Uses ``.get()`` so a malformed record (missing ``source_id``,
    missing ``source_type``) still yields a ref instead of crashing.
    The ``None`` values in the resulting dict are themselves
    informative — they tell the auditor that the upstream payload was
    incomplete at the identifier level.

    Args:
        record: Raw record dict as read from the upstream JSONL.

    Returns:
        Dict with keys ``source_type`` and ``source_id``. Values may
        be ``None`` if absent from the input.
    """
    return {
        "source_type": record.get("source_type"),
        "source_id": record.get("source_id"),
    }


def _format_error(err: dict) -> str:
    """Render one Pydantic v2 error dict as a single human-readable line.

    Pydantic v2's :meth:`ValidationError.errors` yields dicts shaped
    like::

        {"type": "missing", "loc": ("emails", 0, "email"),
         "msg": "Field required", ...}

    We turn that into a dotted-path representation so the failing
    location is explicit, e.g. ``"emails.0.email: Field required"``.

    Args:
        err: One element from a :meth:`ValidationError.errors` list.

    Returns:
        A single-line string ``"<path>: <message>"`` or just
        ``"<message>"`` if no location is available.
    """
    loc = ".".join(str(p) for p in err.get("loc", ()))
    msg = err.get("msg", "validation error")
    return f"{loc}: {msg}" if loc else msg


# ===========================================================================
# Public API — record-level validators.
# ===========================================================================


def validate_customer(
    record: dict,
) -> tuple[Optional[CustomerProfile], ValidationResult]:
    """Validate one upstream CustomerProfile dict.

    Never raises. Wraps Pydantic's :class:`ValidationError` into a
    :class:`ValidationResult` so the caller can decide how to surface
    exclusions (log, count, sample, ...) without try/except.

    Args:
        record: Raw record dict as read from the upstream JSONL.

    Returns:
        A tuple ``(customer, result)``:

        * ``(CustomerProfile, ValidationResult(is_valid=True))`` if
            every rule passes.
        * ``(None, ValidationResult(is_valid=False, errors=[...]))``
            otherwise, with one message per violated rule.
    """
    ref = _record_ref(record)
    try:
        customer = CustomerProfile.model_validate(record)
        return customer, ValidationResult(is_valid=True, record_ref=ref)
    except ValidationError as exc:
        errors = [_format_error(e) for e in exc.errors()]
        return None, ValidationResult(is_valid=False, errors=errors, record_ref=ref)


def validate_membership(
    record: dict,
) -> tuple[Optional[Membership], ValidationResult]:
    """Validate one upstream Membership dict.

    Mirrors :func:`validate_customer`.

    Args:
        record: Raw record dict as read from the upstream JSONL.

    Returns:
        A tuple ``(membership, result)`` shaped like the
        :func:`validate_customer` return value.
    """
    ref = _record_ref(record)
    try:
        membership = Membership.model_validate(record)
        return membership, ValidationResult(is_valid=True, record_ref=ref)
    except ValidationError as exc:
        errors = [_format_error(e) for e in exc.errors()]
        return None, ValidationResult(is_valid=False, errors=errors, record_ref=ref)


# ===========================================================================
# Public API — sync-eligibility business rule.
# ===========================================================================


def check_sync_eligibility(
    customer: CustomerProfile,
    memberships: list[Membership],
) -> tuple[bool, str]:
    """Decide whether an (already-validated) customer is sync-eligible.

    This implements the *customer-level* eligibility rule:

    * ``non_member``                            -> always eligible
    * ``member`` with >= 1 active membership    -> eligible
    * ``member`` with only inactive memberships -> excluded
    * ``member`` with no membership at all      -> excluded

    The complementary *row-level* rule from the SPEC's Membership.status
    description (*"Records with status='inactive' must be excluded"*) is
    a filtering concern applied later, in ``prepare_sync.py``, at the
    moment the nested memberships array is assembled for the output.
    The two rules compose: for a sync-eligible member, only their
    active memberships appear in the emitted output.

    Note:
        ``non_member`` customers are returned as eligible regardless
        of the memberships passed. Per SOLUTION.md / Assumptions, the
        ``guest_type`` is treated as authoritative for these
        customers; any stale memberships in the upstream data are
        ignored at this layer and filtered out at output time.

    Args:
        customer: A :class:`CustomerProfile` that already passed
            :func:`validate_customer`.
        memberships: All :class:`Membership` records linked to this
            customer via ``(source_type, source_id)``. Must already be
            validated; the caller owns the join.

    Returns:
        A tuple ``(is_eligible, reason)``:

        * ``(True, "")`` if the customer is sync-eligible.
        * ``(False, "<reason>")`` otherwise. ``reason`` is
            human-readable and contains enough context (counts, status)
            to be logged as-is.
    """
    # non_members bypass the membership requirement entirely.
    if customer.guest_type == GuestType.non_member:
        return True, ""

    # For members, at least one membership must be in ``active`` status.
    active = [m for m in memberships if m.status == MembershipStatus.active]
    if not active:
        reason = (
            f"member customer requires at least one active membership "
            f"(found {len(memberships)} membership(s), 0 active)"
        )
        logger.debug(
            "sync_eligibility=False source_type=%s source_id=%s reason=%s",
            customer.source_type,
            customer.source_id,
            reason,
        )
        return False, reason

    return True, ""