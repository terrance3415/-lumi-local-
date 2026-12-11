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

The Stripe adapter uses Stripe-hosted Checkout for card payments; Lumi Local
never receives or stores card numbers. It reads `STRIPE_SECRET_KEY` and (for
webhook verification) `STRIPE_WEBHOOK_SECRET` from the local process environment
only. Do not put secrets in source files, GitHub, screenshots, chat, logs, or
committed env files. Use test-mode keys first. Keep local secret files out of
version control.

Creating a Checkout session requires a fresh `PaymentApproval` bound to the
exact integer amount in minor currency units, currency, and description. The
approval expires and is consumed once. The host application must create that
approval only after showing the exact payment details and receiving the user's
explicit confirmation. Payment methods are also bound to the approval. The
adapter supports card and US bank account (ACH Direct Debit) methods when enabled
on the Stripe account. ACH is a delayed-settlement method, not instant ACH.

The adapter can create Stripe Payment Links backed by a one-time Price and a
`completed_sessions` limit of one. Lumi stores a non-sensitive descriptor in
Stripe metadata so it can list its own links and let the user copy/resend the same
URL. Reuse the same link when resending; do not create a second link merely to
resend a request. The adapter can read Stripe balance buckets, including
`instant_available`, but this is not a guarantee of Instant Payout eligibility
and does not initiate a payout.

A payment is reported as paid only when Stripe's retrieved Checkout session has
`payment_status == "paid"`. Webhook payloads must be verified against the raw
request bytes and Stripe-Signature header using the webhook signing secret and a
short timestamp tolerance. The host must also make webhook processing idempotent
by event ID before applying business state changes.

Example registration:

```python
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
same-day settlement. The balance snapshot is read-only and shows test-mode balance
buckets only. Live Instant Payout availability, fees, limits, and destination
eligibility must be confirmed in the Stripe Dashboard; Lumi does not create
payouts automatically.

## Master FNK read-only adapter

`connectors.adapters.MasterFNKReadOnlyAdapter` exposes a local Master FNK checkout
or explicitly mounted snapshot through DiscoveryPort and ProjectDataPort. It does
not clone or fetch a repository, request credentials, execute shell commands, or
write files. Configure the root explicitly; do not point it at a parent directory
containing unrelated data. The adapter excludes vaults, environment files, common
credential directories, private-key formats, symlinks, and files larger than 2 MiB.

No credentials or tokens are persisted by this package. Future remote adapters
should use the owning service's short-lived, per-service session tokens and must
request only the minimum scopes needed. Do not store passwords in connector config.

## Chime read-only watcher

`connectors.adapters.ChimeWatcherAdapter` implements only `EventsResultsPort`
and receives a token broker plus a read-only Chime client through dependency
injection. The adapter requests a fresh, Chime-scoped `SessionToken` for each
read call, rejects expired or timezone-naive expiries, and keeps the token only
in a local variable. It does not store passwords, persist tokens, or expose
payment, transfer, or account-update methods. No Chime login automation,
undocumented endpoint, or credential collection is included; the host must
supply a supported read-only client and token broker.

### Transaction approval boundary

The Chime watcher remains read-only. If a separately approved transaction
adapter is added later, read-only remains the default and every individual
payment or transfer must require a fresh, explicit user YES tied to the exact
transaction details. That approval is single-use and expires immediately after
completion, decline, cancellation, or failure. No standing, reusable, or
automatic transaction approval is permitted. No transaction execution is
implemented by this watcher.

## Validation

Run `python -m pytest tests/test_connectors.py tests/test_stripe_connector.py -q`.
