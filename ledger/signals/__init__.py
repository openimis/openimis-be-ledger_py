import functools
import importlib
import logging
from decimal import Decimal

from django.db import transaction

from ledger.models import (
    AccountingPeriod,
    LedgerJournal,
    UnmappedFinancialEvent,
    DeploymentConfiguration,
    AnalyticAxis,
    AnalyticValue
)
from ledger.services import LedgerEntryService
from payer.models import Payer
from django.db.models import Q
from datetime import datetime as py_datetime
logger = logging.getLogger(__name__)


def resolve_accounts(journal):
    if not journal:
        return {}
    return {
        "debit": journal.default_debit_account_id,
        "credit": journal.default_credit_account_id,
    }


def resolve_party_tag(external_reference, party_type):
    return (
        AnalyticValue.objects
        .filter(
            axis__code=AnalyticAxis.PARTY,
            external_reference=external_reference,
            party_type=party_type,
        )
        .first()
    )


def resolve_funder_tag(funder_code):
    return (
        AnalyticValue.objects
        .filter(
            axis__code=AnalyticAxis.FUNDER,
            funder_code=funder_code,
        )
        .first()
    )


def _audit_username(user):
    username = getattr(user, "username", None)
    return username if isinstance(username, str) else None


def raise_unmapped(
    event_type,
    source_reference,
    payload,
    user
):
    payload.pop("user", None)
    event = UnmappedFinancialEvent(
        event_type=event_type,
        source_reference=source_reference,
        payload=payload,
    )
    audit_user = event.get_user(username=_audit_username(user))
    if audit_user is None:
        logger.warning(
            "Unmapped financial event could not be saved because no audit user is available",
            extra={"event_type": event_type, "reference": source_reference},
        )
        return
    event.save(user=audit_user)

    logger.warning(
        "Unmapped financial event",
        extra={
            "event_type": event_type,
            "reference": source_reference,
        },
    )


def _payroll_payload(payroll, benefits, amount, date):
    return {
        "payroll_id": str(payroll.id) if payroll else None,
        "benefit_ids": [str(benefit.id) for benefit in benefits],
        "amount": str(amount),
        "date": str(date),
    }


def _invoice_insuree(invoice):
    """The insuree an invoice is addressed to, or None when its third party is not an insuree."""
    thirdparty = invoice.thirdparty
    return thirdparty if hasattr(thirdparty, "chf_id") else None


def _payment_point_manager_reference(payroll):
    payment_point = getattr(payroll, "payment_point", None)
    manager_id = getattr(payment_point, "ppm_id", None)
    return str(manager_id) if manager_id else None


def never_break_host(event_type, source, reference="id"):
    """
    Run a ledger signal handler so that it can never break the host operation.

    The handlers receive the financial events of the producer modules (claim,
    invoice, payroll), which send them with Signal.send() inside the transaction
    that stores the change: a ledger error would roll back the claim, policy,
    invoice or payroll. The handler runs in its own savepoint, so a database
    error does not abort the host transaction either; the failure is logged and
    surfaced as an UnmappedFinancialEvent for manual resolution (FR-022).

    `source` names the event argument holding the record the event is about, and
    `reference` the attribute of that record used as the event's reference.
    """
    def decorator(handler):
        @functools.wraps(handler)
        def wrapper(*args, **kwargs):
            try:
                with transaction.atomic():
                    return handler(*args, **kwargs)
            except Exception as exc:
                logger.exception(
                    "Ledger handler for %s failed, the host operation continues",
                    event_type,
                )
                source_reference = getattr(kwargs.get(source), reference, None)
                _record_handler_failure(event_type, source_reference, kwargs.get("user"), exc)
                return None
        return wrapper
    return decorator


def _record_handler_failure(event_type, source_reference, user, exc):
    try:
        with transaction.atomic():
            raise_unmapped(
                event_type,
                str(source_reference),
                {"error": f"{type(exc).__name__}: {exc}"},
                user,
            )
    except Exception:
        logger.exception(
            "Could not record the failed ledger event %s %s",
            event_type,
            source_reference,
        )


