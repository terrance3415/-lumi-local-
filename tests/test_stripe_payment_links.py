import json
from urllib.parse import parse_qs

import pytest

from connectors import PaymentApproval
from connectors.adapters import StripeCheckoutAdapter


def _approval():
    return PaymentApproval(
        approval_id="approval-test-1",
        amount_minor=2500,
        currency="usd",
        description="Test service",
        approved_at=1000,
        expires_at=1300,
    )


def test_payment_link_requires_exact_fresh_approval_and_is_single_completion():
    calls = []

    def transport(method, url, *, headers, body=None, timeout=20):
        calls.append((method, url, headers, body))
        return json.dumps({
            "id": "plink_test123",
            "url": "https://buy.stripe.com/test_123",
            "active": True,
        }).encode()

    adapter = StripeCheckoutAdapter(
        secret_key="sk_test_example", transport=transport, clock=lambda: 1100
    )
    result = adapter.create_payment_link(
        amount_minor=2500, currency="usd", description="Test service",
        success_url="https://example.test/paid", approval=_approval(),
    )
    assert result["id"] == "plink_test123"
    assert result["completion_limit"] == 1
    assert calls[0][2]["Idempotency-Key"] == "lumi-payment-link-approval-test-1"
    form = parse_qs(calls[0][3].decode())
    assert form["restrictions[completed_sessions][limit]"] == ["1"]
    assert form["line_items[0][price_data][unit_amount]"] == ["2500"]
    with pytest.raises(PermissionError):
        adapter.create_payment_link(
            amount_minor=2500, currency="usd", description="Test service",
            success_url="https://example.test/paid", approval=_approval(),
        )


def test_payment_link_rejects_mismatched_approval_before_network_call():
    calls = []

    def transport(*args, **kwargs):
        calls.append(args)
        return b"{}"

    adapter = StripeCheckoutAdapter(
        secret_key="sk_test_example", transport=transport, clock=lambda: 1100
    )
    with pytest.raises(PermissionError):
        adapter.create_payment_link(
            amount_minor=2600, currency="usd", description="Test service",
            success_url="https://example.test/paid", approval=_approval(),
        )
    assert calls == []


def test_payment_link_status_returns_checkout_payment_states():
    def transport(method, url, *, headers, body=None, timeout=20):
        assert method == "GET"
        assert "payment_link=plink_test123" in url
        return json.dumps({"data": [
            {"id": "cs_test_paid", "status": "complete", "payment_status": "paid",
             "amount_total": 2500, "currency": "usd"},
            {"id": "cs_test_open", "status": "open", "payment_status": "unpaid",
             "amount_total": 2500, "currency": "usd"},
        ], "has_more": False}).encode()

    adapter = StripeCheckoutAdapter(secret_key="sk_test_example", transport=transport)
    status = adapter.get_payment_link_status("plink_test123")
    assert status["sessions"][0]["paid"] is True
    assert status["sessions"][1]["paid"] is False
    assert status["has_more"] is False


def test_payment_link_status_rejects_non_link_ids():
    adapter = StripeCheckoutAdapter(secret_key="sk_test_example")
    with pytest.raises(ValueError):
        adapter.get_payment_link_status("cs_test_not_a_link")
