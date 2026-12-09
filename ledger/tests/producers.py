"""
Skip the tests that need a producer module's financial events when the installed
version of that module does not publish them yet.
"""
import importlib
from unittest import skipUnless


def producer_signal(module_name, signal_name):
    """The signal `<module_name>.financial_events.<signal_name>`, or None when not published."""
    try:
        events = importlib.import_module(f"{module_name}.financial_events")
    except ImportError:
        return None
    return getattr(events, signal_name, None)


def requires_producer_signal(module_name, signal_name):
    return skipUnless(
        producer_signal(module_name, signal_name) is not None,
        f"{module_name}.financial_events does not publish {signal_name}",
    )


requires_claim_valuated = requires_producer_signal("claim", "claim_valuated")
requires_invoice_issued = requires_producer_signal("invoice", "invoice_issued")
requires_payroll_disbursed = requires_producer_signal("payroll", "payroll_disbursed")
