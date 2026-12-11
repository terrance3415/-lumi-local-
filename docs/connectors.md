# Lumi connector architecture

Protocol: `lumi-connector/1`. The connector manager is an in-process registry;
connectors are adapters implementing one or more narrow ports. Each registration
receives only the capabilities it declares and actually implements.

## Interfaces

- **DiscoveryPort** — discover available resources.
- **ProjectDataPort** — list and read project resources.
- **JobControlPort** — inspect jobs and their states. No generic command execution.
- **EventsResultsPort** — read events and result artifacts.
- **PaymentPort** — create a hosted payment checkout, retrieve payment status,
  and verify signed provider webhooks. It does not expose refunds, transfers,
  bank-account access, or arbitrary provider operations.

A connector can implement only the ports it needs. The manager rejects unsupported
capabilities and dispatches only methods on the declared port contract. Disabled
connectors cannot be invoked.

## Stripe Checkout adapter

The Stripe adapter uses Stripe-hosted Checkout; Lumi Local never receives or
stores card numbers. It reads `STRIPE_SECRET_KEY` and (for webhook verification)
`STRIPE_WEBHOOK_SECRET` from the local process environment only. Do not put
secrets in source files, GitHub, screenshots, chat, logs, or committed env files.
Use test-mode keys first. Keep local secret files out of version control.

Creating a Checkout session requires a fresh `PaymentApproval` bound to the
exact integer amount in minor currency units, currency, and description. The
approval expires and is consumed once. The host application must create that
approval only after showing the exact payment details and receiving the user's
explicit confirmation. This adapter does not initiate payouts or bank transfers.

A payment is reported as paid only when Stripe's retrieved Checkout session has
`payment_status == "paid"`. Webhook payloads must be verified against the raw
request bytes and Stripe-Signature header using the webhook signing secret and a
short timestamp tolerance. The host must also make webhook processing idempotent
by event ID before applying business state changes.

Example registration:

```python
import os
from connectors import ConnectorDescriptor, ConnectorManager
from connectors.adapters import StripeCheckoutAdapter

manager = ConnectorManager()
stripe = StripeCheckoutAdapter()  # reads local environment; no key in code
manager.register(
    ConnectorDescriptor(
        connector_id="stripe",
        display_name="Stripe",
        capabilities=frozenset({"payments"}),
    ),
    stripe,
)
```

For a local Termux shell, configure secrets outside the repository, for example
by exporting them in the current shell. Never paste their values into ChatGPT.

## Payout and settlement expectations

A successful card payment is not the same as a bank payout. Instant payouts depend
on Stripe account eligibility, available balance, limits, and fees. ACH Direct
Debit is not an instant-payment rail and should not be represented as guaranteed
same-day settlement. This adapter does not promise a deposit date.

## Existing read-only adapters

Master FNK implements DiscoveryPort and ProjectDataPort. It reads an explicitly
configured local checkout or snapshot and excludes vaults, environment files,
credential directories, private-key formats, symlinks, and files larger than 2 MiB.

ChimeWatcherAdapter implements only EventsResultsPort and uses a fresh,
service-scoped token for each read. It exposes no payment or transfer methods.

## Validation

Run `python -m pytest tests/test_connectors.py -q`.
