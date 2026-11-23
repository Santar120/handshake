"""Unit tests for app.core.vault (create/open, PIN, peers, settings)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.crypto import VaultError
from app.core.identity import new_identity
from app.core.vault import Peer, Settings, TrustedMirror, Vault


def _peer(alias: str = "Peer") -> Peer:
    idn = new_identity(alias)
    return Peer(
        alias=idn.alias,
        x25519_pub=idn.x25519_pub,
        ed25519_pub=idn.ed25519_pub,
        host="127.0.0.1",
        port=41337,
    )


def test_create_and_open_with_pin(tmp_path: Path):
    path = tmp_path / "vault.json"
    idn = new_identity("Alice")
    Vault.create(path, idn, "123456")
    assert path.exists()

    opened = Vault.open(path, "123456")
    assert opened.identity.alias == "Alice"
    assert opened.has_pin is True
    assert opened._key is not None


def test_open_wrong_pin_fails(tmp_path: Path):
    path = tmp_path / "vault.json"
    Vault.create(path, new_identity("Alice"), "123456")
    with pytest.raises(VaultError):
        Vault.open(path, "654321")


def test_open_pinless(tmp_path: Path):
    path = tmp_path / "vault.json"
    Vault.create(path, new_identity("Alice"), None)
    opened = Vault.open(path, None)
    assert opened.has_pin is False
    assert opened._key is None


def test_open_migrates_vault_without_device_id(tmp_path: Path):
    path = tmp_path / "vault.json"
    Vault.create(path, new_identity("Alice"), None)
    document = json.loads(path.read_text(encoding="utf-8"))
    document["plain"]["settings"].pop("device_id")
    document["plain"]["settings"].pop("device_signing_key")
    path.write_text(json.dumps(document), encoding="utf-8")

    opened = Vault.open(path, None)

    assert len(opened.settings.device_id) == 32
    assert len(opened.settings.device_signing_key) == 64
    persisted = json.loads(path.read_text(encoding="utf-8"))
    assert persisted["plain"]["settings"]["device_id"] == opened.settings.device_id
    assert (
        persisted["plain"]["settings"]["device_signing_key"]
        == opened.settings.device_signing_key
    )


def test_open_migrates_existing_mirror_primary_id(tmp_path: Path):
    path = tmp_path / "vault.json"
    vault = Vault.create(path, new_identity("Alice"), None)
    primary_device_id = "a" * 32
    vault.settings.trusted_mirrors = [
        TrustedMirror(
            device_id=primary_device_id,
            label="Primary device",
            fingerprint_display=vault.identity.fingerprint_display,
        )
    ]
    vault.save()
    document = json.loads(path.read_text(encoding="utf-8"))
    document["plain"]["settings"].pop("primary_device_id")
    path.write_text(json.dumps(document), encoding="utf-8")

    opened = Vault.open(path, None)

    assert opened.settings.primary_device_id == primary_device_id


def test_create_twice_fails(tmp_path: Path):
    path = tmp_path / "vault.json"
    Vault.create(path, new_identity("Alice"), None)
    with pytest.raises(VaultError):
        Vault.create(path, new_identity("Bob"), None)


def test_add_and_find_peer(tmp_path: Path):
    path = tmp_path / "vault.json"
    vault = Vault.create(path, new_identity("Alice"), None)
    p = _peer("Bob")
    vault.add_peer(p)
    found = vault.find_peer_by_fingerprint(p.fingerprint)
    assert found is not None
    assert found.alias == "Bob"
    # Persisted across reopen.
    reopened = Vault.open(path, None)
    assert reopened.find_peer_by_fingerprint(p.fingerprint) is not None


def test_add_peer_updates_existing(tmp_path: Path):
    path = tmp_path / "vault.json"
    vault = Vault.create(path, new_identity("Alice"), None)
    p = _peer("Bob")
    vault.add_peer(p)
    p2 = Peer(
        alias=p.alias,
        x25519_pub=p.x25519_pub,
        ed25519_pub=p.ed25519_pub,
        host="10.0.0.1",
        port=5555,
    )
    vault.add_peer(p2)
    assert len(vault.peers) == 1
    assert vault.peers[0].host == "10.0.0.1"
    assert vault.peers[0].port == 5555


def test_remove_peer(tmp_path: Path):
    path = tmp_path / "vault.json"
    vault = Vault.create(path, new_identity("Alice"), None)
    p = _peer("Bob")
    vault.add_peer(p)
    vault.remove_peer(p.fingerprint)
    assert vault.find_peer_by_fingerprint(p.fingerprint) is None


def test_update_settings(tmp_path: Path):
    path = tmp_path / "vault.json"
    vault = Vault.create(path, new_identity("Alice"), None)
    vault.update_settings(listen_port=50000, archive_enabled=False)
    assert vault.settings.listen_port == 50000
    assert vault.settings.archive_enabled is False
    with pytest.raises(ValueError):
        vault.update_settings(nope=1)


def test_presence_settings_default_off_and_persist(tmp_path: Path):
    settings = Settings.from_dict({})
    assert settings.presence_enabled is False
    assert settings.auto_connect_enabled is False

    vault = Vault.create(tmp_path / "vault.json", new_identity("Alice"), None)
    vault.update_settings(presence_enabled=True, auto_connect_enabled=True)
    reopened = Vault.open(tmp_path / "vault.json", None)
    assert reopened.settings.presence_enabled is True
    assert reopened.settings.auto_connect_enabled is True

    with pytest.raises(ValueError, match="invalid presence setting"):
        Settings.from_dict({"presence_enabled": 1})
    with pytest.raises(ValueError, match="invalid auto-connect setting"):
        Settings.from_dict({"auto_connect_enabled": "yes"})


def test_per_chat_archive_setting_round_trips_and_validates(tmp_path: Path):
    peer = _peer()
    settings = Settings(chat_archive_enabled={peer.fingerprint_display: False})
    reopened = Settings.from_dict(settings.to_dict())

    assert reopened.chat_archive_enabled == {peer.fingerprint_display: False}
    with pytest.raises(ValueError, match="per-chat archive setting"):
        Settings.from_dict(
            {"chat_archive_enabled": {peer.fingerprint_display: 0}}
        )
    with pytest.raises(ValueError, match="per-chat archive fingerprint"):
        Settings.from_dict(
            {"chat_archive_enabled": {"not-a-fingerprint": True}}
        )


def test_per_chat_partition_settings_round_trip_and_validate():
    peer = _peer()
    settings = Settings(
        chat_partition_settings={
            peer.fingerprint_display: {
                "enabled": True,
                "quota_bytes": 5 * 1024**3,
                "retention_days": None,
            }
        }
    )
    reopened = Settings.from_dict(settings.to_dict())
    assert reopened.chat_partition_settings == settings.chat_partition_settings
    with pytest.raises(ValueError, match="partition quota"):
        Settings.from_dict(
            {
                "chat_partition_settings": {
                    peer.fingerprint_display: {
                        "enabled": True,
                        "quota_bytes": -1,
                        "retention_days": None,
                    }
                }
            }
        )


def test_shared_settings_and_primary_device_persist(tmp_path: Path):
    path = tmp_path / "vault.json"
    vault = Vault.create(path, new_identity("Alice"), None)
    primary_device_id = vault.settings.device_id

    vault.update_settings(
        shared_settings=["archive_enabled", "archive_enabled"],
        archive_enabled=False,
    )
    reopened = Vault.open(path, None)

    assert reopened.settings.primary_device_id == primary_device_id
    assert reopened.settings.shared_settings == ["archive_enabled"]
    assert reopened.settings.archive_enabled is False
    assert reopened.settings.shared_state_version == 0
    with pytest.raises(ValueError, match="invalid shared settings"):
        reopened.update_settings(shared_settings=["listen_port"])


def _core_with_vault(tmp_path: Path, monkeypatch, detected: str):
    """A bare AppCore (no loop) with a vault, and a stubbed detect_lan_ip."""
    from app.core import appcore as appcore_mod
    from app.core.appcore import AppCore

    monkeypatch.setattr(appcore_mod, "detect_lan_ip", lambda: detected)
    core = AppCore.__new__(AppCore)  # skip __init__ (no Qt/loop needed)
    core.vault = Vault.create(tmp_path / "vault.json", new_identity("Alice"), None)
    return core


def test_ensure_lan_ip_fills_empty(tmp_path: Path, monkeypatch):
    core = _core_with_vault(tmp_path, monkeypatch, "192.168.1.42")
    assert core.vault.settings.lan_ip == ""
    core._ensure_lan_ip()
    assert core.vault.settings.lan_ip == "192.168.1.42"


def test_ensure_lan_ip_never_overwrites(tmp_path: Path, monkeypatch):
    core = _core_with_vault(tmp_path, monkeypatch, "192.168.1.42")
    core.vault.update_settings(lan_ip="10.0.0.9")
    core._ensure_lan_ip()
    assert core.vault.settings.lan_ip == "10.0.0.9"


def test_ensure_lan_ip_keeps_empty_when_detection_fails(tmp_path: Path, monkeypatch):
    core = _core_with_vault(tmp_path, monkeypatch, "")
    core._ensure_lan_ip()
    assert core.vault.settings.lan_ip == ""


def test_rotate_identity(tmp_path: Path):
    path = tmp_path / "vault.json"
    vault = Vault.create(path, new_identity("Alice"), None)
    old_fp = vault.identity.fingerprint
    new_id = new_identity("Alice")
    vault.rotate_identity(new_id)
    assert vault.identity.fingerprint != old_fp
