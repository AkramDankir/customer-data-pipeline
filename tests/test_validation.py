"""
TDD test suite for src/validation.py.

Coverage strategy
-----------------
Each test pins ONE rule from the SPEC or one piece of business logic.
The suite intentionally avoids re-testing Pydantic's own machinery
(e.g. that EmailStr catches "not-an-email") and focuses on the rules
WE add.

Organization
------------
* TestCustomerValidation    — record-level rules for CustomerProfile
* TestMembershipValidation  — record-level rules for Membership
* TestValidationResult      — the structure used to log exclusions
* TestSyncEligibility       — the business rule that gates the output
"""

from pydantic import ValidationError
import pytest

# NOTE :
# These imports MUST work even before validation.py is implemented.
# A skeleton validation.py is shiped alongside the tests.
from src.validation import (
    CustomerProfile,
    Membership,
    ValidationResult,
    validate_customer,
    validate_membership,
    check_sync_eligibility,
)


# ===========================================================================
# CustomerProfile
# ===========================================================================

class TestCustomerValidation:
    """Record-level validation rules for CustomerProfile."""

    def test_happy_path_passes(self, valid_customer_profile_dict):
        """A fully-populated, SPEC-compliant dict yields a valid customer."""
        customer, result = validate_customer(valid_customer_profile_dict)
        assert result.is_valid, f"Expected valid, got errors: {result.errors}"
        assert customer is not None
        assert customer.source_id == "12345"

    @pytest.mark.parametrize(
        "missing_field",
        [
            "source_type", "source_id", "guest_type",
            "last_name", "first_name", "etl_metadata",
        ],
    )
    def test_missing_required_field_fails(self, valid_customer_profile_dict, missing_field):
        """Each Required field must trigger a validation error if absent."""
        bad = {**valid_customer_profile_dict}
        del bad[missing_field]
        customer, result = validate_customer(bad)
        assert not result.is_valid
        assert customer is None
        # The error message MUST mention the missing field so the reviewer
        # can tell which rule was violated. This is so we'd know
        #  WHY a given row was excluded".
        assert any(missing_field in err for err in result.errors)

    def test_invalid_guest_type_fails(self, valid_customer_profile_dict):
        """guest_type is an enum: one of {member, non_member}."""
        bad = {**valid_customer_profile_dict, "guest_type": "vip_member"}
        _, result = validate_customer(bad)
        assert not result.is_valid

    @pytest.mark.parametrize(
        "bad_kana",
        [
            "ヤマダ",        # katakana — wrong script
            "Yamada",       # latin — wrong script
            "山田",          # kanji — wrong script (kana fields are phonetic)
        ],
    )
    def test_non_hiragana_kana_fails(self, valid_customer_profile_dict, bad_kana):
        """last_name_kana / first_name_kana are full-width Hiragana only."""
        bad = {**valid_customer_profile_dict, "last_name_kana": bad_kana}
        _, result = validate_customer(bad)
        assert not result.is_valid

    def test_invalid_birthday_format_fails(self, valid_customer_profile_dict):
        """birthday is strictly YYYY-MM-DD (no time component)."""
        bad = {**valid_customer_profile_dict, "birthday": "1975/04/12"}
        _, result = validate_customer(bad)
        assert not result.is_valid

    def test_invalid_created_at_format_fails(self, valid_customer_profile_dict):
        """customer.created_at is YYYY-MM-DD HH:mm:ss (datetime)."""
        bad = {**valid_customer_profile_dict, "created_at": "2024-08-14"}  # date only — wrong
        _, result = validate_customer(bad)
        assert not result.is_valid

    def test_invalid_email_format_fails(self, valid_customer_profile_dict):
        """each email must be a valid email format (RFC 5322 via EmailStr)."""
        bad = {
            **valid_customer_profile_dict,
            "emails": [{"is_primary": True, "email": "not-an-email"}],
        }
        _, result = validate_customer(bad)
        assert not result.is_valid

    def test_intra_record_duplicate_emails_fails(self, valid_customer_profile_dict):
        """Duplicate email addresses within the same record are not permitted."""
        bad = {
            **valid_customer_profile_dict,
            "emails": [
                {"is_primary": True, "email": "dup@example.com"},
                {"is_primary": False, "email": "dup@example.com"},
            ],
        }
        _, result = validate_customer(bad)
        assert not result.is_valid

    def test_invalid_phone_country_code_fails(self, valid_customer_profile_dict):
        """country_code must be normalized to E.164 (starts with '+', digits only)."""
        bad = {
            **valid_customer_profile_dict,
            "phones": [
                {
                    "is_primary": True,
                    "category": "home",
                    "phone_number": "9012345678",
                    "country_code": "81",   # missing the '+'
                }
            ],
        }
        _, result = validate_customer(bad)
        assert not result.is_valid

    def test_invalid_phone_category_fails(self, valid_customer_profile_dict):
        """category must be one of {home, mobile}."""
        bad = {
            **valid_customer_profile_dict,
            "phones": [
                {
                    "is_primary": True,
                    "category": "work",     # not in enum
                    "phone_number": "9012345678",
                    "country_code": "+81",
                }
            ],
        }
        _, result = validate_customer(bad)
        assert not result.is_valid

    def test_address_id_can_be_omitted(self, valid_customer_profile_dict):
        """SPEC: 'id field can be ignored when adding a new address'.

        The baseline fixture intentionally omits `id`. Confirming the
        happy path remains valid documents this exemption explicitly.
        """
        _, result = validate_customer(valid_customer_profile_dict)
        assert result.is_valid

    @pytest.mark.parametrize(
        "missing_field",
        [
            "is_primary",
            "postal_code",
            "prefecture_or_state",
            "city",
            "street_address",
            "building_name_and_number",
            "full_address",
        ],
    )
    def test_address_missing_required_field_fails(
        self, valid_customer_profile_dict, missing_field
    ):
        """All address fields except `id` are required per the SPEC's
        Structure description (same convention as phones / etl_metadata).
        """
        # Build a malformed address by deleting one required field.
        broken_address = {**valid_customer_profile_dict["addresses"][0]}
        del broken_address[missing_field]
        bad = {**valid_customer_profile_dict, "addresses": [broken_address]}

        _, result = validate_customer(bad)
        assert not result.is_valid
        # The error must mention the missing field so the auditor can
        # see which constraint failed.
        assert any(missing_field in err for err in result.errors)


