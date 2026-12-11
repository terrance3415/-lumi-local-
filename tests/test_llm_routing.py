"""Routing policy: local-first, owner private server, and no implicit public cloud."""
import config
import llm


def test_local_mode_is_forced(monkeypatch):
    monkeypatch.setattr(config, "PRIVATE_SERVER_URL", "http://owner.example/v1")
    monkeypatch.setattr(llm, "local_up", lambda: False)
    assert llm.route("hello", "local")[0] == "local"


def test_auto_prefers_local(monkeypatch):
    monkeypatch.setattr(llm, "local_up", lambda: True)
    monkeypatch.setattr(config, "PRIVATE_SERVER_URL", "http://owner.example/v1")
    assert llm.route("hello", "auto")[0] == "local"


def test_auto_uses_only_configured_private_server_when_local_down(monkeypatch):
    monkeypatch.setattr(llm, "local_up", lambda: False)
    monkeypatch.setattr(config, "PRIVATE_SERVER_URL", "http://owner.example/v1")
    monkeypatch.setattr(config, "ALLOW_THIRD_PARTY_CLOUD", False)
    assert llm.route("hello", "auto")[0] == "private_server"


def test_auto_does_not_silently_use_third_party_cloud(monkeypatch):
    monkeypatch.setattr(llm, "local_up", lambda: False)
    monkeypatch.setattr(config, "PRIVATE_SERVER_URL", "")
    monkeypatch.setattr(config, "ALLOW_THIRD_PARTY_CLOUD", False)
    monkeypatch.setattr(config, "cloud_config", lambda: {"name": "openai"})
    monkeypatch.setattr(llm, "is_online", lambda: True)
    assert llm.route("hello", "auto")[0] == "local"


def test_private_server_mode_requires_configured_url(monkeypatch):
    monkeypatch.setattr(config, "PRIVATE_SERVER_URL", "")
    monkeypatch.setattr(config, "ALLOW_THIRD_PARTY_CLOUD", False)
    assert llm.route("hello", "private_server")[0] == "local"


def test_legacy_cloud_mode_normalizes_to_private_server():
    assert config.normalize_mode("cloud") == "private_server"