def get_open_period(transaction_date):

    return (
        AccountingPeriod.objects
        .filter(
            status=AccountingPeriod.STATUS_OPEN,
            start_date__lte=transaction_date,
            end_date__gte=transaction_date,
        )
        .first()
    )


# Journal type (JournalTypes.code, seeded by migration 0011) each financial
# event posts to.
EVENT_JOURNAL_TYPES = {
    "claim_valuated": "purchase",
    "invoice_issued": "sales",
    "invoice_paid": "treasury",
    "payment_point_reconciliation": "treasury",
    "payroll_disbursement": "treasury",
}


def resolve_mapping(event_type, payload):
    """
    Resolve the journal and default accounts an event posts to.

    The journal is the active LedgerJournal configured for the event's journal
    type. Returns None when the event type is unknown or no such journal (with
    both default accounts) is configured, so that the caller surfaces the event
    for manual mapping (FR-022) instead of posting it.
    """
    journal_type_code = EVENT_JOURNAL_TYPES.get(event_type)
    if not journal_type_code:
        return None

    journal = (
        LedgerJournal.objects
        .filter(type__code=journal_type_code, is_deleted=False)
        .order_by("date_created")
        .first()
    )
    if not journal:
        return None

    event_mapping = mapping.get(event_type)
    if event_mapping is None:
        return None

    journal = LedgerJournal.objects.filter(type__code=event_mapping["journal"]).first()
    if journal is None:
        return None

    accounts = resolve_accounts(journal)
    return {
        "credit_account": accounts["credit"],
        "debit_account": accounts["debit"],
        "journal": journal.id,
    }


@never_break_host("claim_valuated", source="claim", reference="uuid")
def on_claim_valuated(
    sender,
    claim,
    amount,
    user,
    **kwargs,
):
    """Receiver of claim.financial_events.claim_valuated."""
    logger.info("Claim valuated received")

    amount = Decimal(str(amount or 0))

    if amount == Decimal("0"):
        logger.info("Skipped zero claim valuation")
        return None

    mapping = resolve_mapping(
        "claim_valuated",
        kwargs,
    )

    payload = {
        "claim_id": str(claim.id) if claim else "N/A",
        "claim_code": claim.code if claim else "N/A",
        "username": _audit_username(user) or "N/A",
    }

    if not mapping:
        return raise_unmapped(
            "claim_valuated",
            str(claim.uuid),
            payload,
            user,
        )

    journal = LedgerJournal.objects.filter(
        id=mapping["journal"]
    ).first()
    if not journal:
        logger.info("Skipped journal not found on claim valuation")
        return None

    period = get_open_period(claim.date_claimed)
    if not period:
        return raise_unmapped(
            "claim_valuated",
            str(claim.uuid),
            payload,
            user,
        )

    logger.info(
        "Financial event received",
        extra={
            "event_type": "claim_valuated",
            "reference": claim.uuid,
        },
    )

    tags = {}

    party_tag = resolve_party_tag(
        claim.health_facility.uuid,
        AnalyticValue.PARTY_HEALTH_FACILITY,
    )
    if not party_tag:
        logger.info("party %s does not exist, we create it", claim.health_facility.uuid)
        axis = AnalyticAxis.objects.filter(code=AnalyticAxis.PARTY).first()
        if not axis:
            axis = AnalyticAxis(
                code=AnalyticAxis.PARTY,
                name="Party",
            )
            axis.save(username=user.username)

        analytic_value = AnalyticValue(
            axis=axis,
            party_type=AnalyticValue.PARTY_HEALTH_FACILITY,
            external_reference=claim.health_facility.code,
            display_name=str(claim.health_facility.name),
        )
        analytic_value.save(
            username=user.username
        )
        party_tag = analytic_value

    resolved_tags = []

    if party_tag:
        resolved_tags.append(party_tag)

    today = py_datetime.now()
    payer = Payer.objects.filter(
        location_id=claim.health_facility.location.id
    ).filter(
        Q(validity_to__isnull=True) | Q(validity_to__date__gte=today.date())
    ).first()

    if payer:
        funder_tag = resolve_funder_tag(payer.uuid)
        if not funder_tag:
            logger.info("party %s does not exist, we create it", payer.name)
            axis = AnalyticAxis.objects.filter(code=AnalyticAxis.FUNDER).first()
            if not axis:
                axis = AnalyticAxis(
                    code=AnalyticAxis.FUNDER,
                    name="Funder",
                )
                axis.save(username=user.username)

            analytic_value = AnalyticValue(
                axis=axis,
                funder_code=payer.uuid,
                party_type=AnalyticValue.PARTY_PAYMENT_POINT_MANAGER,
                external_reference=payer.uuid,
                display_name=str(payer.name),
            )
            analytic_value.save(
                username=user.username
            )
            funder_tag = analytic_value

        if funder_tag:
            resolved_tags.append(funder_tag)

    if resolved_tags:
        tags = {
            0: resolved_tags,
            1: resolved_tags,
        }

    result = LedgerEntryService.post(
        journal=journal,
        accounting_period=period,
        source_event_type="claim_payment",
        source_event_reference=str(claim.uuid),
        user=user,
        tags=tags,
        legs=[
            {
                "account": mapping["credit_account"],
                "amount": amount,
            },
            {
                "account": mapping["debit_account"],
                "amount": -amount,
            },
        ],
    )

    logger.info(
        "Entry for claim_valuated %s posted with result %s",
        claim.uuid,
        result,
    )

    return result