# ===========================================================================
# Membership
# ===========================================================================

class TestMembershipValidation:
    """Record-level validation rules for Membership. All fields are required."""

    def test_happy_path_passes(self, valid_membership_dict):
        membership, result = validate_membership(valid_membership_dict)
        assert result.is_valid, f"Expected valid, got errors: {result.errors}"
        assert membership is not None

    @pytest.mark.parametrize(
        "missing_field",
        [
            "source_type", "source_id", "program_id", "program_name",
            "membership_id", "rank_name", "created_at", "status", "etl_metadata",
        ],
    )
    def test_missing_required_field_fails(self, valid_membership_dict, missing_field):
        """All Membership fields are required."""
        bad = {**valid_membership_dict}
        del bad[missing_field]
        _, result = validate_membership(bad)
        assert not result.is_valid
        assert any(missing_field in err for err in result.errors)

    def test_invalid_status_fails(self, valid_membership_dict):
        """status enum is {active, inactive} only."""
        bad = {**valid_membership_dict, "status": "pending"}
        _, result = validate_membership(bad)
        assert not result.is_valid

    def test_membership_created_at_must_be_date_only(self, valid_membership_dict):
        """Membership.created_at is YYYY-MM-DD Date(NOT datetime)."""
        bad = {**valid_membership_dict, "created_at": "2021-08-10 00:00:00"}
        _, result = validate_membership(bad)
        assert not result.is_valid


# ===========================================================================
# ValidationResult — Row exclusion tracability
# ===========================================================================

class TestValidationResult:
    """The ValidationResult contract is critical for auditability."""

    def test_valid_result_has_no_errors(self, valid_customer_profile_dict):
        _, result = validate_customer(valid_customer_profile_dict)
        assert result.is_valid is True
        assert result.errors == []

    def test_invalid_result_carries_record_ref(self, valid_customer_profile_dict):
        """An exclusion must point back to WHICH record it concerns.

        Without (source_type, source_id), a downstream auditor cannot
        tell which row from the upstream file was excluded.
        """
        bad = {**valid_customer_profile_dict, "guest_type": "invalid"}
        _, result = validate_customer(bad)
        assert result.is_valid is False
        assert result.record_ref is not None
        assert result.record_ref.get("source_type") == "opera"
        assert result.record_ref.get("source_id") == "12345"

    def test_invalid_result_carries_at_least_one_error_message(self, valid_customer_profile_dict):
        bad = {**valid_customer_profile_dict, "guest_type": "invalid"}
        _, result = validate_customer(bad)
        assert len(result.errors) >= 1


