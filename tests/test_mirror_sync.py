"""Event-driven message synchronization between trusted mirror devices."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from app.core.appcore import AppCore
from app.core.archive import Archive
from app.core.identity import new_identity
from app.core.vault import TrustedMirror, Vault
from app.net.dialer import Dialer
from app.net.listener import Listener
from app.protocol.messages import Envelope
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