@never_break_host("invoice_issued", source="invoice", reference="code")
def on_invoice_issued(
    sender,
    invoice,
    amount,
    user,
    **kwargs
):
    """Receiver of invoice.financial_events.invoice_issued."""
    invoice_code = invoice.code
    date_invoice = invoice.date_invoice
    insuree_id = invoice.thirdparty_id
    payload = {
        "invoice_code": str(invoice_code),
        "insuree_id": str(insuree_id),
        "date_invoice": str(date_invoice),
    }

    logger.info(
        "Financial event received",
        extra={
            "event_type": "invoice_issued",
            "reference": invoice_code
        }
    )

    amount = Decimal(
        str(amount)
    )

    if amount == 0:
        logger.info(
            "Skipped zero for event invoice_issued"
        )
        return

    mapping = resolve_mapping(
        "invoice_issued",
        kwargs,
    )

    if not mapping:
        return raise_unmapped(
            "invoice_issued",
            str(invoice_code),
            payload,
            user
        )

    journal = LedgerJournal.objects.filter(
        id=mapping["journal"]
    ).first()
    if not journal:
        logger.info("Skipped journal not found on invoice issued")
        return None

    period = get_open_period(
        date_invoice
    )

    if not period:
        return raise_unmapped(
            "invoice_issued",
            str(invoice_code),
            payload,
            user
        )

    insuree = _invoice_insuree(invoice)
    if not insuree:
        logger.info("Skipped insuree not found on invoice issued")
        return None

    party_tag = resolve_party_tag(
        insuree.chf_id,
        AnalyticValue.PARTY_INSUREE_FAMILY,
    )

    if not party_tag:
        logger.info("party %s does not exist, we create it", insuree.chf_id)
        axis = AnalyticAxis.objects.filter(code=AnalyticAxis.PARTY).first()
        if not axis:
            axis = AnalyticAxis(
                code=AnalyticAxis.PARTY,
                name="Party",
            )
            axis.save(username=user.username)

        analytic_value = AnalyticValue(
            axis=axis,
            party_type=AnalyticValue.PARTY_INSUREE_FAMILY,
            external_reference=insuree.chf_id,
            display_name=str(insuree.last_name) + " " + str(insuree.other_names),
        )
        analytic_value.save(
            username=user.username
        )
        party_tag = analytic_value

    tags = {
        0: [party_tag],
        1: [party_tag],
    }

    result = LedgerEntryService.post(
        journal=journal,
        accounting_period=period,
        source_event_type="invoice",
        source_event_reference=str(
            invoice_code
        ),
        user=user,
        tags=tags,
        legs=[
            {
                "account": mapping["credit_account"],
                "amount": amount,
            },
            {
                "account": mapping["debit_account"],
                "amount": -amount,
            }
        ],
    )

    logger.info(
        "Entry for invoice_issued posted with result %s",
        result
    )


