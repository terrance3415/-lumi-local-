"""Read-only Chime activity watcher.

The adapter deliberately accepts injected token-broker and read-only client
interfaces. It does not implement or expose payment, transfer, or account-write
operations, and it never persists session tokens.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol

from ..interfaces import ConnectorEvent, ResourceContent


@dataclass(frozen=True)
class SessionToken:
    """Short-lived service token; repr intentionally omits the secret."""
    access_token: str = field(repr=False)
    expires_at: datetime


class SessionTokenBroker(Protocol):
    def acquire(self, service: str) -> SessionToken: ...


class ChimeReadOnlyClient(Protocol):
    def list_events(self, *, access_token: str, after: str | None = None) -> list[ConnectorEvent]: ...
    def get_result(self, *, access_token: str, result_id: str) -> ResourceContent: ...


class ChimeWatcherAdapter:
    """EventsResultsPort-only adapter for Chime activity observation.

    A fresh Chime-scoped session token is acquired for each read operation.
    The token is held only in a local variable for the duration of that call.
    """

    SERVICE = "chime"

    def __init__(self, token_broker: SessionTokenBroker, client: ChimeReadOnlyClient) -> None:
        self._token_broker = token_broker
        self._client = client

    def list_events(self, after: str | None = None) -> list[ConnectorEvent]:
        token = self._fresh_token()
        return self._client.list_events(access_token=token.access_token, after=after)

    def get_result(self, result_id: str) -> ResourceContent:
        token = self._fresh_token()
        return self._client.get_result(access_token=token.access_token, result_id=result_id)

    def _fresh_token(self) -> SessionToken:
        token = self._token_broker.acquire(self.SERVICE)
        if not isinstance(token, SessionToken):
            raise TypeError("Token broker must return a SessionToken")
        if not token.access_token:
            raise ValueError("Token broker returned an empty session token")
        if token.expires_at.tzinfo is None:
            raise ValueError("Session token expiry must be timezone-aware")
        if token.expires_at <= datetime.now(timezone.utc):
            raise PermissionError("Chime session token is expired")
        return token
