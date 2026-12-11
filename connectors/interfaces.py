"""Versioned, capability-oriented connector contracts.

Adapters implement only the ports they are explicitly granted. The contracts
intentionally contain no generic shell, upload, delete, or arbitrary-write API.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Protocol, runtime_checkable

PROTOCOL_VERSION = "lumi-connector/1"


class ConnectorState(str, Enum):
    REGISTERED = "registered"
    READY = "ready"
    DEGRADED = "degraded"
    DISABLED = "disabled"


@dataclass(frozen=True)
class ConnectorDescriptor:
    connector_id: str
    display_name: str
    protocol_version: str = PROTOCOL_VERSION
    capabilities: frozenset[str] = field(default_factory=frozenset)
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Resource:
    resource_id: str
    name: str
    kind: str
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ResourceContent:
    resource_id: str
    content: bytes
    media_type: str = "application/octet-stream"
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Job:
    job_id: str
    state: str
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ConnectorEvent:
    event_id: str
    event_type: str
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PaymentApproval:
    """Single-use approval bound to one exact payment request.

    The host UI must construct this only after the user explicitly approves
    the displayed amount, currency, and description. Never persist approvals.
    """
    approval_id: str
    amount_minor: int
    currency: str
    description: str
    approved_at: float
    expires_at: float
    payment_method_types: tuple[str, ...] = ("card",)


@runtime_checkable
class DiscoveryPort(Protocol):
    def discover(self) -> list[Resource]: ...


@runtime_checkable
class ProjectDataPort(Protocol):
    def list_resources(self, parent_id: str | None = None) -> list[Resource]: ...
    def read_resource(self, resource_id: str) -> ResourceContent: ...


@runtime_checkable
class JobControlPort(Protocol):
    def get_job(self, job_id: str) -> Job: ...
    def list_jobs(self) -> list[Job]: ...


@runtime_checkable
class EventsResultsPort(Protocol):
    def list_events(self, after: str | None = None) -> list[ConnectorEvent]: ...
    def get_result(self, result_id: str) -> ResourceContent: ...


@runtime_checkable
class PaymentPort(Protocol):
    """Narrow payment operations; no refunds, transfers, or bank access."""
    def create_checkout_session(
        self, *, amount_minor: int, currency: str, description: str,
        success_url: str, cancel_url: str, approval: PaymentApproval,
    ) -> Mapping[str, Any]: ...

    def get_payment_status(self, session_id: str) -> Mapping[str, Any]: ...

    def verify_webhook(self, payload: bytes, signature: str) -> Mapping[str, Any]: ...
