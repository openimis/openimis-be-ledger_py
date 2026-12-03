# ledger/tests/test_posting.py
from decimal import Decimal
import graphene
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch
import core
from django.test import TestCase
from hordak.models import AccountType
from ledger.models import (
    AccountingPeriod,
    Account,
    LedgerEntryMeta,
    LedgerJournal,
    DeploymentConfiguration,
    UnmappedFinancialEvent,
    AnalyticAxis,
    AnalyticValue,
    LegTag,
    AccountBalanceSnapshot,
    JournalTypes
)
from payer.models import Payer
from policyholder.models import PolicyHolder
from claim.test_helpers import create_test_claim
from ledger.schema import Mutation, Query
from ledger.signals import (
    on_claim_valuated,
    on_invoice_issued,
    on_payroll_disbursed,
    on_payment_point_reconciled,
)
from core.test_helpers import create_test_interactive_user
from claim.models import Claim
from datetime import date, timedelta
from calendar import monthrange
from insuree.test_helpers import create_test_insuree


def create_journals(user):
    journal_types = [
        {
            "code": "sales",
            "type": "Sales",
            "alt_language": "Vente",
        },
        {
            "code": "sales_credit_note",
            "type": "Sales Credit Note / Sales Returns",
            "alt_language": "Avoir de vente",
        },
        {
            "code": "purchase",
            "type": "Purchases Journal",
            "alt_language": "Achat",
        },
        {
            "code": "purchase_credit_note",
            "type": "Purchase Credit Note / Purchase Returns",
            "alt_language": "Avoir fournisseur",
        },
        {
            "code": "cash",
            "type": "Cash Journal",
            "alt_language": "Liquidités",
        },
        {
            "code": "bank",
            "type": "Bank & Checks",
            "alt_language": "Journal de banque et chèque",
        },
        {
            "code": "general",
            "type": "General Journal",
            "alt_language": "Journal général",
        },
        {
            "code": "close",
            "type": "Opening/Closing journal",
            "alt_language": "Journal de situation ouverture / clôture",
        },
        {
            "code": "treasury",
            "type": "Treasury journal",
            "alt_language": "Journal de trésorerie",
        },
    ]

    for item in journal_types:
        JournalTypes.objects.get_or_create(
            code=item["code"],
            defaults={
                "id": uuid.uuid4(),
                "type": item["type"],
                "alt_language": item["alt_language"],
                "user_created": user,
                "user_updated": user,
                "version": 1,
                "is_deleted": False,
            },
        )


def create_accounting_periods(user):
    """Crée 50 périodes comptables de janvier 2020 à février 2024."""
    current = date(2020, 1, 1)
    end_loop = date(2024, 2, 1)  # 50 mois
    while current < end_loop:
        # Dernier jour du mois
        last_day = monthrange(current.year, current.month)[1]
        period_end = current.replace(day=last_day)

        period = AccountingPeriod(
            uuid=uuid.uuid4(),                     # gen_random_uuid()
            is_deleted=False,
            version=1,
            status=1,
            user_created=user,
            user_updated=user,
            name=f'Period {current.strftime("%Y-%m")}',
            code=f'P{current.strftime("%Y%m")}',
            start_date=current,
            end_date=period_end,
            date_created=date.today(),             # ou timezone.now() si besoin
            date_updated=date.today(),
        )
        period.save(username=user.username)
        current = (current.replace(day=1) + timedelta(days=32)).replace(day=1)