@never_break_host("payroll_disbursement", source="payroll")
def on_payroll_disbursed(
    sender,
    payroll,
    benefits,
    amount,
    date,
    user,
    **kwargs
):
    """Receiver of payroll.financial_events.payroll_disbursed."""
    amount = Decimal(str(amount))

    if amount == 0:
        logger.info("Skipped zero for event payroll_disbursement")
        return

    mapping = resolve_mapping(
        "payroll_disbursement",
        kwargs,
    )
    payload = _payroll_payload(payroll, benefits, amount, date)

    if not mapping:
        return raise_unmapped(
            "payroll_disbursement",
            str(payroll.id),
            payload,
            user
        )

    journal = LedgerJournal.objects.filter(
        id=mapping["journal"]
    ).first()
    if not journal:
        logger.info("Skipped journal not found on payroll disbursed")
        return None

    period = get_open_period(date)
    if not period:
        return raise_unmapped(
            "payroll_disbursement",
            str(payroll.id),
            payload,
            user
        )

    logger.info(
        "Financial event received",
        extra={
            "event_type": "payroll_disbursement",
            "reference": payroll.id
        }
    )
    party_tag = resolve_party_tag(
        _payment_point_manager_reference(payroll),
        AnalyticValue.PARTY_PAYMENT_POINT_MANAGER,
    )

    tags = {}

    if party_tag:
        tags = {
            0: [party_tag],
            1: [party_tag],
        }
    result = LedgerEntryService.post(
        journal=journal,
        accounting_period=period,
        source_event_type="payroll_disbursement",
        source_event_reference=str(payroll.id),
        user=user,
        tags=tags,
        legs=[
            {
                "account": mapping["credit_account"],
                "amount": amount,
            },
            {
                "account": mapping["debit_account"],
                "amount": -amount,
            }
        ],
    )
    logger.info("Entry for payroll_disbursed posted with result %s", result)


@never_break_host("invoice_paid", source="invoice")
def on_invoice_paid(
    sender,
    invoice,
    payment,
    amount,
    date,
    user,
    **kwargs
):
    """Receiver of invoice.financial_events.invoice_paid."""
    payload = {
        "payment_invoice": str(payment.id),
        "invoice_uuid": str(invoice.id),
        "amount": str(amount),
        "date_payment": str(date),
    }

    logger.info(
        "Financial event received",
        extra={
            "event_type": "invoice_paid",
            "invoice_uuid": str(invoice.id)
        }
    )

    amount = Decimal(
        str(amount)
    )

    if amount == 0:
        logger.info(
            "Skipped zero for event invoice_paid"
        )
        return

    mapping = resolve_mapping(
        "invoice_paid",
        kwargs,
    )

    if not mapping:
        return raise_unmapped(
            "invoice_paid",
            str(invoice.id),
            payload,
            user
        )

    journal = LedgerJournal.objects.filter(
        id=mapping["journal"]
    ).first()
    if not journal:
        logger.info("Skipped journal not found on invoice paid")
        return None

    period = get_open_period(date)

    if not period:
        return raise_unmapped(
            "invoice_paid",
            str(invoice.id),
            payload,
            user
        )

    insuree = _invoice_insuree(invoice)
    if not insuree:
        logger.info("Skipped insuree not found on invoice paid")
        return None

    party_tag = resolve_party_tag(
        insuree.chf_id,
        AnalyticValue.PARTY_INSUREE_FAMILY,
    )

    if not party_tag:
        logger.info("party %s does not exist, we create it", insuree.chf_id)
        axis = AnalyticAxis.objects.filter(code=AnalyticAxis.PARTY).first()
        if not axis:
            axis = AnalyticAxis(
                code=AnalyticAxis.PARTY,
                name="Party",
            )
            axis.save(username=user.username)

        analytic_value = AnalyticValue(
            axis=axis,
            party_type=AnalyticValue.PARTY_INSUREE_FAMILY,
            external_reference=insuree.chf_id,
            display_name=str(insuree.last_name) + " " + str(insuree.other_names),
        )
        analytic_value.save(
            username=user.username
        )
        party_tag = analytic_value

    tags = {
        0: [party_tag],
        1: [party_tag],
    }

    result = LedgerEntryService.post(
        journal=journal,
        accounting_period=period,
        source_event_type="invoice_paid",
        source_event_reference=str(invoice.id),
        user=user,
        tags=tags,
        legs=[
            {
                "account": mapping["credit_account"],
                "amount": amount,
            },
            {
                "account": mapping["debit_account"],
                "amount": -amount,
            }
        ],
    )

    logger.info(
        "Entry for invoice_paid posted with result %s",
        result
    )


