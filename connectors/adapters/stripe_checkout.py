"""Stripe-hosted Checkout adapter for Lumi Local.

Secrets are read only from STRIPE_SECRET_KEY in the local process environment.
This adapter never handles card numbers and never logs credentials.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, quote
from urllib.request import Request, urlopen

from ..interfaces import PaymentApproval, PaymentPort


class StripeError(RuntimeError):
    """Stripe API or configuration error."""


def _http_transport(method: str, url: str, *, headers: Mapping[str, str],
                    body: bytes | None = None, timeout: int = 20) -> bytes:
    request = Request(url, data=body, headers=dict(headers), method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.read()
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise StripeError(f"Stripe returned HTTP {exc.code}: {detail}") from exc
    except URLError as exc:
        raise StripeError(f"Stripe connection failed: {exc.reason}") from exc


class StripeCheckoutAdapter(PaymentPort):
    """Create card Checkout sessions and verify payment status/webhooks."""

    def __init__(
        self,
        secret_key: str | None = None,
        webhook_secret: str | None = None,
        *,
        transport: Callable[..., bytes] = _http_transport,
        clock: Callable[[], float] = time.time,
        webhook_tolerance_seconds: int = 300,
    ) -> None:
        self._secret_key = secret_key if secret_key is not None else os.environ.get("STRIPE_SECRET_KEY")
        self._webhook_secret = webhook_secret if webhook_secret is not None else os.environ.get("STRIPE_WEBHOOK_SECRET")
        self._transport = transport
        self._clock = clock
        self._webhook_tolerance = webhook_tolerance_seconds
        self._used_approvals: set[str] = set()

    def _require_key(self) -> str:
        if not self._secret_key:
            raise StripeError("STRIPE_SECRET_KEY is not configured in this local environment")
        return self._secret_key

    def _api(self, method: str, path: str, form: Mapping[str, Any] | None = None,
             *, idempotency_key: str | None = None) -> dict[str, Any]:
        key = self._require_key()
        body = urlencode(form or {}).encode("utf-8") if method == "POST" else None
        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        raw = self._transport(method, f"https://api.stripe.com/v1/{path}", headers=headers, body=body)
        try:
            result = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StripeError("Stripe returned an unreadable response") from exc
        if not isinstance(result, dict):
            raise StripeError("Stripe returned an unexpected response")
        return result

    def create_checkout_session(
        self, *, amount_minor: int, currency: str, description: str,
        success_url: str, cancel_url: str, approval: PaymentApproval,
        payment_method_types: tuple[str, ...] | list[str] | None = None,
    ) -> Mapping[str, Any]:
        now = self._clock()
        if not isinstance(approval, PaymentApproval):
            raise PermissionError("A fresh exact-payment approval is required")
        if not approval.approval_id or approval.approval_id in self._used_approvals:
            raise PermissionError("Payment approval is missing or already used")
        if not (approval.approved_at <= now <= approval.expires_at):
            raise PermissionError("Payment approval is expired or not yet valid")
        methods = tuple(payment_method_types if payment_method_types is not None else approval.payment_method_types)
        if not methods or len(set(methods)) != len(methods) or any(m not in {"card", "us_bank_account"} for m in methods):
            raise ValueError("payment_method_types may contain only card and us_bank_account")
        if (approval.amount_minor, approval.currency.lower(), approval.description, tuple(approval.payment_method_types)) != (
            amount_minor, currency.lower(), description, methods
        ):
            raise PermissionError("Approval does not match the exact payment details and methods")
        if isinstance(amount_minor, bool) or not isinstance(amount_minor, int) or amount_minor <= 0:
            raise ValueError("amount_minor must be a positive integer")
        if not isinstance(currency, str) or len(currency) != 3 or not currency.isalpha():
            raise ValueError("currency must be a three-letter code")
        if not isinstance(description, str) or not description.strip() or len(description) > 500:
            raise ValueError("description must contain 1-500 non-whitespace characters")
        for label, url in (("success_url", success_url), ("cancel_url", cancel_url)):
            if not isinstance(url, str) or not url.startswith("https://"):
                raise ValueError(f"{label} must use HTTPS")

        # Consume before making the network request: a failed call cannot be
        # replayed with the same approval token.
        self._used_approvals.add(approval.approval_id)
        form = {
            "mode": "payment",
            "success_url": success_url,
            "cancel_url": cancel_url,
            "line_items[0][quantity]": 1,
            "line_items[0][price_data][currency]": currency.lower(),
            "line_items[0][price_data][unit_amount]": amount_minor,
            "line_items[0][price_data][product_data][name]": description,
        }
        for index, method in enumerate(methods):
            form[f"payment_method_types[{index}]"] = method
        result = self._api("POST", "checkout/sessions", form, idempotency_key=approval.approval_id)
        if not result.get("id") or not result.get("url"):
            raise StripeError("Stripe did not return a Checkout session and URL")
        return {"id": result["id"], "url": result["url"], "status": result.get("status", "open")}

    def get_payment_status(self, session_id: str) -> Mapping[str, Any]:
        if not isinstance(session_id, str) or not session_id.startswith("cs_"):
            raise ValueError("A valid Stripe Checkout session ID is required")
        result = self._api("GET", f"checkout/sessions/{quote(session_id, safe='')}")
        return {
            "id": result.get("id"),
            "checkout_status": result.get("status"),
            "payment_status": result.get("payment_status", "unknown"),
            "paid": result.get("payment_status") == "paid",
            "amount_total": result.get("amount_total"),
            "currency": result.get("currency"),
            "payment_method_types": result.get("payment_method_types", []),
        }

    def create_payment_link(
        self, *, amount_minor: int, currency: str, description: str,
        approval: PaymentApproval, customer_label: str = "",
        payment_method_types: tuple[str, ...] | list[str] | None = None,
    ) -> Mapping[str, Any]:
        """Create a reusable hosted link, capped at one completed payment."""
        now = self._clock()
        if not isinstance(approval, PaymentApproval):
            raise PermissionError("A fresh exact-payment approval is required")
        if not approval.approval_id or approval.approval_id in self._used_approvals:
            raise PermissionError("Payment approval is missing or already used")
        if not (approval.approved_at <= now <= approval.expires_at):
            raise PermissionError("Payment approval is expired or not yet valid")
        methods = tuple(payment_method_types if payment_method_types is not None else approval.payment_method_types)
        if not methods or len(set(methods)) != len(methods) or any(m not in {"card", "us_bank_account"} for m in methods):
            raise ValueError("payment_method_types may contain only card and us_bank_account")
        if (approval.amount_minor, approval.currency.lower(), approval.description, tuple(approval.payment_method_types)) != (
            amount_minor, currency.lower(), description, methods
        ):
            raise PermissionError("Approval does not match the exact payment details and methods")
        if isinstance(amount_minor, bool) or not isinstance(amount_minor, int) or amount_minor <= 0:
            raise ValueError("amount_minor must be a positive integer")
        if not isinstance(currency, str) or len(currency) != 3 or not currency.isalpha():
            raise ValueError("currency must be a three-letter code")
        if not isinstance(description, str) or not description.strip() or len(description) > 500:
            raise ValueError("description must contain 1-500 non-whitespace characters")
        if not isinstance(customer_label, str) or len(customer_label) > 120:
            raise ValueError("customer_label must be 120 characters or fewer")

        self._used_approvals.add(approval.approval_id)
        metadata = {
            "lumi_created_by": "lumi-local",
            "lumi_description": description.strip(),
            "lumi_amount_minor": str(amount_minor),
            "lumi_currency": currency.lower(),
        }
        if customer_label.strip():
            metadata["lumi_customer_label"] = customer_label.strip()
        price_form: dict[str, Any] = {
            "currency": currency.lower(),
            "unit_amount": amount_minor,
            "product_data[name]": description.strip(),
        }
        for key, value in metadata.items():
            price_form[f"metadata[{key}]"] = value
        price = self._api("POST", "prices", price_form, idempotency_key=approval.approval_id + "-price")
        if not price.get("id"):
            raise StripeError("Stripe did not return a reusable Price ID")
        link_form: dict[str, Any] = {
            "line_items[0][price]": price["id"],
            "line_items[0][quantity]": 1,
            "restrictions[completed_sessions][limit]": 1,
        }
        for index, method in enumerate(methods):
            link_form[f"payment_method_types[{index}]"] = method
        for key, value in metadata.items():
            link_form[f"metadata[{key}]"] = value
        result = self._api("POST", "payment_links", link_form, idempotency_key=approval.approval_id + "-link")
        if not result.get("id") or not result.get("url"):
            raise StripeError("Stripe did not return a Payment Link and URL")
        return {
            "id": result["id"], "url": result["url"],
            "active": result.get("active", True), "completed_sessions_limit": 1,
            "description": description.strip(), "amount_minor": amount_minor,
            "currency": currency.lower(), "customer_label": customer_label.strip(),
            "payment_method_types": list(methods),
        }

    def list_payment_links(self, limit: int = 50) -> Mapping[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        result = self._api("GET", f"payment_links?limit={limit}")
        rows = []
        for item in result.get("data", []):
            metadata = item.get("metadata") or {}
            if metadata.get("lumi_created_by") != "lumi-local":
                continue
            rows.append({
                "id": item.get("id"), "url": item.get("url"),
                "active": bool(item.get("active")), "created": item.get("created"),
                "description": metadata.get("lumi_description", ""),
                "amount_minor": int(metadata.get("lumi_amount_minor", "0") or 0),
                "currency": metadata.get("lumi_currency", "usd"),
                "customer_label": metadata.get("lumi_customer_label", ""),
                "completed_sessions_limit": 1,
            })
        return {"data": rows, "has_more": bool(result.get("has_more"))}

    def get_balance_snapshot(self) -> Mapping[str, Any]:
        """Read balance buckets only; this never initiates a payout."""
        result = self._api("GET", "balance")
        def compact(items: Any) -> list[dict[str, Any]]:
            return [{"amount": item.get("amount", 0), "currency": item.get("currency", "")}
                    for item in (items or []) if isinstance(item, dict)]
        return {
            "available": compact(result.get("available")),
            "pending": compact(result.get("pending")),
            "instant_available": compact(result.get("instant_available")),
            "test_mode_only": bool(self._secret_key and self._secret_key.startswith("sk_test_")),
            "payout_initiated": False,
        }

    def verify_webhook(self, payload: bytes, signature: str) -> Mapping[str, Any]:
        if not self._webhook_secret:
            raise StripeError("STRIPE_WEBHOOK_SECRET is not configured")
        if not isinstance(payload, bytes) or not signature:
            raise ValueError("Raw webhook bytes and Stripe-Signature header are required")
        fields: dict[str, list[str]] = {}
        for item in signature.split(","):
            key, sep, value = item.partition("=")
            if sep:
                fields.setdefault(key, []).append(value)
        try:
            timestamp = int(fields["t"][0])
        except (KeyError, ValueError, IndexError) as exc:
            raise PermissionError("Malformed Stripe webhook signature") from exc
        if abs(self._clock() - timestamp) > self._webhook_tolerance:
            raise PermissionError("Stripe webhook timestamp is outside the allowed tolerance")
        signed = str(timestamp).encode("ascii") + b"." + payload
        expected = hmac.new(self._webhook_secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
        if not any(hmac.compare_digest(expected, candidate) for candidate in fields.get("v1", [])):
            raise PermissionError("Stripe webhook signature verification failed")
        try:
            event = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Stripe webhook payload is not valid JSON") from exc
        if not isinstance(event, dict) or not event.get("id") or not event.get("type"):
            raise ValueError("Stripe webhook event is missing required fields")
        return event
