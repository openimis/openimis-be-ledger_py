"""
OP-3364: the ledger signal handlers must never break the host transaction.

These tests drive the real host flows (claim processing, policy creation with
the legacy contribution rule) with the ledger installed. A missing journal
configuration, or any error raised while posting, must be surfaced as an
UnmappedFinancialEvent (FR-022) while the host claim, policy and invoice are
saved as if the ledger were not installed.
"""
import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase

from claim.models import Claim
from claim.services import processing_claim, validate_claim
from claim.test_helpers import (
    create_test_claim,
    create_test_claimitem,
    create_test_claimservice,
)
from core.test_helpers import create_test_interactive_user, create_test_officer
from insuree.test_helpers import create_test_insuree
from invoice.models import Invoice
from ledger.models import (
    Account,
    AccountingPeriod,
    JournalTypes,
    LedgerEntryMeta,
    LedgerJournal,
    UnmappedFinancialEvent,
)
from ledger.signals import resolve_mapping
from ledger.tests.producers import requires_claim_valuated, requires_invoice_issued
from medical.test_helpers import create_test_item, create_test_service
from policy.models import Policy
from policy.services import PolicyService
from policy.test_helpers import create_test_policy2
from product.test_helpers import create_test_product


def _ensure_journal_type(code, user):
    journal_type = JournalTypes.objects.filter(code=code).first()
    if journal_type:
        return journal_type
    journal_type = JournalTypes(
        id=uuid.uuid4(), code=code, type=f"Test {code}", alt_language=f"Test {code} alt"
    )
    journal_type.save(username=user.username)
    return journal_type


class UnconfiguredLedgerTest(TestCase):
    """No LedgerJournal is configured: the state of any fresh deployment."""

    @classmethod
    def setUpTestData(cls):
        cls.user = create_test_interactive_user(username="ledger_op3364")

    def setUp(self):
        super().setUp()
        # The journal types are seeded by migration 0011; journals themselves
        # are deployment configuration and do not exist on a fresh database.
        _ensure_journal_type("purchase", self.user)
        _ensure_journal_type("sales", self.user)
        self.assertFalse(LedgerJournal.objects.exists())

    def _create_checked_claim(self):
        insuree = create_test_insuree()
        product = create_test_product("LGUNC", custom_props={})
        create_test_policy2(product, insuree, link=True)
        service = create_test_service("V", custom_props={})
        item = create_test_item("D", custom_props={})
        claim = create_test_claim({"insuree_id": insuree.id})
        claim.health_facility.care_type = claim.health_facility.CARE_TYPE_BOTH
        claim.health_facility.save()
        create_test_claimservice(
            claim, custom_props={"service_id": service.id}, product=product
        )
        create_test_claimitem(
            claim, "D", custom_props={"item_id": item.id}, product=product
        )
        errors = validate_claim(claim, True)
        self.assertEqual(len(errors), 0)
        claim.refresh_from_db()
        claim.status = Claim.STATUS_CHECKED
        claim.save()
        return claim

    def test_resolve_mapping_without_journal_returns_none(self):
        self.assertIsNone(resolve_mapping("claim_valuated", {}))
        self.assertIsNone(resolve_mapping("invoice_issued", {}))
        self.assertIsNone(resolve_mapping("unknown_event", {}))

    @requires_claim_valuated
    def test_claim_valuation_succeeds_and_event_is_surfaced(self):
        claim = self._create_checked_claim()

        errors = processing_claim(claim, self.user, is_process=True)

        self.assertEqual(errors, [])
        claim.refresh_from_db()
        self.assertEqual(claim.status, Claim.STATUS_VALUATED)
        self.assertEqual(LedgerEntryMeta.objects.count(), 0)
        events = UnmappedFinancialEvent.objects.filter(event_type="claim_valuated")
        self.assertEqual(events.count(), 1)
        self.assertEqual(events.first().source_reference, str(claim.uuid))

    @requires_invoice_issued
    def test_policy_creation_succeeds_and_invoice_event_is_surfaced(self):
        insuree = create_test_insuree()
        product = create_test_product("LGPOL", custom_props={"lump_sum": 10_000})
        officer = create_test_officer(custom_props={"code": "LGOFF1"})
        today = date.today()
        data = {
            "enroll_date": today,
            "start_date": today,
            "expiry_date": today + timedelta(days=364),
            "value": Decimal("10000.00"),
            "product_id": product.id,
            "family_id": insuree.family.id,
            "officer_id": officer.id,
            "status": Policy.STATUS_IDLE,
            "stage": Policy.STAGE_NEW,
            "audit_user_id": self.user.id_for_audit,
        }

        policy = PolicyService(self.user).update_or_create(data, self.user)

        self.assertTrue(Policy.objects.filter(id=policy.id).exists())
        family_type = ContentType.objects.get_for_model(insuree.family)
        self.assertTrue(
            Invoice.objects.filter(
                subject_id=insuree.family.id, subject_type=family_type
            ).exists()
        )
        self.assertEqual(LedgerEntryMeta.objects.count(), 0)
        self.assertEqual(
            UnmappedFinancialEvent.objects.filter(event_type="invoice_issued").count(), 1
        )


@requires_claim_valuated
class LedgerPostingFailureTest(TestCase):
    """A journal is configured, but posting fails with a database error."""

    @classmethod
    def setUpTestData(cls):
        cls.user = create_test_interactive_user(username="ledger_op3364_post")
        credit = Account.objects.create(code="9364C", full_code="9364C", name="OP-3364 credit")
        debit = Account.objects.create(code="9364D", full_code="9364D", name="OP-3364 debit")
        journal = LedgerJournal(
            code="OP3364",
            name="OP-3364 claims",
            type=_ensure_journal_type("purchase", cls.user),
            default_credit_account_id=credit,
            default_debit_account_id=debit,
        )
        journal.save(username=cls.user.username)
        today = date.today()
        period = AccountingPeriod(
            name="OP-3364",
            code="OP3364",
            status=AccountingPeriod.STATUS_OPEN,
            start_date=today - timedelta(days=3650),
            end_date=today + timedelta(days=3650),
        )
        period.save(username=cls.user.username)

    _create_checked_claim = UnconfiguredLedgerTest._create_checked_claim

    @staticmethod
    def _failing_post(**kwargs):
        # A real database error: on PostgreSQL it aborts the current
        # transaction, so the host can only continue if the handler ran in
        # its own savepoint.
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1/0")

    def test_posting_error_does_not_break_claim_valuation(self):
        claim = self._create_checked_claim()

        with patch("ledger.signals.LedgerEntryService.post", side_effect=self._failing_post):
            errors = processing_claim(claim, self.user, is_process=True)

        self.assertEqual(errors, [])
        claim.refresh_from_db()
        self.assertEqual(claim.status, Claim.STATUS_VALUATED)
        self.assertEqual(LedgerEntryMeta.objects.count(), 0)
        event = UnmappedFinancialEvent.objects.get(event_type="claim_valuated")
        self.assertEqual(event.source_reference, str(claim.uuid))
        self.assertIn("division by zero", event.payload.get("error", ""))
