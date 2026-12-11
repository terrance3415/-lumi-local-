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
