from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.core.crypto import fingerprint_display
from app.core.partition import PartitionQuotaExceeded, PartitionStore
from app.core.appcore import AppCore
from app.core.identity import new_identity
from app.core.vault import Peer, Vault
from app.protocol.messages import (
    CTL_FILE_ACCEPT,
    CTL_FILE_CHUNK,
    CTL_FILE_COMPLETE,
    CTL_FILE_OFFER,
    CTL_PARTITION_FETCH,
    CTL_PARTITION_LIST,
    Envelope,
)
from app.core.crypto import b64_decode


PEER = fingerprint_display(b"\x00" * 20)


def test_partition_encrypts_files_and_normalizes_fingerprint(tmp_path: Path):
    source = tmp_path / "secret.txt"
    source.write_bytes(b"partition contents")
    store = PartitionStore(b"k" * 32, tmp_path / "partitions")

    entry = store.add_file(PEER, source, quota_bytes=100)

    blob = next((tmp_path / "partitions").rglob(f"{entry.file_id}.blob"))
    assert b"partition contents" not in blob.read_bytes()
    assert store.list_files(PEER.replace(" ", "-")) == [entry]
    assert store.read_file(PEER, entry.file_id) == b"partition contents"


def test_partition_quota_requires_explicit_eviction(tmp_path: Path):
    store = PartitionStore(b"k" * 32, tmp_path / "partitions")
    first = tmp_path / "first.bin"
    second = tmp_path / "second.bin"
    first.write_bytes(b"1234")
    second.write_bytes(b"5678")
    original = store.add_file(PEER, first, quota_bytes=4)

    with pytest.raises(PartitionQuotaExceeded) as error:
        store.add_file(PEER, second, quota_bytes=4)

    assert error.value.required_bytes == 4
    assert [entry.file_id for entry in error.value.candidates] == [original.file_id]
    replacement = store.add_file(
        PEER,
        second,
        quota_bytes=4,
        evict_ids={original.file_id},
    )
    assert store.list_files(PEER) == [replacement]
    assert store.read_file(PEER, replacement.file_id) == b"5678"
    with pytest.raises(FileNotFoundError):
        store.read_file(PEER, original.file_id)


def test_appcore_gates_partition_files_on_per_chat_opt_in(
    qapp, tmp_path: Path
):
    core = AppCore()
    identity = new_identity("Peer")
    peer = Peer(
        alias=identity.alias,
        x25519_pub=identity.x25519_pub,
        ed25519_pub=identity.ed25519_pub,
        host="127.0.0.1",
        port=41338,
    )
    core.vault = Vault.create(
        tmp_path / "vault.json", new_identity("Alice"), None
    )
    core.vault.add_peer(peer)
    core.partition_store = PartitionStore(None, tmp_path / "partitions")
    source = tmp_path / "local.txt"
    source.write_text("local partition item", encoding="utf-8")

    with pytest.raises(ValueError, match="not enabled"):
        core.partition_files(peer.fingerprint_display)

    core.set_chat_partition_settings(
        peer.fingerprint_display, True, 1024**2, None
    )
    entry = core.add_partition_file(peer.fingerprint_display, source)
    assert core.read_partition_file(peer.fingerprint_display, entry.file_id) == (
        b"local partition item"
    )


def test_appcore_validates_remote_partition_listing(qapp, tmp_path: Path):
    core = AppCore()
    peer_identity = new_identity("Peer")
    peer = Peer(
        alias=peer_identity.alias,
        x25519_pub=peer_identity.x25519_pub,
        ed25519_pub=peer_identity.ed25519_pub,
        host="127.0.0.1",
        port=41338,
    )
    core.vault = Vault.create(
        tmp_path / "vault.json", new_identity("Alice"), None
    )
    core.vault.add_peer(peer)
    core.set_chat_partition_settings(
        peer.fingerprint_display, True, 1024, None
    )
    received = []
    core.partition_listing_received.connect(
        lambda fingerprint, listing: received.append((fingerprint, listing))
    )
    entry = {
        "file_id": "a" * 32,
        "name": "photo.png",
        "size": 20,
        "sha256": "b" * 64,
        "added_at": 1.0,
    }
    valid = Envelope.control(
        peer.fingerprint_display,
        0,
        CTL_PARTITION_LIST,
        enabled=True,
        files=[entry],
    )
    core._handle_partition_control(peer.fingerprint_display, valid)
    assert received == [
        (
            peer.fingerprint_display,
            {"enabled": True, "files": [entry]},
        )
    ]

    errors = []
    core.error.connect(errors.append)
    invalid = Envelope.control(
        peer.fingerprint_display,
        0,
        CTL_PARTITION_LIST,
        enabled=True,
        files=[{**entry, "name": "../secret"}],
    )
    core._handle_partition_control(peer.fingerprint_display, invalid)
    assert errors == ["received an invalid Partition file entry"]