# ===========================================================================
# Sync eligibility — Sync-readiness against business rules before output.
# ===========================================================================

class TestSyncEligibility:
    """
    Cases :

    * non_member valid                            → eligible
    * member with >= 1 active membership          → eligible
    * member with only inactive memberships       → excluded
    * member with NO membership at all            → excluded
    """

    def _validated(self, factory, dct):
        """Helper: validate a dict and assert it passed."""
        obj, result = factory(dct)
        assert result.is_valid, f"fixture should be valid, got: {result.errors}"
        return obj

    def test_non_member_is_eligible_without_memberships(self, valid_customer_profile_dict):
        non_member_dict = {**valid_customer_profile_dict, "guest_type": "non_member"}
        customer = self._validated(validate_customer, non_member_dict)
        eligible, _ = check_sync_eligibility(customer, memberships=[])
        assert eligible is True

    def test_member_with_active_membership_is_eligible(
        self, valid_customer_profile_dict, valid_membership_dict
    ):
        customer = self._validated(validate_customer, valid_customer_profile_dict)
        membership = self._validated(validate_membership, valid_membership_dict)
        eligible, _ = check_sync_eligibility(customer, memberships=[membership])
        assert eligible is True

    def test_member_with_only_inactive_memberships_is_excluded(
        self, valid_customer_profile_dict, valid_membership_dict
    ):
        customer = self._validated(validate_customer, valid_customer_profile_dict)
        inactive = self._validated(
            validate_membership,
            {**valid_membership_dict, "status": "inactive"},
        )
        eligible, reason = check_sync_eligibility(customer, memberships=[inactive])
        assert eligible is False
        # The reason string must clarify why non-eligible for traceability 
        assert "active" in reason.lower() or "membership" in reason.lower()

    def test_member_without_any_membership_is_excluded(self, valid_customer_profile_dict):
        customer = self._validated(validate_customer, valid_customer_profile_dict)
        eligible, reason = check_sync_eligibility(customer, memberships=[])
        assert eligible is False
        assert reason  # non-empty reason string
    
    def test_non_member_remains_eligible_regardless_of_memberships(
        self, valid_customer_profile_dict, valid_membership_dict
    ):
        """A non_member customer is eligible whether or not they happen
        to have membership rows in the upstream data.

        Any stale memberships present in upstream are ignored at 
        the eligibility level and filtered out at output time in prepare_sync.py.

        This test pins the contract so a future "improvement" cannot
        silently exclude a non_member because they happen to have
        only inactive (or zero active) memberships in upstream.
        """
        non_member_dict = {**valid_customer_profile_dict, "guest_type": "non_member"}
        customer = self._validated(validate_customer, non_member_dict)

        active = self._validated(validate_membership, valid_membership_dict)
        inactive = self._validated(
            validate_membership,
            {**valid_membership_dict, "status": "inactive"},
        )

        # Three configurations, all must yield eligible=True for non_member.
        for memberships in ([], [active], [inactive], [active, inactive]):
            eligible, reason = check_sync_eligibility(customer, memberships)
            assert eligible is True, (
                f"non_member must be eligible for memberships={memberships}, "
                f"got reason={reason!r}"
            )
    

