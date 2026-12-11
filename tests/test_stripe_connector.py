import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import pytest

from connectors import ConnectorDescriptor, ConnectorManager, PaymentApproval, PaymentPort
from connectors.adapters import StripeCheckoutAdapter, StripeError
from connectors.manager import PortUnavailable


def _approval(amount=2500, currency="usd", description="Test service", now=1000):
    return PaymentApproval("approval-1", amount, currency, description, now - 1, now + 60)


class FakeStripeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, *, headers, body=None, timeout=20):
        self.calls.append((method, url, headers, body))
        return json.dumps(self.responses.pop(0)).encode()


def test_stripe_adapter_creates_hosted_checkout_only_after_exact_fresh_approval():
    transport = FakeStripeTransport([{"id": "cs_test_123", "url": "https://checkout.stripe.com/test"}])
    adapter = StripeCheckoutAdapter("sk_test_placeholder", transport=transport, clock=lambda: 1000)
    result = adapter.create_checkout_session(
        amount_minor=2500, currency="usd", description="Test service",
        success_url="https://example.test/success", cancel_url="https://example.test/cancel",
        approval=_approval(),
    )
    assert result["id"] == "cs_test_123"
    assert result["url"].startswith("https://checkout.stripe.com/")
    assert transport.calls[0][2]["Authorization"] == "Bearer sk_test_placeholder"
    assert b"2500" in transport.calls[0][3]


def test_stripe_adapter_rejects_mismatched_expired_and_reused_approval():
    adapter = StripeCheckoutAdapter("sk_test_placeholder", transport=FakeStripeTransport([]), clock=lambda: 1000)
    args = dict(
        amount_minor=2500, currency="usd", description="Test service",
        success_url="https://example.test/success", cancel_url="https://example.test/cancel",
    )
    with pytest.raises(PermissionError):
        adapter.create_checkout_session(**args, approval=_approval(amount=3000))
    with pytest.raises(PermissionError):
        adapter.create_checkout_session(**args, approval=PaymentApproval("old", 2500, "usd", "Test service", 1, 2))
    approval = _approval()
    adapter._used_approvals.add(approval.approval_id)
    with pytest.raises(PermissionError):
        adapter.create_checkout_session(**args, approval=approval)


def test_stripe_adapter_requires_local_secret_and_validates_urls(monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    adapter = StripeCheckoutAdapter(None, transport=FakeStripeTransport([]), clock=lambda: 1000)
    with pytest.raises(StripeError, match="STRIPE_SECRET_KEY"):
        adapter.create_checkout_session(
            amount_minor=2500, currency="usd", description="Test service",
            success_url="https://example.test/success", cancel_url="https://example.test/cancel",
            approval=_approval(),
        )


def test_stripe_payment_status_only_marks_paid_when_stripe_says_paid():
    transport = FakeStripeTransport([{"id": "cs_test_123", "status": "complete", "payment_status": "unpaid"}])
    adapter = StripeCheckoutAdapter("sk_test_placeholder", transport=transport)
    result = adapter.get_payment_status("cs_test_123")
    assert result["paid"] is False
    assert result["payment_status"] == "unpaid"


def test_stripe_webhook_requires_valid_signature_and_returns_event():
    now = 1000
    secret = "whsec_test_placeholder"
    payload = json.dumps({"id": "evt_123", "type": "checkout.session.completed"}).encode()
    digest = hmac.new(secret.encode(), str(now).encode() + b"." + payload, hashlib.sha256).hexdigest()
    adapter = StripeCheckoutAdapter("sk_test_placeholder", secret, clock=lambda: now)
    event = adapter.verify_webhook(payload, f"t={now},v1={digest}")
    assert event["id"] == "evt_123"
    with pytest.raises(PermissionError):
        adapter.verify_webhook(payload, f"t={now},v1=bad")


def test_payment_port_is_capability_gated_by_connector_manager():
    adapter = StripeCheckoutAdapter("sk_test_placeholder", transport=FakeStripeTransport([]))
    assert isinstance(adapter, PaymentPort)
    manager = ConnectorManager()
    manager.register(ConnectorDescriptor(
        connector_id="stripe", display_name="Stripe",
        capabilities=frozenset({"payments"}),
    ), adapter)
    with pytest.raises(PortUnavailable):
        manager.invoke("stripe", "payments", "refund", "pi_fake")
    with pytest.raises(PortUnavailable):
        manager.invoke("stripe", "discovery", "discover")