def test_enabled_peer_answers_listing_with_local_partition_metadata(
    qapp, tmp_path: Path
):
    class Connection:
        def __init__(self):
            self.sent = []

        async def send_envelope(self, envelope):
            self.sent.append(envelope)

    core = AppCore()
    peer_identity = new_identity("Peer")
    peer = Peer(
        alias=peer_identity.alias,
        x25519_pub=peer_identity.x25519_pub,
        ed25519_pub=peer_identity.ed25519_pub,
        host="127.0.0.1",
        port=41338,
    )
    core.vault = Vault.create(
        tmp_path / "vault.json", new_identity("Alice"), None
    )
    core.vault.add_peer(peer)
    core.set_chat_partition_settings(
        peer.fingerprint_display, True, 1024, None
    )
    core.partition_store = PartitionStore(None, tmp_path / "partitions")
    source = tmp_path / "share.txt"
    source.write_text("available", encoding="utf-8")
    stored = core.add_partition_file(peer.fingerprint_display, source)
    connection = Connection()
    core._connection_for = lambda _fingerprint: connection

    request = Envelope.control(
        peer.fingerprint_display, 0, "partition_list_request"
    )

    async def dispatch():
        core._handle_partition_control(peer.fingerprint_display, request)
        await asyncio.sleep(0)

    asyncio.run(dispatch())

    assert len(connection.sent) == 1
    response = connection.sent[0]
    assert response.payload["subtype"] == CTL_PARTITION_LIST
    assert response.payload["enabled"] is True
    assert response.payload["files"][0]["file_id"] == stored.file_id


def test_partition_fetch_becomes_recipient_approved_direct_transfer(
    qapp, tmp_path: Path
):
    class Connection:
        def __init__(self):
            self.sent = []

        async def send_envelope(self, envelope):
            self.sent.append(envelope)

    core = AppCore()
    peer_identity = new_identity("Peer")
    peer = Peer(
        alias=peer_identity.alias,
        x25519_pub=peer_identity.x25519_pub,
        ed25519_pub=peer_identity.ed25519_pub,
        host="127.0.0.1",
        port=41338,
    )
    core.vault = Vault.create(
        tmp_path / "vault.json", new_identity("Alice"), None
    )
    core.vault.add_peer(peer)
    core.set_chat_partition_settings(
        peer.fingerprint_display, True, 1024**2, None
    )
    core.partition_store = PartitionStore(None, tmp_path / "partitions")
    source = tmp_path / "fetch.txt"
    expected = b"partition data" * 6000
    source.write_bytes(expected)
    stored = core.add_partition_file(peer.fingerprint_display, source)
    connection = Connection()
    core._connection_for = lambda _fingerprint: connection

    async def transfer_offer():
        request = Envelope.control(
            peer.fingerprint_display,
            0,
            CTL_PARTITION_FETCH,
            file_id=stored.file_id,
        )
        core._handle_partition_control(peer.fingerprint_display, request)
        await asyncio.sleep(0.01)

    asyncio.run(transfer_offer())
    offer = connection.sent[0]
    assert offer.payload["subtype"] == CTL_FILE_OFFER
    transfer_id = offer.payload["transfer_id"]
    assert offer.payload["name"] == source.name

    async def accept_and_send():
        accepted = Envelope.control(
            peer.fingerprint_display,
            0,
            CTL_FILE_ACCEPT,
            transfer_id=transfer_id,
        )
        core._handle_file_control(peer.fingerprint_display, accepted)
        await asyncio.sleep(0.01)

    asyncio.run(accept_and_send())
    chunks = [
        envelope
        for envelope in connection.sent
        if envelope.payload["subtype"] == CTL_FILE_CHUNK
    ]
    assert b"".join(
        b64_decode(envelope.payload["data"]) for envelope in chunks
    ) == expected
    assert connection.sent[-1].payload["subtype"] == CTL_FILE_COMPLETE
