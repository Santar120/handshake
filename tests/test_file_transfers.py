"""Tests for encrypted direct file-transfer control handling."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

from app.core.appcore import AppCore
from app.core.crypto import b64_encode
from app.core.identity import new_identity
from app.core.vault import Vault
from app.protocol.messages import (
    CTL_FILE_CHUNK,
    CTL_FILE_COMPLETE,
    CTL_FILE_ERROR,
    CTL_FILE_OFFER,
    CTL_FILE_RESUME,
    Envelope,
)

PEER_FP = "AAAA BBBB CCCC DDDD EEEE FFFF GGGG HHHH"
TRANSFER_ID = "abcdefghijklmnopqrstuv"


class _FakeConnection:
    def __init__(self) -> None:
        self.sent: list[Envelope] = []

    async def send_envelope(self, envelope: Envelope) -> None:
        self.sent.append(envelope)


def _core(tmp_path: Path) -> tuple[AppCore, _FakeConnection]:
    core = AppCore()
    core.vault = Vault.create(
        tmp_path / "vault.json", new_identity("Alice"), None
    )
    connection = _FakeConnection()
    core._connection_for = lambda _fp: connection  # type: ignore[method-assign]
    core._run = asyncio.run  # type: ignore[method-assign]
    return core, connection


def test_direct_file_offer_accept_and_integrity_checked_download(qapp, tmp_path):
    core, connection = _core(tmp_path)
    data = b"small encrypted-channel transfer"
    offer = Envelope.control(
        PEER_FP,
        1,
        CTL_FILE_OFFER,
        transfer_id=TRANSFER_ID,
        name="note.txt",
        size=len(data),
    )
    offers: list[dict] = []
    core.file_offer_received.connect(lambda _fp, details: offers.append(details))
    core._handle_file_control(PEER_FP, offer)

    destination_dir = tmp_path / "downloads"
    destination_dir.mkdir()
    destination = destination_dir / "note.txt"
    core.accept_file(PEER_FP, TRANSFER_ID, destination)
    assert connection.sent[-1].payload["subtype"] == "file_accept"

    core._handle_file_control(
        PEER_FP,
        Envelope.control(
            PEER_FP,
            2,
            CTL_FILE_CHUNK,
            transfer_id=TRANSFER_ID,
            index=0,
            data=b64_encode(data),
        ),
    )
    core._handle_file_control(
        PEER_FP,
        Envelope.control(
            PEER_FP,
            3,
            CTL_FILE_COMPLETE,
            transfer_id=TRANSFER_ID,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        ),
    )

    assert offers == [
        {"transfer_id": TRANSFER_ID, "name": "note.txt", "size": len(data)}
    ]
    assert destination.read_bytes() == data
    assert not list(destination_dir.glob("*.part"))


def test_paused_file_offer_retries_when_peer_reconnects(qapp, tmp_path):
    core, connection = _core(tmp_path)
    source = tmp_path / "retry.bin"
    source.write_bytes(b"retry")
    core._outgoing_files[TRANSFER_ID] = {
        "peer": PEER_FP,
        "path": source,
        "name": source.name,
        "size": source.stat().st_size,
        "status": "paused",
    }

    async def reconnect():
        core._loop = asyncio.get_running_loop()
        core._on_state(PEER_FP, "connected")
        await asyncio.sleep(0)

    asyncio.run(reconnect())

    assert len(connection.sent) == 1
    assert connection.sent[0].payload["subtype"] == CTL_FILE_OFFER
    assert connection.sent[0].payload["transfer_id"] == TRANSFER_ID
    assert core._outgoing_files[TRANSFER_ID]["status"] == "active"


def test_cancel_outgoing_transfer_notifies_peer_and_clears_state(
    qapp, tmp_path
):
    core, connection = _core(tmp_path)
    core._outgoing_files[TRANSFER_ID] = {
        "peer": PEER_FP,
        "path": tmp_path / "source.bin",
        "name": "source.bin",
        "size": 1,
        "status": "active",
    }

    core.cancel_file_transfer(PEER_FP, TRANSFER_ID)

    assert TRANSFER_ID not in core._outgoing_files
    assert connection.sent[-1].payload == {
        "subtype": CTL_FILE_ERROR,
        "transfer_id": TRANSFER_ID,
        "reason": "Transfer canceled by sender",
    }


def test_interrupted_transfer_resumes_from_received_chunk(qapp, tmp_path):
    sender, _first_connection = _core(tmp_path / "sender")
    receiver, receiver_connection = _core(tmp_path / "receiver")
    source = tmp_path / "resume.bin"
    data = b"r" * (64 * 1024 + 3)
    source.write_bytes(data)
    destination_dir = tmp_path / "downloads"
    destination_dir.mkdir()
    destination = destination_dir / source.name

    transfer_id = sender.send_file(PEER_FP, source)
    first_offer = next(
        conn.sent[0]
        for conn in [sender._connection_for(PEER_FP)]
        if conn.sent
    )
    receiver._handle_file_control(PEER_FP, first_offer)
    receiver.accept_file(PEER_FP, transfer_id, destination)
    receiver._handle_file_control(
        PEER_FP,
        Envelope.control(
            PEER_FP,
            1,
            CTL_FILE_CHUNK,
            transfer_id=transfer_id,
            index=0,
            data=b64_encode(data[: 64 * 1024]),
        ),
    )
    receiver._on_closed(PEER_FP, "connection lost")
    sender._on_closed(PEER_FP, "connection lost")
    assert receiver._incoming_files[transfer_id]["paused"] is True

    retry_connection = _FakeConnection()
    sender._connection_for = lambda _fp: retry_connection  # type: ignore[method-assign]
    asyncio.run(sender._retry_paused_file_offers(PEER_FP))
    retry_offer = retry_connection.sent[-1]
    receiver._handle_file_control(PEER_FP, retry_offer)
    resume = receiver_connection.sent[-1]
    assert resume.payload["subtype"] == CTL_FILE_RESUME
    assert resume.payload["next_index"] == 1

    async def send_remaining():
        sender._handle_file_control(PEER_FP, resume)
        await asyncio.sleep(0.01)

    asyncio.run(send_remaining())
    for envelope in retry_connection.sent[1:]:
        receiver._handle_file_control(PEER_FP, envelope)
    assert destination.read_bytes() == data


def test_invalid_file_name_is_not_offered(qapp, tmp_path):
    core, _ = _core(tmp_path)
    offers: list[dict] = []
    core.file_offer_received.connect(lambda _fp, details: offers.append(details))

    core._handle_file_control(
        PEER_FP,
        Envelope.control(
            PEER_FP,
            1,
            CTL_FILE_OFFER,
            transfer_id=TRANSFER_ID,
            name="../outside.txt",
            size=1,
        ),
    )

    assert offers == []
    assert TRANSFER_ID not in core._incoming_file_offers


def test_send_file_offers_metadata_then_sends_chunks_and_digest(
    qapp, tmp_path
):
    core, connection = _core(tmp_path)
    peer = new_identity("Bob")
    peer_fp = peer.fingerprint_display
    source = tmp_path / "attachment.bin"
    data = b"x" * (64 * 1024 + 3)
    source.write_bytes(data)

    transfer_id = core.send_file(peer_fp, source)
    assert connection.sent[0].payload["subtype"] == "file_offer"
    assert connection.sent[0].payload["size"] == len(data)

    asyncio.run(core._send_file_contents(transfer_id))

    chunks = [
        envelope
        for envelope in connection.sent
        if envelope.payload.get("subtype") == "file_chunk"
    ]
    assert [envelope.payload["index"] for envelope in chunks] == [0, 1]
    assert connection.sent[-1].payload == {
        "subtype": CTL_FILE_COMPLETE,
        "transfer_id": transfer_id,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    assert transfer_id in core._outgoing_files
    core._handle_file_control(
        peer_fp,
        Envelope.control(
            peer_fp, 2, CTL_FILE_COMPLETE, transfer_id=transfer_id, ack=True
        ),
    )
    assert transfer_id not in core._outgoing_files


def test_wrong_file_digest_discards_partial_download(qapp, tmp_path):
    core, _ = _core(tmp_path)
    data = b"content"
    destination_dir = tmp_path / "downloads"
    destination_dir.mkdir()
    destination = destination_dir / "note.txt"
    core._incoming_file_offers[TRANSFER_ID] = {
        "peer": PEER_FP,
        "name": "note.txt",
        "size": len(data),
    }
    core.accept_file(PEER_FP, TRANSFER_ID, destination)
    core._receive_file_chunk(
        PEER_FP,
        TRANSFER_ID,
        {"index": 0, "data": b64_encode(data)},
    )

    core._complete_incoming_file(
        PEER_FP,
        TRANSFER_ID,
        {"size": len(data), "sha256": "0" * 64},
    )

    assert not destination.exists()
    assert not list(destination_dir.iterdir())
    assert TRANSFER_ID not in core._incoming_files
