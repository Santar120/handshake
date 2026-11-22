"""LAN peer discovery and opt-in UDP broadcast presence.

The service can listen without announcing. Announcing is separately enabled
for manual discovery or opted-in local-network presence. Beacons are a
pre-connection channel only; they do not open the encrypted data connection.
Manual discovery can prompt the user to add a newly seen peer.

No new dependencies: plain UDP broadcast driven by the asyncio loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from typing import Callable

from ..core.crypto import b64_decode, b64_encode
from ..core.identity import PeerIdentity

log = logging.getLogger(__name__)

DISCOVERY_MAGIC = "HANDSHAKE-DISCOVERY v1"
DEFAULT_CHANNEL_PORT = 41339
# A small range of channel ports. Each instance binds the first free port in
# the range but announces on *all* of them, so two instances on the same
# machine (or any LAN) can always hear each other even when the primary port
# is already taken.
DEFAULT_CHANNEL_PORTS = (41339, 41340, 41341, 41342)
DEFAULT_BROADCAST_ADDR = "255.255.255.255"
DEFAULT_ANNOUNCE_INTERVAL = 2.0
DEFAULT_DURATION = 120.0  # seconds; auto-stop after this long


class Discovery:
    """Runs on the asyncio loop. Announces the local identity and listens for
    other Handshake instances on the LAN.

    ``on_peer_seen(peer, source_ip, beacon)`` is invoked for every valid
    beacon. ``on_discovered(peer, source_ip, beacon)`` is invoked once per
    peer until ``reset_seen``; its raw beacon is a parseable identity card the
    UI can hand to ``add_peer`` after user confirmation.
    """

    def __init__(
        self,
        identity,
        on_discovered: Callable[[PeerIdentity, str, bytes], None],
        advertised_port: int,
        advertised_address: str = "",
        channel_port: int | None = None,
        broadcast_addr: str = DEFAULT_BROADCAST_ADDR,
        announce_interval: float = DEFAULT_ANNOUNCE_INTERVAL,
        on_peer_seen: Callable[[PeerIdentity, str, bytes], None] | None = None,
        announce_enabled: bool = True,
    ) -> None:
        self._identity = identity
        self._on_discovered = on_discovered
        self._on_peer_seen = on_peer_seen
        self._advertised_port = int(advertised_port)
        self._advertised_address = advertised_address
        # ``channel_port=None`` (the default) uses the shared port range so
        # several instances on one machine can run discovery at once; an
        # explicit port (including 0 for an ephemeral one) restricts to it.
        self._ports: tuple[int, ...] = (
            DEFAULT_CHANNEL_PORTS if channel_port is None else (channel_port,)
        )
        self._broadcast_addr = broadcast_addr
        self._announce_interval = announce_interval
        self._announce_enabled = announce_enabled

        self._sock: socket.socket | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: list[asyncio.Task] = []
        self._announce_task: asyncio.Task | None = None
        self._seen: dict[str, PeerIdentity] = {}
        self._beacon: bytes = b""
        self._own_fp = identity.fingerprint_display

    @property
    def port(self) -> int:
        """The actual bound channel port (useful when channel_port=0)."""
        if self._sock is not None:
            return self._sock.getsockname()[1]
        return self._ports[0]

    def _build_beacon(self) -> bytes:
        doc = {
            "magic": DISCOVERY_MAGIC,
            "alias": self._identity.alias,
            "x25519": b64_encode(self._identity.x25519_pub),
            "ed25519": b64_encode(self._identity.ed25519_pub),
            "fingerprint": self._own_fp,
            "port": self._advertised_port,
        }
        if self._advertised_address:
            doc["address"] = self._advertised_address
        return json.dumps(doc, separators=(",", ":")).encode("utf-8")

    async def start(self) -> None:
        if self._sock is not None:
            return
        self._loop = asyncio.get_running_loop()
        self._beacon = self._build_beacon()

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # Bind the first free port in the range so multiple instances on the
        # same machine can run discovery simultaneously.
        last_err: OSError | None = None
        for port in self._ports:
            try:
                sock.bind(("0.0.0.0", port))
                break
            except OSError as exc:
                last_err = exc
        else:
            sock.close()
            raise OSError(
                f"all discovery ports in use: {', '.join(map(str, self._ports))}"
            ) from last_err
        self._sock = sock

        self._tasks = [asyncio.create_task(self._receive_loop())]
        if self._announce_enabled:
            self._start_announcing()
        log.info("discovery started on port %s", self.port)

    async def set_announcing(self, enabled: bool) -> None:
        self._announce_enabled = bool(enabled)
        if self._sock is None:
            return
        if self._announce_enabled:
            self._start_announcing()
        elif self._announce_task is not None:
            task = self._announce_task
            self._announce_task = None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._tasks.remove(task)

    async def reset_seen(self) -> None:
        self._seen.clear()

    def _start_announcing(self) -> None:
        if self._announce_task is None:
            task = asyncio.create_task(self._announce_loop())
            self._announce_task = task
            self._tasks.append(task)

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        self._announce_task = None
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        log.info("discovery stopped")

    async def _announce_loop(self) -> None:
        assert self._loop is not None and self._sock is not None
        while True:
            # Announce on every port in the range so instances bound to any
            # of them (e.g. a second instance on this machine) hear us.
            for port in self._ports:
                try:
                    await self._loop.sock_sendto(
                        self._sock, self._beacon, (self._broadcast_addr, port)
                    )
                except Exception as exc:
                    log.debug("discovery announce failed: %s", exc)
            await asyncio.sleep(self._announce_interval)

    async def _receive_loop(self) -> None:
        assert self._loop is not None and self._sock is not None
        while True:
            try:
                # sock_recvfrom returns (data, (host, port)) — we need the
                # source IP to know where the peer is reachable.
                data, addr = await self._loop.sock_recvfrom(self._sock, 65536)
            except (ConnectionResetError, OSError):
                break  # socket closed
            self._handle_beacon(data, addr[0])

    def _handle_beacon(self, data: bytes, source_ip: str) -> None:
        try:
            doc = json.loads(data.decode("utf-8"))
            if doc.get("magic") != DISCOVERY_MAGIC:
                return
            peer = PeerIdentity(
                alias=doc["alias"],
                x25519_pub=b64_decode(doc["x25519"]),
                ed25519_pub=b64_decode(doc["ed25519"]),
                port=int(doc.get("port", 0)) or None,
                address=doc.get("address") or None,
            )
            # Verify the fingerprint matches the public keys (tamper check).
            if peer.fingerprint_display != doc.get("fingerprint"):
                return
            if peer.fingerprint_display == self._own_fp:
                return  # our own echo
            if self._on_peer_seen is not None:
                self._on_peer_seen(peer, source_ip, data)
            if peer.fingerprint_display not in self._seen:
                self._seen[peer.fingerprint_display] = peer
                self._on_discovered(peer, source_ip, data)
        except Exception as exc:
            log.debug("discovery: bad beacon from %s: %s", source_ip, exc)
