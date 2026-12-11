from pathlib import Path

import pytest

from connectors import ConnectorDescriptor, ConnectorManager, ConnectorState
from connectors.adapters import MasterFNKReadOnlyAdapter
from connectors.manager import PortUnavailable


def test_master_fnk_adapter_lists_and_reads_without_mutating(tmp_path: Path):
    (tmp_path / "README.md").write_text("Master FNK project")
    (tmp_path / "vault.enc").write_bytes(b"never expose")
    (tmp_path / ".env").write_text("TOKEN=secret")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("Read-only guide")
    adapter = MasterFNKReadOnlyAdapter(tmp_path)
    assert {item.name for item in adapter.discover()} == {"README.md", "docs"}
    assert adapter.read_resource("docs/guide.md").content == b"Read-only guide"
    assert (tmp_path / "docs" / "guide.md").read_text() == "Read-only guide"


def test_master_fnk_adapter_blocks_traversal_and_sensitive_reads(tmp_path: Path):
    outside = tmp_path.parent / "outside-secret.txt"
    outside.write_text("secret")
    (tmp_path / "vault.enc").write_text("secret")
    adapter = MasterFNKReadOnlyAdapter(tmp_path)
    with pytest.raises(PermissionError):
        adapter.read_resource("../outside-secret.txt")
    with pytest.raises(PermissionError):
        adapter.read_resource("vault.enc")


def test_manager_dispatches_only_granted_ports(tmp_path: Path):
    manager = ConnectorManager()
    manager.register(ConnectorDescriptor(
        connector_id="master-fnk", display_name="Master FNK",
        capabilities=frozenset({"discovery", "project_data"}),
    ), MasterFNKReadOnlyAdapter(tmp_path))
    assert manager.invoke("master-fnk", "discovery", "discover") == []
    with pytest.raises(PortUnavailable):
        manager.invoke("master-fnk", "project_data", "write_resource", "x", b"bad")
    manager.set_state("master-fnk", ConnectorState.DISABLED)
    with pytest.raises(PortUnavailable):
        manager.invoke("master-fnk", "discovery", "discover")


def test_manager_rejects_unimplemented_capabilities(tmp_path: Path):
    manager = ConnectorManager()
    with pytest.raises(TypeError):
        manager.register(ConnectorDescriptor(
            connector_id="bad", display_name="Bad",
            capabilities=frozenset({"job_control"}),
        ), MasterFNKReadOnlyAdapter(tmp_path))


from datetime import datetime, timedelta, timezone

from connectors import EventsResultsPort
from connectors.adapters.chime_watcher import ChimeWatcherAdapter, SessionToken


class _FakeTokenBroker:
    def __init__(self, token=None):
        self.token = token or SessionToken("temporary-test-token", datetime.now(timezone.utc) + timedelta(minutes=2))
        self.services = []

    def acquire(self, service):
        self.services.append(service)
        return self.token


class _FakeChimeClient:
    def __init__(self):
        self.calls = []

    def list_events(self, *, access_token, after=None):
        self.calls.append(("list_events", access_token, after))
        from connectors.interfaces import ConnectorEvent
        return [ConnectorEvent("evt-1", "account_activity", {"read_only": True})]

    def get_result(self, *, access_token, result_id):
        self.calls.append(("get_result", access_token, result_id))
        from connectors.interfaces import ResourceContent
        return ResourceContent(result_id, b"read-only-result", "application/octet-stream")


def test_chime_watcher_is_events_results_only_and_uses_fresh_service_token():
    broker = _FakeTokenBroker()
    client = _FakeChimeClient()
    adapter = ChimeWatcherAdapter(broker, client)

    assert isinstance(adapter, EventsResultsPort)
    assert adapter.list_events(after="cursor-1")[0].event_id == "evt-1"
    assert adapter.get_result("result-1").content == b"read-only-result"
    assert broker.services == ["chime", "chime"]
    assert [call[0] for call in client.calls] == ["list_events", "get_result"]
    assert all(call[1] == "temporary-test-token" for call in client.calls)
    assert not hasattr(adapter, "send_payment")
    assert not hasattr(adapter, "transfer")
    assert not hasattr(adapter, "update_account")


def test_chime_watcher_rejects_expired_or_naive_session_tokens():
    client = _FakeChimeClient()
    expired = SessionToken("expired-token", datetime.now(timezone.utc) - timedelta(seconds=1))
    with pytest.raises(PermissionError):
        ChimeWatcherAdapter(_FakeTokenBroker(expired), client).list_events()
    naive = SessionToken("naive-token", datetime.now() + timedelta(minutes=2))
    with pytest.raises(ValueError):
        ChimeWatcherAdapter(_FakeTokenBroker(naive), client).list_events()
    assert client.calls == []
