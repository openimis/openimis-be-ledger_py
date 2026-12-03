"""
The ledger posts the financial events sent by the producer modules.

These tests run the real host flows (claim processing, policy creation with the
legacy contribution rule, payroll payment) with journals configured, so they
fail if a producer stops sending its event or the ledger stops receiving it.
"""
import importlib.util
import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.test import TestCase

from claim.financial_events import claim_valuated
from claim.models import Claim
from claim.services import processing_claim, set_claim_processed_or_valuated
from core.test_helpers import create_test_interactive_user, create_test_officer
from insuree.test_helpers import create_test_insuree
from invoice.financial_events import invoice_issued, invoice_paid
from ledger.models import (
    Account,
    AccountingPeriod,
    DeploymentConfiguration,
    LedgerEntryMeta,
    LedgerJournal,
    UnmappedFinancialEvent,
)
from ledger.tests.test_unconfigured_ledger import UnconfiguredLedgerTest, _ensure_journal_type
from policy.models import Policy
from policy.services import PolicyService
from product.test_helpers import create_test_product

HAS_PAYROLL = importlib.util.find_spec("payroll") is not None


class _ConfiguredLedger(TestCase):
    """Purchase, sales and treasury journals and an open period around today."""

    @classmethod
    def setUpTestData(cls):
        cls.user = create_test_interactive_user(username="ledger_producer_events")
        credit = Account.objects.create(code="9365C", full_code="9365C", name="Events credit")
        debit = Account.objects.create(code="9365D", full_code="9365D", name="Events debit")
        for code in ("purchase", "sales", "treasury"):
            journal = LedgerJournal(
                code=f"EV{code[:4].upper()}",
                name=f"Events {code}",
                type=_ensure_journal_type(code, cls.user),
                default_credit_account_id=credit,
                default_debit_account_id=debit,
            )
            journal.save(username=cls.user.username)
        DeploymentConfiguration(
            currency_code="EUR",
            retained_earnings_account=credit,
        ).save(username=cls.user.username)
        today = date.today()
        AccountingPeriod(
            name="Events",
            code="EVENTS",
            status=AccountingPeriod.STATUS_OPEN,
            start_date=today - timedelta(days=3650),
            end_date=today + timedelta(days=3650),
        ).save(username=cls.user.username)

    _create_checked_claim = UnconfiguredLedgerTest._create_checked_claim

    def _create_policy(self, code):
        insuree = create_test_insuree()
        product = create_test_product(code, custom_props={"lump_sum": 10_000})
        officer = create_test_officer(custom_props={"code": f"{code}O"})
        today = date.today()
        return PolicyService(self.user).update_or_create({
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
        }, self.user)


class ReceiversConnectedTest(TestCase):
    def test_every_ledger_receiver_is_connected_to_its_producer_signal(self):
        signals = {
            "claim_valuated": claim_valuated,
            "invoice_issued": invoice_issued,
            "invoice_paid": invoice_paid,
        }
        if HAS_PAYROLL:
            from payroll.financial_events import payment_point_reconciled, payroll_disbursed
            signals["payroll_disbursed"] = payroll_disbursed
            signals["payment_point_reconciled"] = payment_point_reconciled
        for name, signal in signals.items():
            with self.subTest(signal=name):
                # Each receiver entry starts with its lookup key: (dispatch_uid, sender id).
                dispatch_uids = [entry[0][0] for entry in signal.receivers]
                self.assertIn(f"ledger.{name}", dispatch_uids)


class ClaimValuatedPostingTest(_ConfiguredLedger):
    def test_processing_a_claim_posts_one_entry(self):
        claim = self._create_checked_claim()

        errors = processing_claim(claim, self.user, is_process=True)

        self.assertEqual(errors, [])
        claim.refresh_from_db()
        self.assertEqual(claim.status, Claim.STATUS_VALUATED)
        entries = LedgerEntryMeta.objects.filter(source_event_reference=str(claim.uuid))
        self.assertEqual(entries.count(), 1)
        self.assertEqual(entries.get().journal.type.code, "purchase")

    def test_storing_the_claim_again_posts_nothing_more(self):
        claim = self._create_checked_claim()
        processing_claim(claim, self.user, is_process=True)
        claim.refresh_from_db()

        set_claim_processed_or_valuated(claim, [], self.user)

        self.assertEqual(
            LedgerEntryMeta.objects.filter(source_event_reference=str(claim.uuid)).count(), 1
        )


class InvoiceIssuedPostingTest(_ConfiguredLedger):
    def test_policy_creation_posts_its_invoice(self):
        self._create_policy("LGEVI")

        self.assertEqual(
            LedgerEntryMeta.objects.filter(source_event_type="invoice", journal__type__code="sales").count(), 1
        )

    def test_posting_error_does_not_break_policy_creation(self):
        with patch("ledger.signals.LedgerEntryService.post", side_effect=RuntimeError("ledger down")):
            policy = self._create_policy("LGEVF")

        self.assertTrue(Policy.objects.filter(id=policy.id).exists())
        self.assertEqual(LedgerEntryMeta.objects.count(), 0)
        event = UnmappedFinancialEvent.objects.get(event_type="invoice_issued")
        self.assertIn("ledger down", event.payload.get("error", ""))


@skipUnless(HAS_PAYROLL, "the payroll module is not installed")
class PayrollDisbursedPostingTest(_ConfiguredLedger):
    def test_paying_a_payroll_posts_one_entry(self):
        from core.test_helpers import LogInHelper
        from individual.models import Individual
        from payroll.models import (
            BenefitConsumption, BenefitConsumptionStatus, Payroll, PayrollBenefitConsumption,
            PayrollStatus,
        )
        from payroll.strategies import StrategyOnlinePayment

        user = LogInHelper().get_or_create_user_api(username="ledger_payroll_events")
        individual = Individual(first_name="Ledger", last_name="Events", dob="1990-01-01")
        individual.save(username=user.username)
        payroll = Payroll(name=f"P-{uuid.uuid4().hex[:6]}", status=PayrollStatus.APPROVE_FOR_PAYMENT,
                          payment_method="StrategyOnlinePayment", json_ext={})
        payroll.save(username=user.username)
        for amount in (700, 300):
            benefit = BenefitConsumption(
                individual=individual, code=f"BEN-{uuid.uuid4().hex[:8]}", amount=amount,
                type="Cash Transfer", status=BenefitConsumptionStatus.ACCEPTED,
                date_due=date.today(), json_ext={})
            benefit.save(username=user.username)
            PayrollBenefitConsumption(payroll=payroll, benefit=benefit).save(username=user.username)
        gateway = Mock()
        gateway.send_payment.return_value = True
        StrategyOnlinePayment.PAYMENT_GATEWAY = gateway
        self.addCleanup(setattr, StrategyOnlinePayment, "PAYMENT_GATEWAY", None)

        StrategyOnlinePayment.make_payment_for_payroll(payroll, user)

        entry = LedgerEntryMeta.objects.get(
            source_event_type="payroll_disbursement", source_event_reference=str(payroll.id)
        )
        self.assertEqual(entry.journal.type.code, "treasury")
