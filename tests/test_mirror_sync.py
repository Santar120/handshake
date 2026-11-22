"""Event-driven message synchronization between trusted mirror devices."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.core.appcore import AppCore, _shared_state_signing_bytes
from app.core.archive import Archive
from app.core.crypto import b64_encode
from app.core.identity import new_identity
from app.core.vault import TrustedMirror, Vault
from app.net.dialer import Dialer
from app.net.listener import Listener
from app.protocol.messages import TYPE_SYNC_STATE, Envelope
from app.protocol.states import ConnState
from conftest import spin_until


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _configure_core(
    core: AppCore,
    vault: Vault,
    archive_path: Path,
    listen_port: int,
) -> None:
    core.vault = vault
    core.archive = Archive(vault._key, archive_path)
    core.dialer = Dialer(
        vault.identity,
        on_message=core._on_message,
        on_state=core._on_state,
        on_closed=core._on_closed,
        device_id=vault.settings.device_id,
        device_signing_key=bytes.fromhex(vault.settings.device_signing_key),
        device_listen_port=listen_port,
        trusted_mirror_lookup=core._trusted_mirror_by_id,
    )
    core.listener = Listener(
        vault.identity,
        core._lookup_peer,
        on_message=core._on_message,
        on_state=core._on_state,
        on_closed=core._on_closed,
        device_id=vault.settings.device_id,
        device_signing_key=bytes.fromhex(vault.settings.device_signing_key),
        device_listen_port=listen_port,
        trusted_mirror_lookup=core._trusted_mirror_by_id,
    )
    core._run(core.listener.start("127.0.0.1", listen_port))


def test_message_event_syncs_and_is_acknowledged(qapp, tmp_path: Path):
    identity = new_identity("Alice")
    peer_identity = new_identity("Bob")
    port_a = _free_port()
    port_b = _free_port()
    while port_a == port_b:
        port_b = _free_port()

    vault_a = Vault.create(tmp_path / "a.json", identity, None)
    vault_b = Vault.create(tmp_path / "b.json", identity, None)
    vault_b.settings.primary_device_id = vault_a.settings.device_id
    vault_a.settings.trusted_mirrors = [
        TrustedMirror(
            device_id=vault_b.settings.device_id,
            label="Mirror B",
            fingerprint_display=identity.fingerprint_display,
            device_public_key=vault_b.settings.device_public_key,
            host="127.0.0.1",
            port=port_b,
        )
    ]
    vault_b.settings.trusted_mirrors = [
        TrustedMirror(
            device_id=vault_a.settings.device_id,
            label="Mirror A",
            fingerprint_display=identity.fingerprint_display,
            device_public_key=vault_a.settings.device_public_key,
            host="127.0.0.1",
            port=port_a,
        )
    ]
    vault_a.save()
    vault_b.save()

    core_a = AppCore()
    core_b = AppCore()
    core_a.start()
    core_b.start()
    _configure_core(core_a, vault_a, tmp_path / "archive-a", port_a)
    _configure_core(core_b, vault_b, tmp_path / "archive-b", port_b)

    try:
        peer_fp = peer_identity.fingerprint_display
        message_a = Envelope.text(identity.fingerprint_display, 1, "hello from A")
        message_b = Envelope.text(identity.fingerprint_display, 2, "hello from B")
        assert core_a.archive.append(peer_fp, message_a.__dict__)
        assert core_b.archive.append(peer_fp, message_b.__dict__)
        core_a._queue_message_sync(peer_fp, message_a)
        core_b._queue_message_sync(peer_fp, message_b)

        assert spin_until(
            qapp,
            lambda: len(core_a.archive.load(peer_fp)) == 2
            and len(core_b.archive.load(peer_fp)) == 2
            and not core_a.archive.pending_sync_events(vault_b.settings.device_id)
            and not core_b.archive.pending_sync_events(vault_a.settings.device_id),
        )
        assert {
            entry["payload"]["text"] for entry in core_a.archive.load(peer_fp)
        } == {"hello from A", "hello from B"}
        assert {
            entry["payload"]["text"] for entry in core_b.archive.load(peer_fp)
        } == {"hello from A", "hello from B"}
        assert core_a.archive.pending_sync_events(vault_b.settings.device_id) == []
        assert core_b.archive.pending_sync_events(vault_a.settings.device_id) == []

        peer_card = peer_identity.to_card(port=41337, address="127.0.0.1")
        core_a.add_peer(peer_card, "127.0.0.1", 41337, None)
        assert spin_until(
            qapp,
            lambda: core_b.vault.find_peer_by_fingerprint(
                peer_identity.fingerprint
            )
            is not None,
        )
        with pytest.raises(ValueError, match="primary mirror device"):
            core_b.add_peer(peer_card, "127.0.0.1", 41337, None)
        with pytest.raises(ValueError, match="primary mirror device"):
            core_b.remove_peer(peer_identity.fingerprint_display)

        core_a.remove_peer(peer_identity.fingerprint_display)
        assert spin_until(
            qapp,
            lambda: core_b.vault.find_peer_by_fingerprint(
                peer_identity.fingerprint
            )
            is None,
        )

        core_a.update_settings(
            shared_settings=["archive_enabled"], archive_enabled=False
        )
        assert spin_until(
            qapp,
            lambda: core_b.vault.settings.shared_settings
            == ["archive_enabled"]
            and core_b.vault.settings.archive_enabled is False,
        )
        with pytest.raises(ValueError, match="shared settings"):
            core_b.update_settings(archive_enabled=True)
    finally:
        core_a.stop()
        core_b.stop()
        core_a.archive.close()
        core_b.archive.close()


def test_revocation_propagates_and_disconnects_removed_mirror(qapp, tmp_path: Path):
    identity = new_identity("Alice")
    ports = []
    while len(ports) < 3:
        port = _free_port()
        if port not in ports:
            ports.append(port)

    vaults = [
        Vault.create(tmp_path / f"{name}.json", identity, None)
        for name in ("a", "b", "c")
    ]
    vault_a, vault_b, vault_c = vaults
    vault_b.settings.primary_device_id = vault_a.settings.device_id
    vault_c.settings.primary_device_id = vault_a.settings.device_id

    def mirror(vault: Vault, label: str, port: int) -> TrustedMirror:
        return TrustedMirror(
            device_id=vault.settings.device_id,
            label=label,
            fingerprint_display=identity.fingerprint_display,
            device_public_key=vault.settings.device_public_key,
            host="127.0.0.1",
            port=port,
        )

    mirror_a = mirror(vault_a, "Primary", ports[0])
    mirror_b = mirror(vault_b, "Mirror B", ports[1])
    mirror_c = mirror(vault_c, "Mirror C", ports[2])
    vault_a.settings.trusted_mirrors = [mirror_b, mirror_c]
    vault_b.settings.trusted_mirrors = [mirror_a, mirror_c]
    vault_c.settings.trusted_mirrors = [mirror_a, mirror_b]
    for vault in vaults:
        vault.save()

    cores = [AppCore() for _ in vaults]
    for core in cores:
        core.start()
    core_a, core_b, core_c = cores
    for core, vault, name, port in zip(
        cores, vaults, ("a", "b", "c"), ports
    ):
        _configure_core(core, vault, tmp_path / f"archive-{name}", port)

    try:
        class ActiveConnection:
            def __init__(self, device_id: str) -> None:
                self.remote_device_id = device_id
                self.state = ConnState.CONNECTED
                self.close_reason = None

            async def close(self, reason: str) -> None:
                self.close_reason = reason
                core_c.listener._conns.pop(id(self), None)

        active_connection = ActiveConnection(vault_b.settings.device_id)
        core_c.listener._conns[id(active_connection)] = active_connection

        core_a.update_settings(trusted_mirrors=[mirror_c])
        assert spin_until(
            qapp,
            lambda: vault_b.settings.device_id
            in vault_c.settings.revoked_mirror_ids
            and all(
                item.device_id != vault_b.settings.device_id
                for item in vault_c.settings.trusted_mirrors
            )
            and active_connection.close_reason == "mirror revoked"
        )
        with pytest.raises(ValueError, match="manage mirror trust"):
            core_c.update_settings(
                trusted_mirrors=[mirror_a, mirror_b]
            )
        with pytest.raises(ValueError, match="manage mirror trust"):
            core_c.update_settings(mirror_pairing_key="not-allowed")

        core_a.update_settings(trusted_mirrors=[mirror_b, mirror_c])
        assert spin_until(
            qapp,
            lambda: vault_b.settings.device_id
            not in vault_c.settings.revoked_mirror_ids
            and any(
                item.device_id == vault_b.settings.device_id
                for item in vault_c.settings.trusted_mirrors
            ),
        )
        assert spin_until(
            qapp,
            lambda: not core_a.archive.pending_sync_events(
                vault_b.settings.device_id
            )
            and not core_a.archive.pending_sync_events(
                vault_c.settings.device_id
            )
            and not core_a._sync_session_tasks
            and not core_b._sync_session_tasks
            and not core_c._sync_session_tasks,
        )
    finally:
        for core in cores:
            core.stop()
        for core in cores:
            if core.archive is not None:
                core.archive.close()


def test_shared_state_requires_primary_signature(tmp_path: Path):
    identity = new_identity("Alice")
    primary = Vault.create(tmp_path / "primary.json", identity, None)
    mirror = Vault.create(tmp_path / "mirror.json", identity, None)
    mirror.settings.primary_device_id = primary.settings.device_id
    mirror.settings.trusted_mirrors = [
        TrustedMirror(
            device_id=primary.settings.device_id,
            label="Primary device",
            fingerprint_display=identity.fingerprint_display,
            device_public_key=primary.settings.device_public_key,
        )
    ]
    core = AppCore()
    core.vault = mirror
    primary_entry = mirror.settings.trusted_mirrors[0]
    snapshot = Envelope(
        type=TYPE_SYNC_STATE,
        sender=identity.fingerprint_display,
        seq=1,
        ts=1.0,
        payload={
            "author_device_id": primary.settings.device_id,
            "peers": [],
            "shared_settings": [],
            "values": {},
            "mirrors": [primary_entry.to_dict()],
            "revoked_mirror_ids": [],
        },
    )
    signature = Ed25519PrivateKey.from_private_bytes(
        bytes.fromhex(primary.settings.device_signing_key)
    ).sign(_shared_state_signing_bytes(snapshot.__dict__))
    snapshot.payload["signature"] = b64_encode(signature)

    assert core._parse_shared_state_snapshot(snapshot.__dict__) is not None
    tampered = {
        **snapshot.__dict__,
        "payload": {
            **snapshot.payload,
            "revoked_mirror_ids": ["f" * 32],
        },
    }
    assert core._parse_shared_state_snapshot(tampered) is None