class PostingSignalsTest(TestCase):

    @classmethod
    def setUpTestData(cls):

        cls.user = create_test_interactive_user()

        create_accounting_periods(cls.user)

        create_journals(cls.user)

        cls.context = SimpleNamespace(
            user=cls.user,
            headers={"User-Agent": "test"}
        )

        cls.income_account = Account.objects.create(
            code="7001",
            full_code="7001",
            name="Income",
            type="IN",
        )

        policy_holder = PolicyHolder(
            is_deleted=False,
            trade_name="OMS",
            code="OMS"
        )
        policy_holder.save(username=cls.user.username)

        custom_props = {
            "date_claimed": "2021-02-01",
            "valuated": Decimal("100"),
            "approved": Decimal("100"),
            "status": Claim.STATUS_VALUATED
        }
        cls.claim = create_test_claim(custom_props=custom_props)

        cls.payer = Payer()
        cls.payer.type = Payer.PAYER_TYPE_COOP
        cls.payer.name = "Test"
        cls.payer.audit_user_id = 1
        cls.payer.location = cls.claim.health_facility.location
        cls.payer.save()

        cls.account = Account.objects.create(
            code="1008",
            full_code="1008",
            name="Test Account",
        )
        cls.exp_account = Account.objects.create(
            code="1002",
            full_code="1002",
            name="Test Account Expense",
        )

        cls.period = AccountingPeriod(
            name="2026-01",
            status=AccountingPeriod.STATUS_OPEN,
        )
        cls.period.save(username=cls.user.username)

        journal_type_purchase = JournalTypes.objects.filter(code="purchase").first()
        cls.claims_journal = LedgerJournal(
            code="Claims",
            name="Claims",
            type=journal_type_purchase,
            default_credit_account_id=cls.account,
            default_debit_account_id=cls.exp_account,
        )
        cls.claims_journal.save(username=cls.user.username)

        journal_type_vte = JournalTypes.objects.filter(code="sales").first()
        cls.sales_journal = LedgerJournal(
            code="Sales",
            name="Sales",
            type=journal_type_vte,
            default_credit_account_id=cls.account,
            default_debit_account_id=cls.exp_account,
        )
        cls.sales_journal.save(username=cls.user.username)

        journal_type_tsry = JournalTypes.objects.filter(code="treasury").first()
        cls.payroll_journal = LedgerJournal(
            code="Payroll",
            name="Payroll",
            type=journal_type_tsry,
            default_credit_account_id=cls.account,
            default_debit_account_id=cls.exp_account,
        )
        cls.payroll_journal.save(username=cls.user.username)

        journal_type_bank = JournalTypes.objects.filter(code="bank").first()
        cls.bank_journal = LedgerJournal(
            code="Bank",
            name="Bank",
            type=journal_type_bank,
            default_credit_account_id=cls.account,
            default_debit_account_id=cls.exp_account,
        )
        cls.bank_journal.save(username=cls.user.username)

        cfg = DeploymentConfiguration(
            currency_code="EUR",
            retained_earnings_account=cls.account,
        )
        cfg.save(username=cls.user.username)

    # ------------------------------------------------------------------
    # T020
    # ------------------------------------------------------------------

    def test_claim_valuated_posts_balanced_entry(self):

        on_claim_valuated(
            sender=None,
            claim=self.claim,
            user=self.user,
            result=self.claim,
            data=(["", self.user], None),
            # kwargs={"claim": self.claim.uuid},
        )

        self.assertEqual(
            LedgerEntryMeta.objects.count(),
            1,
        )

        meta = LedgerEntryMeta.objects.first()

        self.assertEqual(
            meta.journal.code,
            "Claims",
        )

        balance = sum(
            (
                leg.debit.amount if leg.debit else 0
            ) - (
                leg.credit.amount if leg.credit else 0
            )
            for leg in meta.transaction.legs.all()
        )

        self.assertEqual(
            balance,
            Decimal("0"),
        )

    # ------------------------------------------------------------------
    # T021
    # ------------------------------------------------------------------

    @patch("ledger.signals.resolve_party_tag")
    def test_invoice_issued_posts_to_sales_journal(self, mock_resolve_party_tag):

        party_axis = AnalyticAxis(
            code=AnalyticAxis.PARTY,
            name="Party",
        )
        party_axis.save(username=self.user.username)

        party_value = AnalyticValue(
            axis=party_axis,
            party_type=AnalyticValue.PARTY_HEALTH_FACILITY,
            external_reference="HF001",
            display_name="HF 001",
        )
        party_value.save(username=self.user.username)

        mock_resolve_party_tag.return_value = party_value

        on_invoice_issued(
            sender=None,
            result=None,
            data=[
                None,
                {
                    'result': {
                        'invoice_data': {
                            'code': "INV001",
                            'date_invoice': "2021-02-01",
                            'thirdparty_id': create_test_insuree().id,
                        },
                        'invoice_data_line': [
                            {'amount_total': "1000"}
                        ],
                        'user': self.user,
                    }
                }
            ]
        )

        meta = LedgerEntryMeta.objects.get()

        self.assertEqual(
            meta.journal.code,
            "Sales"
        )

    # ------------------------------------------------------------------
    # T022
    # ------------------------------------------------------------------

    def test_payroll_disbursed_posts_entry(self):

        benefits = [
            SimpleNamespace(amount=100),
            SimpleNamespace(amount=50),
        ]

        on_payroll_disbursed(
            sender=None,
            benefits=benefits,
            user=self.user,
            payroll_id="PAY001",
            payroll_date="2021-02-01",
            payment_point_manager_id=1
        )

        meta = LedgerEntryMeta.objects.get()

        self.assertEqual(
            meta.journal.code,
            "Payroll"
        )

        self.assertEqual(
            meta.transaction.legs.count(),
            2
        )

    # ------------------------------------------------------------------
    # T023
    # ------------------------------------------------------------------

    def test_payment_point_reconciled_posts_variance(self):

        benefits = [
            SimpleNamespace(amount=100)
        ]

        on_payment_point_reconciled(
            sender=None,
            benefits=benefits,
            variance=Decimal("5"),
            user=self.user,
            payroll_id="PAY001",
            payroll_date="2021-02-01",
            payment_point_manager_id=1
        )

        meta = LedgerEntryMeta.objects.get()

        self.assertEqual(
            meta.journal.code,
            "Payroll"
        )

        self.assertEqual(
            meta.transaction.legs.count(),
            4
        )

    # ------------------------------------------------------------------
    # T024
    # ------------------------------------------------------------------

    def test_zero_claim_valuation_skipped(self):

        self.claim.valuated = Decimal("0")
        self.claim.approved = Decimal("0")
        self.claim.save()

        on_claim_valuated(
            sender=None,
            claim=self.claim,
            user=self.user,
            # kwargs={"claim": self.claim.uuid}
            result=self.claim,
            data=(["", self.user], None),
        )

        self.assertFalse(
            LedgerEntryMeta.objects.exists()
        )
        self.claim.valuated = Decimal("1000")
        self.claim.approved = Decimal("1000")
        self.claim.save()

    def test_zero_invoice_skipped(self):

        on_invoice_issued(
            sender=None,
            result=None,
            data=[
                None,
                {
                    'result': {
                        'invoice_data': {
                            'code': "INV001",
                            'date_invoice': "2021-02-01",
                            'thirdparty_id': create_test_insuree().id,
                        },
                        'invoice_data_line': [
                            {'amount_total': "0"}
                        ],
                        'user': self.user,
                    }
                }
            ]
        )

        self.assertFalse(
            LedgerEntryMeta.objects.exists()
        )

    def test_zero_payroll_skipped(self):

        benefits = [
            SimpleNamespace(amount=0)
        ]

        on_payroll_disbursed(
            sender=None,
            benefits=benefits,
            user=self.user,
            payroll_id="PAY001",
            payroll_date="2021-02-01",
            payment_point_manager_id=1
        )

        self.assertFalse(
            LedgerEntryMeta.objects.exists()
        )

    def test_zero_reconciliation_skipped(self):

        benefits = [
            SimpleNamespace(amount=0)
        ]

        on_payment_point_reconciled(
            sender=None,
            benefits=benefits,
            variance=Decimal("0"),
            user=self.user,
            payroll_id="PAY001",
            payroll_date="2021-02-01"
        )

        self.assertFalse(
            LedgerEntryMeta.objects.exists()
        )

    def test_claim_not_valuated_skipped(self):

        # claim = SimpleNamespace(status=Claim.STATUS_PROCESSED)

        self.claim.status = Claim.STATUS_PROCESSED
        self.claim.save()
        on_claim_valuated(
            sender=None,
            # claim=self.claim,
            user=self.user,
            # kwargs={"claim": self.claim.uuid}
            result=self.claim,
            data=(["", self.user], None),
        )

        self.assertFalse(
            LedgerEntryMeta.objects.exists()
        )

    # ------------------------------------------------------------------
    # T025
    # ------------------------------------------------------------------

    @patch(
        "ledger.signals.LedgerJournal.objects.filter",
    )
    def test_unmapped_claim_valuated_event_is_surfaced(
        self,
        filter_journal,
    ):
        filter_journal.return_value.first.return_value = None

        self.claim.status = Claim.STATUS_VALUATED
        self.claim.save()

        on_claim_valuated(
            sender=None,
            # claim=self.claim,
            user=self.user,
            # kwargs={"claim": self.claim.uuid},
            result=self.claim,
            data=(["", self.user], None),
        )

        filter_journal.assert_called_once_with(type__code="purchase")
        self.assertEqual(
            LedgerEntryMeta.objects.count(),
            0,
        )

        self.assertEqual(
            UnmappedFinancialEvent.objects.count(),
            1,
        )

        event = (
            UnmappedFinancialEvent.objects.first()
        )

        self.assertEqual(
            event.event_type,
            "claim_valuated",
        )

    @patch("ledger.signals.LedgerJournal.objects.filter")
    @patch("ledger.signals.UnmappedFinancialEvent.get_user")
    def test_unmapped_claim_without_a_username_uses_default_audit_user(self, get_user, filter_journal):
        filter_journal.return_value.first.return_value = None
        get_user.return_value = self.user

        on_claim_valuated(
            sender=self.claim,
            result=self.claim,
            data=(([], Mock(id_for_audit=-1)), {}),
        )

        event = UnmappedFinancialEvent.objects.get(event_type="claim_valuated")
        self.assertEqual(event.payload["username"], "N/A")
        self.assertEqual(event.user_created, self.user)
        get_user.assert_any_call(username=None)

    @patch("ledger.signals.LedgerJournal.objects.filter")
    @patch("ledger.signals.UnmappedFinancialEvent.get_user", return_value=None)
    def test_unmapped_claim_without_an_audit_user_is_logged(self, _get_user, filter_journal):
        filter_journal.return_value.first.return_value = None

        with self.assertLogs("ledger.signals", level="WARNING") as logs:
            on_claim_valuated(
                sender=self.claim,
                result=self.claim,
                data=(([], Mock(id_for_audit=-1)), {}),
            )

        self.assertIn("no audit user is available", logs.output[0])
        self.assertFalse(UnmappedFinancialEvent.objects.exists())

    @patch(
        "ledger.signals.LedgerJournal.objects.filter",
    )
    def test_unmapped_invoice_event_is_surfaced(self, filter_journal):
        filter_journal.return_value.first.return_value = None

        on_invoice_issued(
            sender=None,
            result=None,
            data=[
                None,
                {
                    'result': {
                        'invoice_data': {
                            'code': "INV001",
                            'date_invoice': "2021-02-01",
                            'thirdparty_id': create_test_insuree().id,
                        },
                        'invoice_data_line': [
                            {'amount_total': "1000"}
                        ],
                        'user': self.user,
                    }
                }
            ]
        )

        filter_journal.assert_called_once_with(type__code="sales")
        self.assertEqual(
            LedgerEntryMeta.objects.count(),
            0,
        )

        self.assertEqual(
            UnmappedFinancialEvent.objects.count(),
            1,
        )

        event = UnmappedFinancialEvent.objects.first()

        self.assertEqual(
            event.event_type,
            "invoice_issued",
        )

    @patch(
        "ledger.signals.resolve_mapping",
        return_value=None,
    )
    def test_unmapped_payroll_event_is_surfaced(self, _):

        benefits = [
            SimpleNamespace(amount=100)
        ]

        on_payroll_disbursed(
            sender=None,
            benefits=benefits,
            payroll_id="PAY001",
            user=self.user,
            payroll_date="2021-02-01"
        )

        self.assertEqual(
            LedgerEntryMeta.objects.count(),
            0,
        )

        self.assertEqual(
            UnmappedFinancialEvent.objects.count(),
            1,
        )

        event = UnmappedFinancialEvent.objects.first()

        self.assertEqual(
            event.event_type,
            "payroll_disbursement",
        )

    @patch(
        "ledger.signals.resolve_mapping",
        return_value=None,
    )
    def test_unmapped_reconciliation_event_is_surfaced(self, _):

        benefits = [
            SimpleNamespace(amount=100)
        ]

        on_payment_point_reconciled(
            sender=None,
            benefits=benefits,
            variance=Decimal("5"),
            payroll_id="PAY001",
            user=self.user,
            payroll_date="2021-02-01"
        )

        self.assertEqual(
            LedgerEntryMeta.objects.count(),
            0,
        )

        self.assertEqual(
            UnmappedFinancialEvent.objects.count(),
            1,
        )

        event = UnmappedFinancialEvent.objects.first()

        self.assertEqual(
            event.event_type,
            "payment_point_reconciliation",
        )

    @patch("ledger.signals.LedgerEntryService.post")
    @patch("ledger.signals.resolve_party_tag")
    def test_invoice_posts_party_tag(
        self,
        mock_resolve_party_tag,
        mock_post,
    ):
        party_axis = AnalyticAxis(
            code=AnalyticAxis.PARTY,
            name="Party",
        )
        party_axis.save(username=self.user.username)

        party_value = AnalyticValue(
            axis=party_axis,
            party_type=AnalyticValue.PARTY_HEALTH_FACILITY,
            external_reference="HF001",
            display_name="HF 001",
        )
        party_value.save(username=self.user.username)

        mock_resolve_party_tag.return_value = party_value

        on_invoice_issued(
            sender=None,
            result=None,
            data=[
                None,
                {
                    'result': {
                        'invoice_data': {
                            'code': "INV001",
                            'date_invoice': "2021-02-01",
                            'thirdparty_id': create_test_insuree().id,
                        },
                        'invoice_data_line': [
                            {'amount_total': "1000"}
                        ],
                        'user': self.user,
                    }
                }
            ]
        )

        mock_post.assert_called_once()

        tags = mock_post.call_args.kwargs["tags"]

        self.assertEqual(
            tags,
            {
                0: [party_value],
                1: [party_value],
            },
        )

    @patch(
        "ledger.signals.resolve_party_tag",
        return_value=None,
    )
    def test_invoice_issued_post(
        self,
        mock_resolve_party_tag,
    ):
        insuree = create_test_insuree()
        on_invoice_issued(
            sender=None,
            result=None,
            data=[
                None,
                {
                    'result': {
                        'invoice_data': {
                            'code': "INV001",
                            'date_invoice': "2021-02-01",
                            'thirdparty_id': insuree.id,
                        },
                        'invoice_data_line': [
                            {'amount_total': "1000"}
                        ],
                        'user': self.user,
                    }
                }
            ]
        )

        # L'écriture doit quand même être créée.
        meta = LedgerEntryMeta.objects.get()

        self.assertEqual(
            meta.journal.code,
            "Sales",
        )

        # Aucun tag PARTY ne doit être créé.
        self.assertEqual(
            LegTag.objects.count(),
            2,
        )

        # Le resolver doit bien avoir été appelé.
        mock_resolve_party_tag.assert_called_once_with(
            insuree.chf_id,
            AnalyticValue.PARTY_INSUREE_FAMILY,
        )

    @patch("ledger.signals.LedgerEntryService.post")
    @patch("ledger.signals.resolve_party_tag")
    def test_payroll_posts_payment_point_manager_tag(
        self,
        mock_resolve_party_tag,
        mock_post,
    ):

        party_axis = AnalyticAxis(
            code=AnalyticAxis.PARTY,
            name="Party",
        )
        party_axis.save(username=self.user.username)

        party_value = AnalyticValue(
            axis=party_axis,
            party_type=AnalyticValue.PARTY_PAYMENT_POINT_MANAGER,
            external_reference="PPM001",
            display_name="Payment Point Manager",
        )
        party_value.save(username=self.user.username)

        mock_resolve_party_tag.return_value = party_value

        benefits = [
            SimpleNamespace(amount=100)
        ]

        on_payroll_disbursed(
            sender=None,
            benefits=benefits,
            user=self.user,
            payroll_id="PAY001",
            payment_point_manager_id="PPM001",
            payroll_date="2021-02-01"
        )

        mock_post.assert_called_once()

        tags = mock_post.call_args.kwargs["tags"]

        self.assertIn(party_value, tags[0])
        self.assertIn(party_value, tags[1])

    @patch("ledger.signals.LedgerEntryService.post")
    @patch("ledger.signals.resolve_party_tag")
    def test_reconciliation_posts_payment_point_manager_tag(
        self,
        mock_resolve_party_tag,
        mock_post,
    ):

        party_axis = AnalyticAxis(
            code=AnalyticAxis.PARTY,
            name="Party",
        )
        party_axis.save(username=self.user.username)

        party_value = AnalyticValue(
            axis=party_axis,
            party_type=AnalyticValue.PARTY_PAYMENT_POINT_MANAGER,
            external_reference="PPM001",
            display_name="Payment Point Manager",
        )
        party_value.save(username=self.user.username)

        mock_resolve_party_tag.return_value = party_value

        benefits = [
            SimpleNamespace(amount=100)
        ]

        on_payment_point_reconciled(
            sender=None,
            benefits=benefits,
            variance=Decimal("5"),
            user=self.user,
            payroll_id="PAY001",
            payment_point_manager_id="PPM001",
            payroll_date="2021-02-01"
        )

        mock_post.assert_called_once()

        tags = mock_post.call_args.kwargs["tags"]

        self.assertIn(party_value, tags[0])
        self.assertIn(party_value, tags[1])

    @patch("ledger.signals.resolve_funder_tag")
    @patch("ledger.signals.resolve_party_tag")
    def test_claim_valuated_tags_party_and_funder_on_same_legs(
        self,
        mock_resolve_party_tag,
        mock_resolve_funder_tag,
    ):
        """
        T036:
        Une écriture claim_valuated doit pouvoir porter simultanément
        un tag PARTY et un tag FUNDER sur chacun de ses legs.

        Les deux axes doivent rester indépendamment interrogeables.
        """

        party = AnalyticAxis(
            code=AnalyticAxis.PARTY,
            name="Party",
        )
        party.save(username=self.user.username)
        party_value = AnalyticValue(
            axis=party,
            party_type=AnalyticValue.PARTY_HEALTH_FACILITY,
            external_reference="HF001",
            display_name="HF 001",
        )
        party_value.save(username=self.user.username)

        funder = AnalyticAxis(
            code=AnalyticAxis.FUNDER,
            name="Funder",
        )
        funder.save(username=self.user.username)
        funder_value = AnalyticValue(
            axis=funder,
            party_type=AnalyticValue.PARTY_PAYMENT_POINT_MANAGER,
            external_reference="HF002",
            display_name="HF 002",
            funder_code="OMS"
        )
        funder_value.save(username=self.user.username)

        mock_resolve_party_tag.return_value = party_value
        mock_resolve_funder_tag.return_value = funder_value

        on_claim_valuated(
            sender=None,
            # claim=self.claim,
            result=self.claim,
            data=(["", self.user], None),
            user=self.user,
        )

        meta = LedgerEntryMeta.objects.get()

        legs = list(
            meta.transaction.legs.all()
        )

        self.assertEqual(
            len(legs),
            2,
        )

        for leg in legs:

            tags = list(
                LegTag.objects
                .filter(leg=leg)
                .select_related(
                    "analytic_value",
                    "axis",
                )
            )

            self.assertEqual(
                len(tags),
                2,
            )

            # --------------------------------------------------------
            # PARTY
            # --------------------------------------------------------

            party_tags = [
                tag
                for tag in tags
                if tag.axis.code == AnalyticAxis.PARTY
            ]

            self.assertEqual(
                len(party_tags),
                1,
            )

            self.assertEqual(
                party_tags[0].analytic_value,
                party_value,
            )

            # --------------------------------------------------------
            # FUNDER
            # --------------------------------------------------------

            funder_tags = [
                tag
                for tag in tags
                if tag.axis.code == AnalyticAxis.FUNDER
            ]

            self.assertEqual(
                len(funder_tags),
                1,
            )

            self.assertEqual(
                funder_tags[0].analytic_value,
                funder_value,
            )

    @patch("ledger.signals.resolve_funder_tag")
    @patch("ledger.signals.resolve_party_tag")
    def test_claim_valuated_party_and_funder_are_independently_queryable(
        self,
        mock_resolve_party_tag,
        mock_resolve_funder_tag,
    ):
        """
        T036:
        PARTY et FUNDER sont attachés aux mêmes legs mais peuvent
        être interrogés indépendamment via leur axe.
        """

        party = AnalyticAxis(
            code=AnalyticAxis.PARTY,
            name="Party",
        )
        party.save(username=self.user.username)
        party_value = AnalyticValue(
            axis=party,
            party_type=AnalyticValue.PARTY_HEALTH_FACILITY,
            external_reference="HF001",
            display_name="HF 001",
        )
        party_value.save(username=self.user.username)

        funder = AnalyticAxis(
            code=AnalyticAxis.FUNDER,
            name="Funder",
        )
        funder.save(username=self.user.username)
        funder_value = AnalyticValue(
            axis=funder,
            party_type=AnalyticValue.PARTY_PAYMENT_POINT_MANAGER,
            external_reference="HF002",
            display_name="HF 002",
            funder_code="OMS"
        )
        funder_value.save(username=self.user.username)

        mock_resolve_party_tag.return_value = party_value
        mock_resolve_funder_tag.return_value = funder_value

        on_claim_valuated(
            sender=None,
            result=self.claim,
            data=(["", self.user], None),
            user=self.user,
        )

        meta = LedgerEntryMeta.objects.get()

        # ------------------------------------------------------------
        # Recherche par PARTY
        # ------------------------------------------------------------

        party_tags = LegTag.objects.filter(
            leg__transaction=meta.transaction,
            axis__code=AnalyticAxis.PARTY,
            analytic_value=party_value,
        )

        self.assertEqual(
            party_tags.count(),
            2,
        )

        # ------------------------------------------------------------
        # Recherche par FUNDER
        # ------------------------------------------------------------

        funder_tags = LegTag.objects.filter(
            leg__transaction=meta.transaction,
            axis__code=AnalyticAxis.FUNDER,
            analytic_value=funder_value,
        )

        self.assertEqual(
            funder_tags.count(),
            2,
        )

        # ------------------------------------------------------------
        # Les deux axes concernent les mêmes legs
        # ------------------------------------------------------------

        party_leg_ids = set(
            party_tags.values_list(
                "leg_id",
                flat=True,
            )
        )

        funder_leg_ids = set(
            funder_tags.values_list(
                "leg_id",
                flat=True,
            )
        )

        self.assertEqual(
            party_leg_ids,
            funder_leg_ids,
        )

    def test_acccount_creation_update_and_delete(self):

        core.async_mutations = False
        mutation = """
            mutation CreateAccount($input: CreateAccountMutationInput!) {
                createAccount(input: $input) {
                    clientMutationId
                    internalId
                }
            }
        """

        variables = {
            "input": {
                "clientMutationId": "cf18e62f-5f29-4158-bec8-042b9b935727",
                "clientMutationLabel": "Créer un compte",
                "name": "Cash Account",
                "code": "1000",
                "type": "AS",
                "isBankAccount": False
            }
        }

        schema = graphene.Schema(
            query=Query,
            mutation=Mutation,
        )

        result = schema.execute(
            mutation,
            variable_values=variables,
            context_value=self.context
        )

        assert result.errors is None
        account = Account.objects.get(code="1000")

        assert account.name == "Cash Account"
        assert account.type == AccountType.asset

        mutation = """
            mutation UpdateAccount($input: UpdateAccountMutationInput!) {
                updateAccount(input: $input) {
                    clientMutationId
                    internalId
                }
            }
        """

        variables = {
            "input": {
                "clientMutationId": "cf18e62f-5f29-4158-bec8-042b9b935728",
                "clientMutationLabel": "Modifier un compte",
                "name": "Cash Account Updated",
                "code": "1000",
                "type": "AS",
                "accountUuid": str(Account.objects.get(code="1000").uuid),
                "isBankAccount": False
            }
        }

        schema = graphene.Schema(
            query=Query,
            mutation=Mutation,
        )

        result = schema.execute(
            mutation,
            variable_values=variables,
            context_value=self.context
        )

        assert result.errors is None
        account = Account.objects.get(code="1000")

        assert account.name == "Cash Account Updated"
        assert account.type == AccountType.asset

        mutation = """
            mutation DeleteAccount($input: DeleteAccountMutationInput!) {
                deleteAccount(input: $input) {
                    clientMutationId
                    internalId
                }
            }
        """

        variables = {
            "input": {
                "clientMutationId": "ce98e62f-5f29-4158-bec8-042b9b934444",
                "clientMutationLabel": "Supprimer un compte",
                "accountUuid": str(account.uuid)
            }
        }

        schema = graphene.Schema(
            query=Query,
            mutation=Mutation,
        )

        result = schema.execute(
            mutation,
            variable_values=variables,
            context_value=self.context
        )

        assert result.errors is None
        account = Account.objects.filter(code="1000")
        assert not account

    def test_periods_mutation(self):
        core.async_mutations = False
        mutation = """
            mutation OpenAccountingPeriod($input: OpenAccountingPeriodMutationInput!) {
                openAccountingPeriod(input: $input) {
                    clientMutationId
                }
            }
        """

        variables = {
            "input": {
                "startDate": "2019-01-01",
                "endDate": "2019-01-31",
                "name": "Janvier 2019",
                "code": "2019-01"
            }
        }

        schema = graphene.Schema(
            query=Query,
            mutation=Mutation,
        )

        result = schema.execute(
            mutation,
            variable_values=variables,
            context_value=self.context
        )

        assert result.errors is None
        period = AccountingPeriod.objects.get(code="2019-01")

        assert period.name == "Janvier 2019"
        assert period.start_date == date(2019, 1, 1)
        assert period.status == AccountingPeriod.STATUS_OPEN

        acc_bal_sn = AccountBalanceSnapshot(
            accounting_period=period,
            account=self.income_account,
            debit_amount=Decimal("0"),
            credit_amount=Decimal("1000"),
            balance_amount=Decimal("-1000"),
        )
        acc_bal_sn.save(username=self.user.username)

        # Lock period
        mutation = """
            mutation LockAccountingPeriod($input: LockAccountingPeriodMutationInput!) {
                lockAccountingPeriod(input: $input) {
                    clientMutationId
                }
            }
        """

        variables = {
            "input": {
                "id": str(period.id)
            }
        }

        schema = graphene.Schema(
            query=Query,
            mutation=Mutation,
        )

        result = schema.execute(
            mutation,
            variable_values=variables,
            context_value=self.context
        )
        assert result.errors is None
        locked_period = AccountingPeriod.objects.get(code="2019-01")
        assert locked_period.status == AccountingPeriod.STATUS_LOCKED

        # Reopen period
        mutation = """
            mutation ReopenAccountingPeriod($input: ReopenAccountingPeriodMutationInput!) {
                reopenAccountingPeriod(input: $input) {
                    clientMutationId
                }
            }
        """

        variables = {
            "input": {
                "id": str(locked_period.id)
            }
        }

        schema = graphene.Schema(
            query=Query,
            mutation=Mutation,
        )

        result = schema.execute(
            mutation,
            variable_values=variables,
            context_value=self.context
        )
        assert result.errors is None
        reopened_period = AccountingPeriod.objects.get(code="2019-01")
        assert reopened_period.status == AccountingPeriod.STATUS_OPEN

        reopened_period.status = AccountingPeriod.STATUS_LOCKED
        reopened_period.save(username=self.user.username)
        # Close period
        mutation = """
            mutation CloseAccountingPeriod($input: CloseAccountingPeriodMutationInput!) {
                closeAccountingPeriod(input: $input) {
                    clientMutationId
                }
            }
        """

        variables = {
            "input": {
                "id": str(reopened_period.id)
            }
        }

        schema = graphene.Schema(
            query=Query,
            mutation=Mutation,
        )

        result = schema.execute(
            mutation,
            variable_values=variables,
            context_value=self.context
        )
        assert result.errors is None
        closed_period = AccountingPeriod.objects.get(code="2019-01")
        assert closed_period.status == AccountingPeriod.STATUS_CLOSED

        # Delete Account
        mutation = """
            mutation OpenAccountingPeriod($input: OpenAccountingPeriodMutationInput!) {
                openAccountingPeriod(input: $input) {
                    clientMutationId
                }
            }
        """

        variables = {
            "input": {
                "startDate": "1999-01-01",
                "endDate": "1999-01-31",
                "name": "Janvier 1999",
                "code": "1999-01"
            }
        }

        schema = graphene.Schema(
            query=Query,
            mutation=Mutation,
        )

        result = schema.execute(
            mutation,
            variable_values=variables,
            context_value=self.context
        )

        assert result.errors is None
        period = AccountingPeriod.objects.get(code="1999-01")

        mutation = """
            mutation DeleteAccountingPeriod($input: DeleteAccountingPeriodMutationInput!) {
                deleteAccountingPeriod(input: $input) {
                    clientMutationId
                }
            }
        """

        variables = {
            "input": {
                "id": str(period.id)
            }
        }

        schema = graphene.Schema(
            query=Query,
            mutation=Mutation,
        )

        result = schema.execute(
            mutation,
            variable_values=variables,
            context_value=self.context
        )
        assert result.errors is None
        closed_period = AccountingPeriod.objects.get(code="1999-01")
        assert closed_period.is_deleted is True

    def test_journal_creation_update_and_delete(self):
        core.async_mutations = False
        mutation = """
            mutation CreateJournal($input: CreateJournalMutationInput!) {
                createJournal(input: $input) {
                    clientMutationId
                    internalId
                }
            }
        """
        type_general = JournalTypes.objects.filter(code="general").first()
        credit_account = Account.objects.create(
            code="420",
            name="Cash",
        )
        debit_account = Account.objects.create(
            code="500",
            name="Bank",
        )

        variables = {
            "input": {
                "clientMutationId": "cf19e62f-5f29-4158-bec8-042b9b935729",
                "clientMutationLabel": "Créer un journal",
                "name": "Journal test",
                "code": "test",
                "type": str(type_general.id),
                "defaultCreditAccountId": str(credit_account.uuid),
                "defaultDebitAccountId": str(debit_account.uuid)
            }
        }

        schema = graphene.Schema(
            query=Query,
            mutation=Mutation,
        )

        result = schema.execute(
            mutation,
            variable_values=variables,
            context_value=self.context
        )

        assert result.errors is None
        journal = LedgerJournal.objects.get(code="test")
        assert journal is not None

        mutation = """
            mutation UpdateJournal($input: UpdateJournalMutationInput!) {
                updateJournal(input: $input) {
                    clientMutationId
                    internalId
                }
            }
        """

        variables = {
            "input": {
                "clientMutationId": "cf11e62f-5f29-4158-bec8-042b9b935721",
                "clientMutationLabel": "Modifier un journal",
                "name": "Journal test updated",
                "code": "test",
                "journalUuid": str(journal.id),
                "type": str(type_general.id),
                "defaultCreditAccountId": str(credit_account.uuid),
                "defaultDebitAccountId": str(debit_account.uuid)
            }
        }

        schema = graphene.Schema(
            query=Query,
            mutation=Mutation,
        )

        result = schema.execute(
            mutation,
            variable_values=variables,
            context_value=self.context
        )

        assert result.errors is None
        journal = LedgerJournal.objects.get(code="test")
        assert journal.name == "Journal test updated"

        mutation = """
            mutation DeleteJournal($input: DeleteJournalMutationInput!) {
                deleteJournal(input: $input) {
                    clientMutationId
                    internalId
                }
            }
        """

        variables = {
            "input": {
                "clientMutationId": "cf11e62f-5f29-4158-bec8-042b9b931720",
                "clientMutationLabel": "Supprimer un journal",
                "journalUuid": str(journal.id),
            }
        }

        schema = graphene.Schema(
            query=Query,
            mutation=Mutation,
        )

        result = schema.execute(
            mutation,
            variable_values=variables,
            context_value=self.context
        )
        journal = LedgerJournal.objects.get(code="test")
        assert journal.is_deleted is True

    def test_journaltype_creation(self):
        core.async_mutations = False
        mutation = """
            mutation CreateJournalType($input: CreateJournalTypeMutationInput!) {
                createJournalType(input: $input) {
                    clientMutationId
                    internalId
                }
            }
        """

        variables = {
            "input": {
                "clientMutationId": "cf19e62f-5f29-4158-bec8-042b9b935729",
                "clientMutationLabel": "Créer un type de journal",
                "code": "test",
                "type": "test",
                "altLanguage": "test"
            }
        }

        schema = graphene.Schema(
            query=Query,
            mutation=Mutation,
        )

        result = schema.execute(
            mutation,
            variable_values=variables,
            context_value=self.context
        )

        assert result.errors is None
        journal_type = JournalTypes.objects.get(code="test")
        assert journal_type is not None
