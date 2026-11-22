"""Tests for presence tracking and opted-in known-peer auto-connect."""

from __future__ import annotations

import asyncio
import socket
import time
from pathlib import Path

from app.core.appcore import AppCore
from app.core.identity import new_identity
from app.core.vault import Peer, Vault
from app.protocol.states import ConnState


class _Connected:
    state = ConnState.CONNECTED

    async def wait_connected(self):
        return None


class _Dialer:
    def __init__(self) -> None:
        self.attempted: list[Peer] = []
        self.connections: dict[str, _Connected] = {}

    def connection_for(self, fingerprint_display: str):
        return self.connections.get(fingerprint_display)

    async def connect(self, peer: Peer):
        self.attempted.append(peer)
        connection = _Connected()
        self.connections[peer.fingerprint_display] = connection
        return connection


def _peer(alias: str) -> Peer:
    identity = new_identity(alias)
    return Peer(
        alias=identity.alias,
        x25519_pub=identity.x25519_pub,
        ed25519_pub=identity.ed25519_pub,
        host="192.0.2.10",
        port=41337,
    )


def test_auto_connect_only_targets_saved_peers(tmp_path):
    core = AppCore()
    core.vault = Vault.create(tmp_path / "vault.json", new_identity("Local"), None)
    core.vault.update_settings(auto_connect_enabled=True)
    core.dialer = _Dialer()
    core.listener = None
    known_peer = _peer("Known")
    unknown_peer = _peer("Unknown")
    core.vault.add_peer(known_peer)

    async def observe_beacons() -> None:
        core._on_peer_seen(unknown_peer, "192.0.2.11", b"")
        core._on_peer_seen(known_peer, "192.0.2.12", b"")
        await asyncio.sleep(0)
        assert (
            core.peer_presence_state(known_peer.fingerprint_display)
            == "connected"
        )
        core._auto_connect_suppressed.add(known_peer.fingerprint_display)
        core.dialer.connections.clear()
        core._on_peer_seen(known_peer, "192.0.2.12", b"")
        await asyncio.sleep(0)

    asyncio.run(observe_beacons())

    assert len(core.dialer.attempted) == 1
    assert (
        core.dialer.attempted[0].fingerprint_display
        == known_peer.fingerprint_display
    )
    assert core.dialer.attempted[0].host == "192.0.2.12"
    assert core.peer_presence_state(known_peer.fingerprint_display) == "available"
    assert core.peer_presence_state(unknown_peer.fingerprint_display) == "available"
    core._presence_seen_at[unknown_peer.fingerprint_display] = time.monotonic() - 7
    assert core.peer_presence_state(unknown_peer.fingerprint_display) == "offline"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _spin_until(qapp, condition, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return False


def _start_core(alias: str, port: int, home: Path, monkeypatch) -> AppCore:
    monkeypatch.setenv("HANDSHAKE_HOME", str(home))
    home.mkdir()
    core = AppCore()
    core.start()
    core.onboard(alias, None)
    core.update_settings(listen_port=port)
    return core


def test_auto_connects_to_added_peer_from_lan_presence(
    qapp, tmp_path, monkeypatch
):
    alice_port = _free_port()
    bob_port = _free_port()
    while bob_port == alice_port:
        bob_port = _free_port()
    alice = _start_core("Alice", alice_port, tmp_path / "alice", monkeypatch)
    bob = _start_core("Bob", bob_port, tmp_path / "bob", monkeypatch)
    try:
        alice.add_peer(bob.export_card_json(), "127.0.0.1", bob_port, None)
        bob.add_peer(alice.export_card_json(), "127.0.0.1", alice_port, None)

        alice.update_settings(presence_enabled=True)
        bob.update_settings(auto_connect_enabled=True)

        assert _spin_until(
            qapp,
            lambda: bob.is_connected(alice.identity.fingerprint_display),
            timeout=12,
        )
    finally:
        for core in (alice, bob):
            core.stop()
            if core.archive is not None:
                core.archive.close()