class TestAtMostOnePrimaryContactInvariant:
    """
    Verify the 'at most one is_primary=True' invariant across the three
    contact lists on CustomerProfile: emails, phones, addresses.

    Each test exercises one of the six edge cases identified during design:
      - empty / None lists are valid
      - zero primaries valid
      - exactly one primary valid (happy path)
      - two primaries invalid
      - mixed valid + invalid coexistence within the same record
    """

    # A minimal base payload to keep tests focused — only fields under
    # test vary across cases; everything else stays constant. This is
    # the 'object mother' pattern adapted for Pydantic.
    @pytest.fixture
    def base_customer_payload(self) -> dict:
        return {
            "source_type": "opera",
            "source_id": "TEST001",
            "guest_type": "member",
            "last_name": "山田",
            "first_name": "太郎",
            "last_name_kana": "やまだ",
            "first_name_kana": "たろう",
            "etl_metadata": {
                "source_system": "opera",
                "source_file": "test.jsonl",
                "processed_at": "2025-01-01 09:00:00",
            },
        }

    def test_empty_emails_list_is_valid(self, valid_customer_profile_dict):
        """Empty list: the invariant is vacuously satisfied (no primaries)."""
        payload = {**valid_customer_profile_dict, "emails": []}
        # If validation succeeds, the test passes — no assertion needed
        # beyond construction not raising.
        CustomerProfile.model_validate(payload)

    def test_none_emails_is_valid(self, valid_customer_profile_dict):
        """None: Optional[list] unset, no primaries to count."""
        # emails is intentionally absent from the payload — Pydantic
        # treats this as the field's default (None for Optional).
        CustomerProfile.model_validate(valid_customer_profile_dict)

    def test_one_primary_email_is_valid(self, valid_customer_profile_dict):
        """Happy path: exactly one is_primary=True."""
        payload = {
            **valid_customer_profile_dict,
            "emails": [
                {"is_primary": True, "email": "primary@x.jp"},
                {"is_primary": False, "email": "secondary@x.jp"},
            ],
        }
        CustomerProfile.model_validate(payload)

    def test_zero_primary_emails_is_valid(self, valid_customer_profile_dict):
        """Edge case: list exists, none marked primary. Permitted by design."""
        payload = {
            **valid_customer_profile_dict,
            "emails": [
                {"is_primary": False, "email": "a@x.jp"},
                {"is_primary": False, "email": "b@x.jp"},
            ],
        }
        CustomerProfile.model_validate(payload)

    def test_two_primary_emails_raises(self, valid_customer_profile_dict):
        """The bug being fixed: multiple is_primary=True must reject."""
        payload = {
            **valid_customer_profile_dict,
            "emails": [
                {"is_primary": True, "email": "a@x.jp"},
                {"is_primary": True, "email": "b@x.jp"},
            ],
        }
        # pytest.raises catches the Pydantic ValidationError that wraps
        # our ValueError. The 'match' kwarg asserts the error message
        # mentions the offending field — part of the audit contract.
        with pytest.raises(ValidationError, match="emails"):
            CustomerProfile.model_validate(payload)

    def test_two_primary_phones_raises(self, valid_customer_profile_dict):
        """Same invariant, different field — proves the validator is generic."""
        payload = {
            **valid_customer_profile_dict,
            "phones": [
                {"is_primary": True, "category": "home",
                 "phone_number": "1111111111", "country_code": "+81"},
                {"is_primary": True, "category": "mobile",
                 "phone_number": "2222222222", "country_code": "+81"},
            ],
        }
        with pytest.raises(ValidationError, match="phones"):
            CustomerProfile.model_validate(payload)

    def test_two_primary_addresses_raises(self, valid_customer_profile_dict):
        """Same invariant, third field — completes the generic coverage."""
        payload = {
            **valid_customer_profile_dict,
            "addresses": [
                {"is_primary": True, "postal_code": "100-0001",
                 "prefecture_or_state": "東京都", "city": "千代田区",
                 "street_address": "1-1-1", "building_name_and_number": "",
                 "full_address": "", "id": None},
                {"is_primary": True, "postal_code": "200-0002",
                 "prefecture_or_state": "東京都", "city": "中央区",
                 "street_address": "2-2-2", "building_name_and_number": "",
                 "full_address": "", "id": None},
            ],
        }
        with pytest.raises(ValidationError, match="addresses"):
            CustomerProfile.model_validate(payload)

    def test_mixed_lists_all_valid_passes(self, valid_customer_profile_dict):
        """One primary per list across all three lists — all valid simultaneously."""
        payload = {
            **valid_customer_profile_dict,
            "emails": [{"is_primary": True, "email": "a@x.jp"}],
            "phones": [{"is_primary": True, "category": "home",
                        "phone_number": "1111111111", "country_code": "+81"}],
            "addresses": [{"is_primary": True, "postal_code": "100-0001",
                           "prefecture_or_state": "東京都", "city": "千代田区",
                           "street_address": "1-1-1",
                           "building_name_and_number": "",
                           "full_address": "", "id": None}],
        }
        CustomerProfile.model_validate(payload)

    def test_one_list_violates_other_lists_valid_raises(self, valid_customer_profile_dict):
        """
        Mixed valid-invalid case: emails OK, phones violates.
        Tests that the violation is detected even when other lists are clean —
        validator doesn't short-circuit on the first valid list.
        """
        payload = {
            **valid_customer_profile_dict,
            "emails": [{"is_primary": True, "email": "a@x.jp"}],
            "phones": [
                {"is_primary": True, "category": "home",
                 "phone_number": "1111111111", "country_code": "+81"},
                {"is_primary": True, "category": "mobile",
                 "phone_number": "2222222222", "country_code": "+81"},
            ],
        }
        with pytest.raises(ValidationError, match="phones"):
            CustomerProfile.model_validate(payload)