"""Dialer: initiates outbound connections to configured peers."""

from __future__ import annotations

import asyncio
import logging
from typing import Callable

from ..core.identity import Identity
from ..core.vault import Peer, TrustedMirror
from .connection import DIAL_TIMEOUT, PeerConnection

log = logging.getLogger(__name__)

OnMessage = Callable[[str, object], None]
OnState = Callable[[str, str], None]
OnClosed = Callable[[str, str | None], None]


class Dialer:
    """Dials peers by host:port and runs them as PeerConnections in the
    "dialer" role."""

    def __init__(
        self,
        identity: Identity,
        *,
        on_message: OnMessage | None = None,
        on_state: OnState | None = None,
        on_closed: OnClosed | None = None,
        device_id: str | None = None,
        device_signing_key: bytes | None = None,
        device_listen_port: int | None = None,
        trusted_mirror_lookup: Callable[[str], TrustedMirror | None] | None = None,
    ) -> None:
        self._identity = identity
        self._on_message = on_message
        self._on_state = on_state
        self._on_closed = on_closed
        self._device_id = device_id
        self._device_signing_key = device_signing_key
        self._device_listen_port = device_listen_port
        self._trusted_mirror_lookup = trusted_mirror_lookup
        self._conns: dict[str, PeerConnection] = {}  # by peer fp display
        self._tasks: set[asyncio.Task] = set()

    def connection_for(self, peer_fp_display: str) -> PeerConnection | None:
        return self._conns.get(peer_fp_display)

    @property
    def connections(self) -> list[PeerConnection]:
        return list(self._conns.values())

    async def connect(self, peer: Peer) -> PeerConnection:
        """Dial a peer. Raises on dial timeout / handshake failure."""
        existing = self._conns.get(peer.fingerprint_display)
        if existing is not None and existing.state.value == "connected":
            return existing

        return await self._connect(peer)

    async def connect_mirror(
        self, host: str, port: int, pairing_key: str, device_id: str
    ) -> PeerConnection:
        """Dial a primary without requiring its identity card in advance."""
        peer = Peer(
            alias="Primary device",
            x25519_pub=bytes(32),
            ed25519_pub=bytes(32),
            host=host,
            port=port,
            psk=pairing_key,
        )
        return await self._connect(
            peer,
            allow_unknown_peer=True,
            mirror_device_id=device_id,
        )

    async def _connect(
        self,
        peer: Peer,
        *,
        allow_unknown_peer: bool = False,
        mirror_device_id: str | None = None,
    ) -> PeerConnection:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(peer.host, peer.port), timeout=DIAL_TIMEOUT
        )
        conn = PeerConnection(
            reader,
            writer,
            identity=self._identity,
            role="dialer",
            peer=peer,
            allow_unknown_peer=allow_unknown_peer,
            mirror_device_id=mirror_device_id,
            device_id=self._device_id,
            device_signing_key=self._device_signing_key,
            device_listen_port=self._device_listen_port,
            trusted_mirror_lookup=self._trusted_mirror_lookup,
            on_message=self._make_msg_cb(peer),
            on_state=self._make_state_cb(peer),
            on_closed=self._make_closed_cb(peer),
        )
        self._conns[peer.fingerprint_display] = conn
        task = asyncio.create_task(self._run(conn, peer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return conn

    async def disconnect(self, peer_fp_display: str) -> None:
        conn = self._conns.get(peer_fp_display)
        if conn is None:
            conn = next(
                (
                    current
                    for current in self._conns.values()
                    if current.peer is not None
                    and current.peer.fingerprint_display == peer_fp_display
                ),
                None,
            )
        if conn is not None:
            await conn.close("user disconnected")

    async def stop(self) -> None:
        for conn in list(self._conns.values()):
            await conn.close("dialer stopped")
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks.clear()

    def _make_msg_cb(self, peer: Peer):
        def cb(env) -> None:
            if self._on_message:
                self._on_message(peer.fingerprint_display, env)

        return cb

    def _make_state_cb(self, peer: Peer):
        def cb(state) -> None:
            if self._on_state:
                self._on_state(peer.fingerprint_display, state.value)

        return cb

    def _make_closed_cb(self, peer: Peer):
        def cb(reason: str | None) -> None:
            self._conns.pop(peer.fingerprint_display, None)
            if self._on_closed:
                self._on_closed(peer.fingerprint_display, reason)

        return cb

    async def _run(self, conn: PeerConnection, peer: Peer) -> None:
        try:
            await conn.run()
        finally:
            for fingerprint, current in list(self._conns.items()):
                if current is conn:
                    self._conns.pop(fingerprint, None)
