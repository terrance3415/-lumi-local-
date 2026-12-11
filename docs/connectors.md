# Lumi connector architecture

Protocol: `lumi-connector/1`. The connector manager is an in-process registry;
connectors are adapters implementing one or more narrow ports. Each registration
receives only the capabilities it declares and actually implements.

## Four interfaces

- **DiscoveryPort** — discover available resources.
- **ProjectDataPort** — list and read project resources.
- **JobControlPort** — inspect jobs and their states. No generic command execution.
- **EventsResultsPort** — read events and result artifacts.

A connector can implement only the ports it needs. The manager rejects unsupported
capabilities and dispatches only methods on the declared port contract. Disabled
connectors cannot be invoked.

## Master FNK read-only adapter

`connectors.adapters.MasterFNKReadOnlyAdapter` exposes a local Master FNK checkout
or explicitly mounted snapshot through DiscoveryPort and ProjectDataPort. It does
not clone or fetch a repository, request credentials, execute shell commands, or
write files. Configure the root explicitly; do not point it at a parent directory
containing unrelated data. The adapter excludes vaults, environment files, common
credential directories, private-key formats, symlinks, and files larger than 2 MiB.

Example:

```python
from connectors import ConnectorDescriptor, ConnectorManager
from connectors.adapters import MasterFNKReadOnlyAdapter

manager = ConnectorManager()
manager.register(
    ConnectorDescriptor(
        connector_id="master-fnk",
        display_name="Master FNK",
        capabilities=frozenset({"discovery", "project_data"}),
    ),
    MasterFNKReadOnlyAdapter("/path/to/master-fnk"),
)
resources = manager.invoke("master-fnk", "discovery", "discover")
readme = manager.invoke("master-fnk", "project_data", "read_resource", "README.md")
```

No credentials or tokens are persisted by this package. Future remote adapters
should use the owning service's short-lived, per-service session tokens and must
request only the minimum scopes needed. Do not store passwords in connector config.

## Validation

Run `python -m pytest tests/test_connectors.py -q`. The adapter is intentionally
read-only: there are no upload, delete, write, decrypt, vault, or shell methods.


## Chime read-only watcher

`connectors.adapters.ChimeWatcherAdapter` implements only `EventsResultsPort`
and receives a token broker plus a read-only Chime client through dependency
injection. The adapter requests a fresh, Chime-scoped `SessionToken` for each
read call, rejects expired or timezone-naive expiries, and keeps the token only
in a local variable. It does not store passwords, persist tokens, or expose
payment, transfer, or account-update methods. No Chime login automation,
undocumented endpoint, or credential collection is included; the host must
supply a supported read-only client and token broker.

Example wiring (the broker and client are supplied by the host application):

```python
from connectors import ConnectorDescriptor, ConnectorManager
from connectors.adapters import ChimeWatcherAdapter

manager = ConnectorManager()
manager.register(
    ConnectorDescriptor(
        connector_id="chime-watcher",
        display_name="Chime watcher",
        capabilities=frozenset({"events_results"}),
    ),
    ChimeWatcherAdapter(token_broker, chime_read_only_client),
)
events = manager.invoke("chime-watcher", "events_results", "list_events")
```

### Transaction approval boundary

The Chime watcher remains read-only. If a separately approved transaction
adapter is added later, read-only remains the default and every individual
payment or transfer must require a fresh, explicit user YES tied to the exact
transaction details. That approval is single-use and expires immediately after
completion, decline, cancellation, or failure. No standing, reusable, or
automatic transaction approval is permitted. No transaction execution is
implemented by this watcher.
