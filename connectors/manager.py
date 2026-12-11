"""Connector registry and capability-checked port dispatch."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .interfaces import (
    ConnectorDescriptor, ConnectorState, DiscoveryPort, EventsResultsPort,
    JobControlPort, PaymentPort, ProjectDataPort, PROTOCOL_VERSION,
)


class ConnectorError(RuntimeError):
    """Base connector error."""


class ConnectorNotFound(ConnectorError):
    pass


class PortUnavailable(ConnectorError):
    pass


@dataclass
class _Registration:
    descriptor: ConnectorDescriptor
    adapter: object
    state: ConnectorState = ConnectorState.REGISTERED


_PORTS = {
    "discovery": DiscoveryPort,
    "project_data": ProjectDataPort,
    "job_control": JobControlPort,
    "events_results": EventsResultsPort,
    "payments": PaymentPort,
}


class ConnectorManager:
    """Owns adapters; callers can only invoke declared ports."""

    def __init__(self) -> None:
        self._connectors: dict[str, _Registration] = {}

    def register(self, descriptor: ConnectorDescriptor, adapter: object) -> None:
        if descriptor.protocol_version != PROTOCOL_VERSION:
            raise ValueError(f"Unsupported protocol: {descriptor.protocol_version}")
        if not descriptor.connector_id or descriptor.connector_id in self._connectors:
            raise ValueError("connector_id must be non-empty and unique")
        actual = frozenset(name for name, port in _PORTS.items() if isinstance(adapter, port))
        requested = descriptor.capabilities or actual
        if not requested <= actual:
            missing = sorted(requested - actual)
            raise TypeError(f"Adapter does not implement declared ports: {missing}")
        normalized = ConnectorDescriptor(
            connector_id=descriptor.connector_id,
            display_name=descriptor.display_name,
            protocol_version=descriptor.protocol_version,
            capabilities=requested,
            metadata=dict(descriptor.metadata),
        )
        self._connectors[descriptor.connector_id] = _Registration(normalized, adapter)

    def set_state(self, connector_id: str, state: ConnectorState) -> None:
        self._get(connector_id).state = state

    def describe(self) -> list[dict[str, Any]]:
        return [{
            "descriptor": reg.descriptor,
            "state": reg.state,
        } for reg in self._connectors.values()]

    def invoke(self, connector_id: str, port_name: str, method: str, *args: Any, **kwargs: Any) -> Any:
        reg = self._get(connector_id)
        if reg.state == ConnectorState.DISABLED:
            raise PortUnavailable(f"Connector {connector_id!r} is disabled")
        port = _PORTS.get(port_name)
        if port is None or port_name not in reg.descriptor.capabilities:
            raise PortUnavailable(f"Port {port_name!r} is not granted to {connector_id!r}")
        if method.startswith("_") or not callable(getattr(port, method, None)):
            raise PortUnavailable(f"Method {method!r} is not part of port {port_name!r}")
        return getattr(reg.adapter, method)(*args, **kwargs)

    def _get(self, connector_id: str) -> _Registration:
        try:
            return self._connectors[connector_id]
        except KeyError as exc:
            raise ConnectorNotFound(connector_id) from exc