@never_break_host("payment_point_reconciliation", source="payroll")
def on_payment_point_reconciled(
    sender,
    payroll,
    benefits,
    amount,
    date,
    user,
    variance=Decimal("0"),
    **kwargs
):
    """Receiver of payroll.financial_events.payment_point_reconciled."""
    logger.info(
        "Financial event received",
        extra={
            "event_type": "payment_point_reconciliation",
            "reference": payroll.id
        }
    )
    amount = Decimal(str(amount))

    if amount == 0:
        logger.info("Skipped zero for event payment_point_reconciliation")
        return

    mapping = resolve_mapping(
        "payment_point_reconciliation",
        kwargs,
    )
    payload = _payroll_payload(payroll, benefits, amount, date)

    if not mapping:
        return raise_unmapped(
            "payment_point_reconciliation",
            str(payroll.id),
            payload,
            user
        )

    journal = LedgerJournal.objects.filter(
        id=mapping["journal"]
    ).first()
    if not journal:
        logger.info("Skipped journal not found on payment_point_reconciliation")
        return None

    period = get_open_period(date)
    if not period:
        return raise_unmapped(
            "payment_point_reconciliation",
            str(payroll.id),
            payload,
            user
        )

    legs = [
        {
            "account": mapping["credit_account"],
            "amount": amount,
        },
        {
            "account": mapping["debit_account"],
            "amount": -amount,
        }
    ]

    if variance:
        variance_account = DeploymentConfiguration.objects.first().retained_earnings_account

        legs.append(
            {
                "account": variance_account,
                "amount": -variance,
            }
        )

        legs.append(
            {
                "account": variance_account,
                "amount": variance,
            }
        )

    party_tag = resolve_party_tag(
        _payment_point_manager_reference(payroll),
        AnalyticValue.PARTY_PAYMENT_POINT_MANAGER
    )

    tags = {}

    if party_tag:
        tags = {
            0: [party_tag],
            1: [party_tag],
        }

    result = LedgerEntryService.post(
        journal=journal,
        accounting_period=period,
        source_event_type="payment_point_reconciliation",
        source_event_reference=str(payroll.id),
        user=user,
        legs=legs,
        tags=tags
    )
    logger.info("Entry for payment_point_reconciliation posted with result %s", result)


# (producer module, signal attribute in its financial_events module, receiver)
FINANCIAL_EVENT_RECEIVERS = [
    ("claim", "claim_valuated", on_claim_valuated),
    ("invoice", "invoice_issued", on_invoice_issued),
    ("invoice", "invoice_paid", on_invoice_paid),
    ("payroll", "payroll_disbursed", on_payroll_disbursed),
    ("payroll", "payment_point_reconciled", on_payment_point_reconciled),
]


def bind_service_signals():
    """
    Connect the ledger receivers to the financial events of the producer modules.

    A producer that is not installed, or whose version does not publish the
    event yet, is skipped: that event is then not posted to the ledger.
    """
    for module_name, signal_name, receiver in FINANCIAL_EVENT_RECEIVERS:
        try:
            events = importlib.import_module(f"{module_name}.financial_events")
            signal = getattr(events, signal_name)
        except (ImportError, AttributeError):
            logger.warning(
                "Ledger does not post %s: %s.financial_events does not provide it",
                signal_name,
                module_name,
            )
            continue
        signal.connect(receiver, dispatch_uid=f"ledger.{signal_name}")
