"""AppCore: the bridge between the asyncio networking layer and the Qt UI.

Runs a dedicated asyncio event loop on a background thread. The UI talks
to it through Qt signals (thread-safe) and coroutine-wrapping helper
methods. All state (vault, archive, listener, dialer) lives here.
"""

from __future__ import annotations

import asyncio
import binascii
import hashlib
import json
import logging
import math
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from PySide6.QtCore import QObject, Signal

from ..core.addresses import best_address, detect_lan_ip
from ..core.archive import Archive
from ..core.crypto import (
    HandshakeError,
    b64_decode,
    b64_encode,
    fingerprint_parse,
)
from ..core.identity import Identity, PeerIdentity, new_identity, parse_card
from ..core.partition import PartitionEntry, PartitionStore
from ..core.paths import archive_dir, vault_path
from ..core.vault import (
    DEFAULT_LISTEN_PORT,
    Peer,
    SHAREABLE_SETTINGS,
    Settings,
    TrustedMirror,
    Vault,
    VaultError,
)
from ..net.dialer import Dialer
from ..net.discovery import Discovery
from ..net.listener import Listener
from ..protocol.messages import (
    CTL_MIRROR,
    CTL_MIRROR_REQUEST,
    CTL_SYNC_ACK,
    CTL_SYNC_DONE,
    CTL_SYNC_EVENT,
    CTL_SYNC_REQUEST,
    CTL_FILE_ACCEPT,
    CTL_FILE_CHUNK,
    CTL_FILE_COMPLETE,
    CTL_FILE_ERROR,
    CTL_FILE_OFFER,
    CTL_FILE_REJECT,
    CTL_FILE_RESUME,
    CTL_PARTITION_LIST,
    CTL_PARTITION_LIST_REQUEST,
    CTL_PARTITION_FETCH,
    CTL_PARTITION_FETCH_ERROR,
    CTL_MEDIA_HANGUP,
    TYPE_CONTROL,
    TYPE_MEDIA,
    TYPE_SYNC_STATE,
    TYPE_TEXT,
    Envelope,
    MEDIA_VOICE,
    MEDIA_VIDEO,
    VOICE_PROFILE,
    media_env_profiles,
    media_env_types,
)
from ..protocol.states import ConnState

log = logging.getLogger(__name__)

MAX_DIRECT_FILE_BYTES = 100 * 1024 * 1024
FILE_CHUNK_BYTES = 64 * 1024
MAX_PENDING_FILE_OFFERS = 8

# Video-call codec profile (Phase 7, video): VP8 at a deliberately small
# 320×180 @ 10 fps, ~512 kbps — a face-to-face chat call, not a video stream.
VIDEO_PROFILE = "vp8/320x180@10fps/512k"

# Per-type codec profiles advertised in media offer/answer envelopes.
_MEDIA_PROFILES = {MEDIA_VOICE: VOICE_PROFILE, MEDIA_VIDEO: VIDEO_PROFILE}


def _profiles_for(media: list[str]) -> dict[str, str]:
    """The codec profile for each media type in ``media`` (skipping any we
    don't have a profile for)."""
    return {t: _MEDIA_PROFILES[t] for t in media if t in _MEDIA_PROFILES}


def _primary_media(media: list[str]) -> str:
    """The legacy single ``type`` field: voice if offered, else the first
    type present (used only so a voice-only peer reading the old field
    still gets a sensible default)."""
    if MEDIA_VOICE in media:
        return MEDIA_VOICE
    return media[0] if media else MEDIA_VOICE


def _shared_state_signing_bytes(message: dict) -> bytes:
    payload = {
        key: value
        for key, value in message["payload"].items()
        if key != "signature"
    }
    signed_message = {
        "type": message["type"],
        "sender": message["sender"],
        "seq": message["seq"],
        "ts": message["ts"],
        "group": message.get("group"),
        "id": message["id"],
        "payload": payload,
    }
    return json.dumps(
        signed_message, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _is_device_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 32
        and all(character in "0123456789abcdef" for character in value)
    )


def _is_message_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 22
        and all(
            character
            in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
            for character in value
        )
    )


class AppCore(QObject):
    # -- signals (emitted from the loop thread; Qt marshals to UI thread) --
    state_changed = Signal(str, str)  # peer_fp_display, state
    message_received = Signal(str, object)  # peer_fp_display, Envelope
    connection_lost = Signal(str, str)  # peer_fp_display, reason
    error = Signal(str)  # human-readable error
    # LAN discovery: (alias, fingerprint_display, host, port, beacon_text)
    peer_discovered = Signal(str, str, str, int, str)
    peers_changed = Signal()
    presence_changed = Signal(str)
    settings_changed = Signal()
    discovery_stopped = Signal()
    # A peer sent us its identity bundle (add-device mirror). Source fp display.
    mirror_received = Signal(str)
    # An unconfigured device authenticated with the mirror key and asks permission.
    mirror_requested = Signal(str)
    file_offer_received = Signal(str, object)
    file_transfer_updated = Signal(str, str, str)
    partition_listing_received = Signal(str, object)
    # Voice calls (Phase 7). call_state_changed: (peer_fp_display, state)
    # where state is one of "offered" / "in_call" / "ended".
    call_state_changed = Signal(str, str)
    # Video calls (Phase 7). call_video_changed: (peer_fp_display, on) —
    # emitted when video is trimmed off a live call (or the call ends), so
    # the UI can grey out / hide the video pane without a state change.
    call_video_changed = Signal(str, bool)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

        self.vault: Vault | None = None
        self.archive: Archive | None = None
        self.partition_store: PartitionStore | None = None
        self.listener: Listener | None = None
        self.dialer: Dialer | None = None
        self.discovery: Discovery | None = None
        self._discovery_timer: threading.Timer | None = None
        self._manual_discovery_active = False
        self._presence_seen_at: dict[str, float] = {}
        self._auto_connect_attempted_at: dict[str, float] = {}
        self._auto_connect_suppressed: set[str] = set()
        self._auto_connect_tasks: set[asyncio.Task] = set()
        self._inactivity_lock: threading.Timer | None = None
        self._stopped = False
        # (source_fp_display, bundle_text) when a mirror is awaiting confirm.
        self._pending_mirror: tuple[str, str] | None = None
        self._pending_mirror_source_device_id: str | None = None
        self._pending_mirror_source_device_public_key: str | None = None
        self._pending_mirror_source_host: str | None = None
        self._pending_mirror_source_port: int | None = None
        self._mirror_auth_peers: set[str] = set()
        self._mirror_request_device_ids: dict[str, str] = {}
        self._mirror_request_device_public_keys: dict[str, str] = {}
        self._mirror_request_addresses: dict[str, tuple[str, int]] = {}
        self._mirror_setup_listen_port: int | None = None
        self._mirror_setup_device_id: str | None = None
        self._mirror_setup_signing_key: bytes | None = None
        self._mirror_setup_primary_host: str | None = None
        self._mirror_setup_primary_port: int | None = None
        # Active calls, keyed by peer fingerprint display. Value is a small
        # dict: {"state": ..., "initiator": bool, "muted": bool,
        # "codec": OpusCodec|None, "mic": Microphone|None, "speaker":
        # Speaker|None, "frame_seq": int, "media": [..],
        # "vcodec": Vp8Codec|None, "camera": Camera|None, "vsink":
        # VideoSink|None (remote frames), "lsink": VideoSink|None (local
        # preview frames), "video_seq": int}. Only one call per peer at a
        # time; "media" is the negotiated list of media types carried (a
        # subset of ["voice", "video"]).
        self._calls: dict[str, dict] = {}
        # The audio backend module (default: the real audio_io). Injectable so
        # tests can substitute a fake that never touches real hardware.
        self._audio_mod = None
        # The video backend module (default: the real video_io). Injectable so
        # tests can substitute a fake camera/sink that never touches a webcam.
        self._video_mod = None
        self._mirror_sync_task: asyncio.Task | None = None
        self._mirror_sync_requested = False
        self._mirror_sync_connect_all = False
        self._sync_session_tasks: dict[
            tuple[str, str], asyncio.Task
        ] = {}
        self._sync_ack_waiters: dict[
            tuple[str, str, str], asyncio.Future[None]
        ] = {}
        self._sync_done_waiters: dict[
            tuple[str, str], asyncio.Future[None]
        ] = {}
        self._sync_done_received: set[tuple[str, str]] = set()
        self._outgoing_files: dict[str, dict[str, Any]] = {}
        self._incoming_file_offers: dict[str, dict[str, Any]] = {}
        self._incoming_files: dict[str, dict[str, Any]] = {}

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Start the background event loop thread."""
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=10)

    def stop(self) -> None:
        # Idempotent: the UI's closeEvent and main() both call stop().
        if self._stopped or self._loop is None:
            return
        self._stopped = True
        try:
            self._run(self.shutdown())
        except RuntimeError:
            # Loop already closed (e.g. a second stop) — nothing to do.
            pass
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except RuntimeError:
            pass
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        self._loop.run_forever()
        self._loop.close()

    def _run(self, coro) -> Any:
        """Submit a coroutine to the loop and wait for its result."""
        if self._loop is None:
            raise RuntimeError("AppCore not started")
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=30)

    async def shutdown(self) -> None:
        # Both stop() methods close their connections AND await the
        # per-connection tasks, so nothing is left pending when the loop
        # closes (no "Event loop is closed" / "Task was destroyed" noise).
        if self._mirror_sync_task is not None and not self._mirror_sync_task.done():
            self._mirror_sync_task.cancel()
            await asyncio.gather(self._mirror_sync_task, return_exceptions=True)
        if self._discovery_timer is not None:
            self._discovery_timer.cancel()
            self._discovery_timer = None
        self._manual_discovery_active = False
        for task in self._auto_connect_tasks:
            task.cancel()
        if self._auto_connect_tasks:
            await asyncio.gather(
                *self._auto_connect_tasks, return_exceptions=True
            )
        self._auto_connect_tasks.clear()
        if self.dialer is not None:
            await self.dialer.stop()
        if self.listener is not None:
            await self.listener.stop()
        if self.discovery is not None:
            await self.discovery.stop()
            self.discovery = None
            self.discovery_stopped.emit()
        for transfer_id in list(self._incoming_files):
            self._discard_incoming_file(transfer_id)
        self._outgoing_files.clear()

    # -- onboarding / vault ------------------------------------------------

    def has_vault(self) -> bool:
        return vault_path().exists()

    @property
    def has_pin(self) -> bool:
        """Whether the vault is PIN-protected (live vault, else on-disk)."""
        if self.vault is not None:
            return self.vault.has_pin
        if not self.has_vault():
            return False
        try:
            import json

            doc = json.loads(vault_path().read_text(encoding="utf-8"))
            return bool(doc.get("has_pin"))
        except Exception:
            return False

    def onboard(self, alias: str, pin: str | None) -> Identity:
        """First launch: create identity + vault, start listener."""
        identity = new_identity(alias)
        vault = Vault.create(vault_path(), identity, pin)
        self._adopt_vault(vault)
        return identity

    def start_mirror_setup(self) -> None:
        """Prepare an ephemeral identity for first-run mirror setup.

        This identity is never written to disk; it exists only to complete
        the authenticated channel before the primary's bundle is received.
        """
        identity = new_identity("Temporary mirror device")
        device_settings = Settings()
        self._mirror_setup_listen_port = DEFAULT_LISTEN_PORT
        self._mirror_setup_device_id = device_settings.device_id
        self._mirror_setup_signing_key = bytes.fromhex(
            device_settings.device_signing_key
        )
        self.dialer = Dialer(
            identity,
            on_message=self._on_message,
            on_state=self._on_state,
            on_closed=self._on_closed,
            device_id=self._mirror_setup_device_id,
            device_signing_key=self._mirror_setup_signing_key,
            device_listen_port=self._mirror_setup_listen_port,
        )

    def connect_mirror(self, host: str, port: int, pairing_key: str) -> None:
        """Connect this first-run device to a primary using the pairing key."""
        if self.dialer is None or self.vault is not None:
            raise RuntimeError("mirror setup is not active")
        if self._mirror_setup_device_id is None:
            raise RuntimeError("mirror setup has no device identifier")
        self._mirror_setup_primary_host = host
        self._mirror_setup_primary_port = port
        self._run(
            self.dialer.connect_mirror(
                host, port, pairing_key, self._mirror_setup_device_id
            )
        )

    def cancel_mirror_setup(self) -> None:
        """Close a first-run mirror connection without creating a vault."""
        self.reject_mirror()
        if self.dialer is not None:
            self._run(self.dialer.stop())
            self.dialer = None
        self._mirror_setup_listen_port = None
        self._mirror_setup_device_id = None
        self._mirror_setup_signing_key = None
        self._mirror_setup_primary_host = None
        self._mirror_setup_primary_port = None

    def unlock(self, pin: str | None) -> Identity:
        vault = Vault.open(vault_path(), pin)
        self._adopt_vault(vault)
        return vault.identity

    def verify_pin(self, pin: str | None) -> bool:
        """Check a PIN against the already-unlocked vault (lock screen).

        Does NOT re-open the vault or drop connections. A PIN-less vault
        accepts anything.
        """
        if self.vault is None:
            return False
        if not self.vault.has_pin:
            return True
        if not pin:
            return False
        from .crypto import derive_vault_key

        try:
            key, _ = derive_vault_key(pin, self.vault._salt)
        except Exception:
            return False
        # Re-derive and compare against the live key.
        return key == self.vault._key

    def _adopt_vault(self, vault: Vault) -> None:
        self.vault = vault
        self._presence_seen_at.clear()
        self._auto_connect_attempted_at.clear()
        self._auto_connect_suppressed.clear()
        self.archive = Archive(vault._key)
        self.partition_store = PartitionStore(vault._key)
        self.dialer = Dialer(
            vault.identity,
            on_message=self._on_message,
            on_state=self._on_state,
            on_closed=self._on_closed,
            device_id=vault.settings.device_id,
            device_signing_key=bytes.fromhex(
                vault.settings.device_signing_key
            ),
            device_listen_port=vault.settings.listen_port,
            trusted_mirror_lookup=self._trusted_mirror_by_id,
        )
        self.listener = Listener(
            vault.identity,
            self._lookup_peer,
            on_message=self._on_message,
            on_state=self._on_state,
            on_closed=self._on_closed,
            device_id=vault.settings.device_id,
            device_signing_key=bytes.fromhex(
                vault.settings.device_signing_key
            ),
            device_listen_port=vault.settings.listen_port,
            trusted_mirror_lookup=self._trusted_mirror_by_id,
        )
        self._run(self.listener.start("0.0.0.0", vault.settings.listen_port))
        self._ensure_lan_ip()
        self._sync_discovery_service()
        self._schedule_mirror_sync(connect_all=True)

    def _ensure_lan_ip(self) -> None:
        """Auto-fill the LAN IP on first launch so the Identity Card has a
        usable default address without the user opening Settings.

        Only fills an empty field — a value the user set (or a failed
        detection) is never overwritten. detect_lan_ip() makes no outbound
        network call, so this is safe to run at startup.
        """
        if self.vault is None:
            return
        if self.vault.settings.lan_ip.strip():
            return
        ip = detect_lan_ip()
        if ip:
            self.vault.update_settings(lan_ip=ip)

    def _lookup_peer(self, x25519_pub: bytes, ed25519_pub: bytes) -> Peer | None:
        if self.vault is None:
            return None
        for peer in self.vault.peers:
            if peer.x25519_pub == x25519_pub and peer.ed25519_pub == ed25519_pub:
                return peer
        pairing_key = self.vault.settings.mirror_pairing_key
        if pairing_key:
            peer = Peer(
                alias="New mirror device",
                x25519_pub=x25519_pub,
                ed25519_pub=ed25519_pub,
                host="",
                port=0,
                psk=pairing_key,
            )
            self._mirror_auth_peers.add(peer.fingerprint_display)
            return peer
        return None

    def _trusted_mirror_by_id(self, device_id: str) -> TrustedMirror | None:
        if self.vault is None:
            return None
        return next(
            (
                mirror
                for mirror in self.vault.settings.trusted_mirrors
                if mirror.device_id == device_id
            ),
            None,
        )

    # -- identity ----------------------------------------------------------

    @property
    def identity(self) -> Identity | None:
        return self.vault.identity if self.vault else None

    def advertised_address(self) -> str:
        """The host to put on the Identity Card (custom > public > LAN)."""
        assert self.vault is not None
        return best_address(self.vault.settings)

    def identity_card(self) -> str:
        assert self.identity is not None
        return self.identity.to_card(
            port=self.settings().listen_port,
            address=self.advertised_address() or None,
        )

    def identity_qr_png(self) -> bytes:
        assert self.identity is not None
        return self.identity.to_qr_png(
            port=self.settings().listen_port,
            address=self.advertised_address() or None,
        )

    def rotate_keys(self) -> Identity:
        assert self.vault is not None
        new_id = new_identity(self.vault.identity.alias)
        self.vault.rotate_identity(new_id)
        # Rebuild dialer/listener with the new identity.
        self._run(self.shutdown())
        self._adopt_vault(self.vault)
        return new_id

    # -- peers -------------------------------------------------------------

    def add_peer(self, card_text: str, host: str, port: int, psk: str | None) -> Peer:
        """Parse an Identity Card and store the peer. Raises on bad card."""
        assert self.vault is not None
        if self.vault.settings.device_id != self.vault.settings.primary_device_id:
            raise ValueError("Only the primary mirror device can change shared peers")
        peer_id = parse_card(card_text)
        peer = Peer(
            alias=peer_id.alias,
            x25519_pub=peer_id.x25519_pub,
            ed25519_pub=peer_id.ed25519_pub,
            host=host,
            port=int(port),
            psk=psk or None,
        )
        self.vault.add_peer(peer)
        self._queue_shared_state_snapshot()
        return peer

    def remove_peer(self, fingerprint_display: str) -> None:
        assert self.vault is not None
        if self.vault.settings.device_id != self.vault.settings.primary_device_id:
            raise ValueError("Only the primary mirror device can change shared peers")
        fingerprint = fingerprint_parse(fingerprint_display)
        existed = self.vault.find_peer_by_fingerprint(fingerprint) is not None
        self.vault.remove_peer(fingerprint)
        self._presence_seen_at.pop(fingerprint_display, None)
        self._auto_connect_attempted_at.pop(fingerprint_display, None)
        self._auto_connect_suppressed.discard(fingerprint_display)
        if existed:
            self._queue_shared_state_snapshot()

    def peers(self) -> list[Peer]:
        return list(self.vault.peers) if self.vault else []

    def _queue_shared_state_snapshot(self) -> None:
        if self.vault is None or self.archive is None or self.identity is None:
            return
        settings = self.vault.settings
        if settings.device_id != settings.primary_device_id:
            return
        settings.shared_state_version += 1
        shared_settings = list(settings.shared_settings)
        primary_mirror = TrustedMirror(
            device_id=settings.device_id,
            label="Primary device",
            fingerprint_display=self.identity.fingerprint_display,
            device_public_key=settings.device_public_key,
            host=self.advertised_address() or "",
            port=settings.listen_port,
            trusted_at=0.0,
        )
        mirrors = [
            mirror
            for mirror in settings.trusted_mirrors
            if mirror.device_id != settings.device_id
        ]
        mirrors.append(primary_mirror)
        envelope = Envelope(
            type=TYPE_SYNC_STATE,
            sender=self.identity.fingerprint_display,
            seq=settings.shared_state_version,
            ts=time.time(),
            payload={
                "author_device_id": settings.device_id,
                "peers": [peer.to_dict() for peer in self.vault.peers],
                "shared_settings": shared_settings,
                "values": {
                    name: getattr(settings, name)
                    for name in shared_settings
                },
                "mirrors": [mirror.to_dict() for mirror in mirrors],
                "revoked_mirror_ids": list(settings.revoked_mirror_ids),
            },
        )
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )

        signature = Ed25519PrivateKey.from_private_bytes(
            bytes.fromhex(settings.device_signing_key)
        ).sign(_shared_state_signing_bytes(envelope.__dict__))
        envelope.payload["signature"] = b64_encode(signature)
        self.vault.save()
        device_ids = [
            mirror.device_id for mirror in settings.trusted_mirrors
        ]
        self.archive.queue_sync_event(
            self.identity.fingerprint_display,
            envelope.__dict__,
            device_ids,
        )
        if device_ids:
            self._schedule_mirror_sync()

    # -- LAN discovery -----------------------------------------------------

    def discovery_active(self) -> bool:
        return self._manual_discovery_active

    def start_discovery(self, duration: float = 120.0) -> bool:
        """Start opt-in, time-limited LAN discovery.

        Announces this identity on the LAN and listens for others. Auto-stops
        after ``duration`` seconds (or immediately on shutdown). Returns
        False (and emits ``error``) if the channel port could not be bound.
        """
        assert self.vault is not None
        if self._manual_discovery_active:
            return True
        if self.discovery is not None:
            self._run(self.discovery.reset_seen())
        self._manual_discovery_active = True
        if not self._sync_discovery_service():
            self._manual_discovery_active = False
            return False
        # Time-limited: auto-stop after the given duration.
        if self._discovery_timer is not None:
            self._discovery_timer.cancel()
        self._discovery_timer = threading.Timer(duration, self.stop_discovery)
        self._discovery_timer.daemon = True
        self._discovery_timer.start()
        return True

    def stop_discovery(self) -> None:
        if self._discovery_timer is not None:
            self._discovery_timer.cancel()
            self._discovery_timer = None
        was_active = self._manual_discovery_active
        self._manual_discovery_active = False
        try:
            self._sync_discovery_service()
        except RuntimeError:
            pass  # loop already closed
        if was_active:
            self.discovery_stopped.emit()

    def _sync_discovery_service(self) -> bool:
        if self.vault is None:
            return False
        settings = self.vault.settings
        should_listen = (
            self._manual_discovery_active
            or settings.presence_enabled
            or settings.auto_connect_enabled
        )
        should_announce = (
            self._manual_discovery_active or settings.presence_enabled
        )
        if not should_listen:
            if self.discovery is not None:
                discovery, self.discovery = self.discovery, None
                self._run(discovery.stop())
            return True
        if self.discovery is None:
            discovery = Discovery(
                self.vault.identity,
                on_discovered=self._on_peer_discovered,
                on_peer_seen=self._on_peer_seen,
                advertised_port=settings.listen_port,
                advertised_address=self.advertised_address(),
                announce_enabled=should_announce,
            )
            try:
                self._run(discovery.start())
            except OSError as exc:
                self.error.emit(f"Could not start peer discovery: {exc}")
                return False
            self.discovery = discovery
            return True
        self._run(self.discovery.set_announcing(should_announce))
        return True

    def _on_peer_discovered(self, peer, source_ip: str, beacon: bytes) -> None:
        if not self._manual_discovery_active:
            return
        # Runs on the loop thread; emit a Qt signal for the UI.
        host = source_ip or (peer.address or "")
        port = peer.port or (self.vault.settings.listen_port if self.vault else 0)
        self.peer_discovered.emit(
            peer.alias, peer.fingerprint_display, host, port, beacon.decode("utf-8")
        )

    def _on_peer_seen(self, peer, source_ip: str, beacon: bytes) -> None:
        fingerprint = peer.fingerprint_display
        self._presence_seen_at[fingerprint] = time.monotonic()
        self.presence_changed.emit(fingerprint)
        if (
            self.vault is None
            or not self.vault.settings.auto_connect_enabled
            or fingerprint in self._auto_connect_suppressed
            or self.is_connected(fingerprint)
        ):
            return
        try:
            saved_peer = self.vault.find_peer_by_fingerprint(
                fingerprint_parse(fingerprint)
            )
        except ValueError:
            return
        if saved_peer is None:
            return
        now = time.monotonic()
        if (
            now - self._auto_connect_attempted_at.get(fingerprint, 0.0)
            < 15.0
        ):
            return
        self._auto_connect_attempted_at[fingerprint] = now
        host = source_ip or peer.address or saved_peer.host
        port = peer.port or saved_peer.port
        task = asyncio.create_task(
            self._auto_connect_known_peer(saved_peer, host, port)
        )
        self._auto_connect_tasks.add(task)
        task.add_done_callback(self._auto_connect_tasks.discard)

    async def _auto_connect_known_peer(
        self, saved_peer: Peer, host: str, port: int
    ) -> None:
        if self.dialer is None or self.vault is None:
            return
        fingerprint = saved_peer.fingerprint_display
        if (
            not self.vault.settings.auto_connect_enabled
            or fingerprint in self._auto_connect_suppressed
            or self.is_connected(fingerprint)
        ):
            return
        peer = Peer(
            alias=saved_peer.alias,
            x25519_pub=saved_peer.x25519_pub,
            ed25519_pub=saved_peer.ed25519_pub,
            host=host,
            port=port,
            psk=saved_peer.psk,
        )
        try:
            conn = await self.dialer.connect(peer)
            await conn.wait_connected()
        except (HandshakeError, OSError, asyncio.TimeoutError, ConnectionError) as exc:
            log.info("auto-connect to %s failed: %s", fingerprint, exc)

    def peer_presence_state(self, fingerprint_display: str) -> str:
        if self.is_connected(fingerprint_display):
            return "connected"
        if self.peer_recently_seen(fingerprint_display):
            return "available"
        return "offline"

    def peer_recently_seen(self, fingerprint_display: str) -> bool:
        last_seen = self._presence_seen_at.get(fingerprint_display)
        return last_seen is not None and time.monotonic() - last_seen <= 6.0

    # -- connections -------------------------------------------------------

    def connect(self, fingerprint_display: str) -> None:
        assert self.vault is not None and self.dialer is not None
        try:
            fp = fingerprint_parse(fingerprint_display)
        except ValueError:
            self.error.emit(f"unknown peer: {fingerprint_display}")
            return
        peer = self.vault.find_peer_by_fingerprint(fp)
        if peer is None:
            self.error.emit(f"unknown peer: {fingerprint_display}")
            return
        self._auto_connect_suppressed.discard(peer.fingerprint_display)
        try:
            self._run(self.dialer.connect(peer))
        except (OSError, asyncio.TimeoutError, HandshakeError) as exc:
            self.error.emit(f"connect failed: {exc}")

    def disconnect(self, fingerprint_display: str) -> None:
        self._auto_connect_suppressed.add(fingerprint_display)
        if self.dialer is not None:
            self._run(self.dialer.disconnect(fingerprint_display))
        if self.listener is not None:
            self._run(self.listener.disconnect(fingerprint_display))

    def is_connected(self, fingerprint_display: str) -> bool:
        if self.dialer is not None:
            conn = self.dialer.connection_for(fingerprint_display)
            if conn is not None and conn.state == ConnState.CONNECTED:
                return True
        if self.listener is not None:
            conn = self.listener.connection_for(fingerprint_display)
            if conn is not None and conn.state == ConnState.CONNECTED:
                return True
        return False

    # -- messaging ---------------------------------------------------------

    def send_text(self, fingerprint_display: str, text: str) -> Envelope | None:
        """Send a text message; returns the envelope sent (for local echo)."""
        conn = self._connection_for(fingerprint_display)
        if conn is None:
            self.error.emit("not connected to that peer")
            return None
        assert self.identity is not None
        env = Envelope.text(self.identity.fingerprint_display, 0, text)
        # seq is assigned by the connection
        try:
            self._run(self._send_envelope(conn, env))
        except Exception as exc:
            self.error.emit(f"send failed: {exc}")
            return None
        # Archive our own message too (the sender never receives it back),
        # so the conversation restores with the correct sides on resume.
        if self.archive is not None and self.vault is not None:
            if self.should_archive_chat(fingerprint_display):
                is_new = self.archive.append(fingerprint_display, env.__dict__)
            else:
                is_new = self.archive.mark_sync_seen(env.id)
            if is_new:
                self._queue_message_sync(fingerprint_display, env)
        return env

    def send_screen_share_config(
        self, fingerprint_display: str, enabled: bool, frame_rate: str, bitrate_tier: str
    ) -> Envelope | None:
        """Send a screen share configuration message."""
        conn = self._connection_for(fingerprint_display)
        if conn is None:
            self.error.emit("not connected to that peer")
            return None
        assert self.identity is not None
        env = Envelope.screen_share_config(
            self.identity.fingerprint_display, 0, enabled, frame_rate, bitrate_tier
        )
        # seq is assigned by the connection
        try:
            self._run(self._send_envelope(conn, env))
        except Exception as exc:
            self.error.emit(f"send failed: {exc}")
            return None
        # Archive our own message too (the sender never receives it back),
        # so the conversation restores with the correct sides on resume.
        if self.archive is not None and self.vault is not None:
            if self.should_archive_chat(fingerprint_display):
                is_new = self.archive.append(fingerprint_display, env.__dict__)
            else:
                is_new = self.archive.mark_sync_seen(env.id)
            if is_new:
                self._queue_message_sync(fingerprint_display, env)
        return env

    # -- voice calls (Phase 7) -------------------------------------------
    # Call states, emitted via ``call_state_changed``:
    #   caller:  (none) -> calling -> in_call -> ended
    #   callee:  (none) -> offered -> in_call -> ended   (or -> ended on reject)
    # Threading: the public send_* methods are NON-BLOCKING — they validate
    # on the caller thread and schedule the real work on the asyncio loop via
    # _submit (never .result()-wait from the loop, so nothing deadlocks).
    # Microphone/speaker setup runs on a worker thread (asyncio.to_thread)
    # so the OS mic-permission prompt never freezes the UI or the loop.
    def _audio(self):
        """Return the audio backend module (real ``audio_io`` or an injected
        fake). The real module is imported lazily so the app loads even when
        PyAudio is absent."""
        if self._audio_mod is None:
            from . import audio_io

            self._audio_mod = audio_io
        return self._audio_mod

    def _video(self):
        """Return the video backend module (real ``video_io`` or an injected
        fake). Imported lazily so the app loads even when OpenCV is absent."""
        if self._video_mod is None:
            from . import video_io

            self._video_mod = video_io
        return self._video_mod

    def _media_call_available(self) -> bool:
        """True when the audio backend reports an available PyAudio device."""
        return self._audio().is_available()

    def _video_available(self) -> bool:
        """True when the video backend (OpenCV) is importable."""
        return self._video().is_available()

    def voice_available(self) -> bool:
        """Public: can this device do voice calls (PyAudio present)?"""
        return self._media_call_available()

    def video_available(self) -> bool:
        """Public: can this device do video calls (OpenCV present)?"""
        return self._video_available()

    def call_video_on(self, fp: str) -> bool:
        """Public: is video streaming in the call with ``fp`` (either way)?"""
        call = self._calls.get(fp)
        return bool(call and MEDIA_VIDEO in call.get("media", []))

    def call_media(self, fp: str) -> list[str]:
        """Public: the media types negotiated for the call with ``fp``
        (e.g. ["voice"], ["video"], ["voice", "video"]); empty if no call."""
        call = self._calls.get(fp)
        return list(call["media"]) if call else []

    def call_video_sink(self, fp: str):
        """Public: the call's remote-frame sink (for the UI's video pane),
        or None when the call has no video side."""
        call = self._calls.get(fp)
        if call is None or MEDIA_VIDEO not in call.get("media", []):
            return None
        return call.get("vsink")

    def call_local_video_sink(self, fp: str):
        """Public: the call's local-preview sink (for the UI's self-view
        pane), or None when the call has no video side."""
        call = self._calls.get(fp)
        if call is None or MEDIA_VIDEO not in call.get("media", []):
            return None
        return call.get("lsink")

    def _media_types_available(self) -> list[str]:
        """The media types this device can currently offer (voice/video)."""
        types = []
        if self._media_call_available():
            types.append(MEDIA_VOICE)
        if self._video_available():
            types.append(MEDIA_VIDEO)
        return types

    def call_state(self, fp: str) -> str | None:
        """Public: current call state for ``fp`` (or None if no call)."""
        call = self._calls.get(fp)
        return call["state"] if call else None

    def call_muted(self, fp: str) -> bool:
        """Public: is outbound audio currently muted for ``fp``?"""
        call = self._calls.get(fp)
        return bool(call and call.get("muted"))

    def _submit(self, coro) -> None:
        """Schedule a coroutine on the loop and do NOT wait for it.

        Safe from any thread (UI, loop, or worker): it only schedules.
        (The blocking ``_run`` must never be awaited from the loop thread —
        that would deadlock the loop on itself.) Any exception a submitted
        coroutine raises is logged, so a bug here can never fail a call
        (or a mirror sync, etc.) *silently*.
        """
        if self._loop is None:
            coro.close()
            raise RuntimeError("AppCore not started")
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)

        def _log_failure(f) -> None:
            try:
                exc = f.exception()
            except Exception:
                return  # cancelled or not yet finished
            if exc is not None:
                log.exception("submitted coroutine failed: %r", exc)

        fut.add_done_callback(_log_failure)

    def _start_call(self, fp: str, *, initiator: bool, state: str,
                    media: list[str]) -> bool:
        """Bring up capture/playback for a call with ``fp`` in ``state``.

        ``media`` is the negotiated list of media types (a subset of
        ["voice", "video"]) this call will carry. Returns True on success
        (and does not emit — the caller decides the signal). Idempotent per
        peer. Fails (cleaning up) when a required backend/device is
        unavailable; a video-only failure is *downgraded* to the remaining
        media rather than failing the call (a missing camera shouldn't kill
        a voice call). May trigger the OS microphone/camera permission
        prompt, so it should run on a worker thread, not the UI.
        """
        if self._calls.get(fp) is not None:
            return True
        media = [m for m in media if m in (MEDIA_VOICE, MEDIA_VIDEO)]
        call: dict[str, Any] = {
            "state": state,
            "initiator": initiator,
            "muted": False,
            "media": list(media),
            "frame_seq": 0,
            "video_seq": 0,
            "video_seq_rx": -1,
            "codec": None,
            "mic": None,
            "speaker": None,
            "vcodec": None,
            "camera": None,
            "vsink": None,
            "lsink": None,  # local preview frames (the UI's self-view pane)
        }
        # Each media type starts independently and degrades on failure: a
        # dead camera never kills a voice call, and a missing PyAudio never
        # kills a video call. Only when NOTHING starts do we fail outright.
        failed: list[str] = []
        if MEDIA_VOICE in media and not self._start_voice(call):
            failed.append(MEDIA_VOICE)
        if MEDIA_VIDEO in media and not self._start_video(call):
            failed.append(MEDIA_VIDEO)
        if failed:
            call["media"] = [m for m in media if m not in failed]
            if not call["media"]:
                self._teardown_call(call)
                return False
        self._calls[fp] = call
        return True

    def _start_voice(self, call: dict) -> bool:
        """Start this call's voice side (OpusCodec + mic + speaker).

        Runs on a worker thread (called from ``_start_call``); may trigger
        the OS microphone-permission prompt. On failure, tears the voice
        side down and returns False — the call itself can continue
        video-only.
        """
        audio = self._audio()
        from .audio import OpusCodec

        codec = OpusCodec()
        mic = audio.Microphone(self._on_call_frame)
        speaker = audio.Speaker(codec=codec)
        try:
            mic.start()
            speaker.start()
        except Exception as exc:
            mic.stop()
            speaker.stop()
            self.error.emit(f"voice call unavailable: {exc}")
            return False
        call["codec"], call["mic"], call["speaker"] = codec, mic, speaker
        return True

    def _start_video(self, call: dict) -> bool:
        """Start this call's video side (Vp8Codec + camera + sink).

        Runs on a worker thread (called from ``_start_call``); may trigger
        the OS camera-permission prompt. On failure, tears the video side
        down and returns False — the call itself can continue without it.
        """
        # Never raise: any failure here just means "no video on this call"
        # (the call itself can continue voice-only). Wrap the whole setup so
        # a construction error or a dead camera degrades cleanly.
        try:
            from .video import Vp8Codec

            vcodec = Vp8Codec()
            vsink = self._video().VideoSink()
            lsink = self._video().VideoSink()  # local frames for the self-view
            camera = self._video().Camera(
                self._on_video_frame,
                on_error=lambda reason: (
                    vsink.set_frozen(True), lsink.set_frozen(True)
                ),
            )
            call["vcodec"], call["vsink"], call["camera"] = vcodec, vsink, camera
            call["lsink"] = lsink
            opened = camera.start()  # opens synchronously (worker thread)
        except Exception as exc:
            self._stop_video(call)
            self.error.emit(f"video unavailable: {exc}")
            return False
        if not opened:
            # No camera (or it just dropped): freeze the sinks and tear the
            # video side down. The call itself can continue without it.
            vsink.set_frozen(True)
            lsink.set_frozen(True)
            self._stop_video(call)
            self.error.emit(f"video unavailable: {getattr(camera, 'error', None)}")
            return False
        vsink.set_frozen(False)
        return True

    def _stop_voice(self, call: dict) -> None:
        """Tear down this call's voice side (idempotent). NOTE: the mic stop
        joins its capture thread — only call from a worker thread (or when
        the mic is already stopped); setting call["mic"] = None from the loop
        thread first is what makes in-flight callbacks no-ops."""
        mic = call.get("mic")
        if mic is not None:
            try:
                mic.stop()
            except Exception:
                pass
            call["mic"] = None
        speaker = call.get("speaker")
        if speaker is not None:
            try:
                speaker.stop()
            except Exception:
                pass
            call["speaker"] = None
        call["codec"] = None

    def _stop_video(self, call: dict) -> None:
        """Tear down this call's video side (idempotent). NOTE: the camera
        stop joins its capture thread — only call from a worker thread;
        dropping "video" from call["media"] first is what makes in-flight
        camera callbacks no-ops."""
        camera = call.get("camera")
        if camera is not None:
            try:
                camera.stop()
            except Exception:
                pass
            call["camera"] = None
        # Freeze both sinks so the panes grey out (last frame stays visible).
        for sink in (call.get("vsink"), call.get("lsink")):
            if sink is not None:
                sink.set_frozen(True)
        call["vcodec"] = None

    def _teardown_call(self, call: dict) -> None:
        """Stop every stream of a call dict (the call is NOT yet in
        ``_calls`` when used for a failed start)."""
        self._stop_voice(call)
        self._stop_video(call)

    def _end_call(self, fp: str) -> None:
        call = self._calls.pop(fp, None)
        if call is None:
            return
        had_video = MEDIA_VIDEO in call.get("media", [])
        self._teardown_call(call)
        self.call_state_changed.emit(fp, "ended")
        if had_video:
            self.call_video_changed.emit(fp, False)

    async def _end_call_task(self, fp: str) -> None:
        """End a call without blocking the loop (stream stop can join)."""
        await asyncio.to_thread(self._end_call, fp)

    async def _teardown_video_task(self, fp: str, call: dict) -> None:
        """Stop a call's camera on a worker thread. ``Camera.stop()`` joins
        the capture thread (up to 3 s), which must not happen on the loop or
        UI thread — the call's "media" list has already been trimmed by the
        caller, so the camera thread stops sending immediately."""
        await asyncio.to_thread(self._stop_video, call)

    async def _teardown_voice_task(self, fp: str, call: dict) -> None:
        """Stop a call's mic/speaker on a worker thread (``Mic.stop()``
        joins its capture thread — never do that on the loop/UI thread)."""
        await asyncio.to_thread(self._stop_voice, call)

    def _on_call_frame(self, frame: bytes) -> None:
        """Microphone callback (capture thread): encode and send each frame
        to every live call that carries voice (audio flows both ways)."""
        for fp, call in list(self._calls.items()):
            if MEDIA_VOICE not in call.get("media", []):
                continue
            if call["state"] in ("calling", "in_call"):
                self._send_call_frame(fp, call, frame)

    def _send_call_frame(self, fp: str, call: dict, frame: bytes) -> None:
        # While muted, keep the frame counter advancing but transmit nothing
        # (the peer simply plays a gap). Cheaper and never leaks audio.
        if call.get("muted"):
            call["frame_seq"] += 1
            return
        if self.identity is None:
            return
        codec = call.get("codec")
        if codec is None:
            return  # voice trimmed/tearing down concurrently
        packet = codec.encode_frame(frame)
        env = Envelope.media_data(
            self.identity.fingerprint_display, 0, packet,
            mute=False, seq_offset=call["frame_seq"],
        )
        call["frame_seq"] += 1
        conn = self._connection_for(fp)
        if conn is None:
            return
        try:
            # Runs on the capture thread (never the loop thread), so the
            # blocking _run is safe here.
            self._run(self._send_envelope(conn, env))
        except Exception:
            pass

    def _deliver_call_frame(self, fp: str, payload: bytes, muted: bool = False) -> None:
        """Decode an incoming Opus packet and queue it for playback.

        Frames flagged ``muted`` carry silence; skip playback entirely (a
        brief gap is inaudible in a live stream and cheaper than decoding).
        """
        call = self._calls.get(fp)
        if call is None:
            return
        if muted:
            return
        try:
            pcm = call["codec"].decode_frame(payload)
        except Exception:
            return
        if call["speaker"] is not None:
            call["speaker"].write(pcm)

    # -- video frames (Phase 7, video) --------------------------------------
    def _on_video_frame(self, rgb: Any) -> None:
        """Camera callback (capture thread): encode and send each frame to
        every live call that carries video, and hand it to the local preview
        sink — mirrors ``_on_call_frame``."""
        for fp, call in list(self._calls.items()):
            if MEDIA_VIDEO not in call.get("media", []):
                continue
            if call["state"] not in ("calling", "in_call"):
                continue
            lsink = call.get("lsink")
            if lsink is not None and not lsink.frozen:
                lsink.update(rgb)
            self._send_video_frame(fp, call, rgb)

    def _send_video_frame(self, fp: str, call: dict, rgb: Any) -> None:
        if self.identity is None or call.get("vcodec") is None:
            return
        try:
            packet = call["vcodec"].encode_frame(rgb)
        except Exception:
            return
        if not packet:
            return
        env = Envelope.media_video(
            self.identity.fingerprint_display, 0, packet,
            seq_offset=call["video_seq"],
        )
        call["video_seq"] += 1
        conn = self._connection_for(fp)
        if conn is None:
            return
        try:
            # Runs on the camera thread (never the loop thread), so the
            # blocking _run is safe here — same as the mic path.
            self._run(self._send_envelope(conn, env))
        except Exception:
            pass

    def _deliver_video_frame(
        self, fp: str, payload: bytes, seq_offset: int
    ) -> None:
        """Decode an incoming VP8 packet into the call's video sink.

        Runs on the loop thread. Stale frames (lower sequence than one
        already delivered) are dropped; the VP8 decoder's bounded delay
        means a brief, imperceptible lag at the start of the stream.
        """
        call = self._calls.get(fp)
        if call is None or MEDIA_VIDEO not in call.get("media", []):
            return
        last_rx = call.get("video_seq_rx", -1)
        if seq_offset <= last_rx:
            return  # out-of-order / replayed frame
        call["video_seq_rx"] = seq_offset
        vcodec = call.get("vcodec")
        sink = call.get("vsink")
        if vcodec is None or sink is None:
            return
        try:
            rgb = vcodec.decode_packet(payload)
        except Exception:
            return
        if rgb is not None:
            sink.update(rgb)

    # -- async call work (runs on the loop thread) ------------------------
    async def _offer_call(self, fp: str) -> None:
        media = self._media_types_available()
        ok = await asyncio.to_thread(
            self._start_call, fp, initiator=True, state="calling", media=media
        )
        if not ok:
            return
        self.call_state_changed.emit(fp, "calling")
        conn = self._connection_for(fp)
        if conn is None or self.identity is None:
            await self._end_call_task(fp)
            return
        call = self._calls.get(fp)
        if call and MEDIA_VIDEO in call.get("media", []):
            self.call_video_changed.emit(fp, True)
        offered = list(call["media"]) if call else media
        env = Envelope.media_offer(
            self.identity.fingerprint_display, 0,
            _primary_media(offered),
            _MEDIA_PROFILES.get(_primary_media(offered), VOICE_PROFILE),
            initiator=True,
            types=offered,
            profiles=_profiles_for(offered),
        )
        try:
            await self._send_envelope(conn, env)
        except Exception as exc:
            await self._end_call_task(fp)
            self.error.emit(f"call offer failed: {exc}")

    async def _incoming_call(self, fp: str, env: Envelope) -> None:
        # The offer branch already checked that at least one offered type is
        # available here; accept all offered types and let the worker-thread
        # start degrade (or fail) per type — a camera that dies at start
        # must NOT turn a working voice call into a reject.
        offered = media_env_types(env)
        if not offered:
            self.send_call_reject(fp, reason="no-media")
            self.call_state_changed.emit(fp, "ended")
            return
        ok = await asyncio.to_thread(
            self._start_call, fp, initiator=False, state="offered",
            media=offered,
        )
        if not ok:
            # A failed start already degraded or tore down; report which of
            # the offered media we no longer have.
            still = (self._calls.get(fp) or {}).get("media", [])
            missing = [m for m in offered if m not in still]
            if MEDIA_VOICE in missing and MEDIA_VIDEO in missing:
                reason = "no-media"
            elif MEDIA_VOICE in missing:
                reason = "no-audio"
            elif MEDIA_VIDEO in missing:
                reason = "no-video"
            else:
                reason = "busy"
            self.send_call_reject(fp, reason=reason)
            self.call_state_changed.emit(fp, "ended")
            return
        self.call_state_changed.emit(fp, "offered")
        call = self._calls.get(fp)
        if call and MEDIA_VIDEO in call.get("media", []):
            self.call_video_changed.emit(fp, True)

    async def _answer_call(self, fp: str, conn) -> None:
        call = self._calls.get(fp)
        if call is None or call["state"] != "offered" or self.identity is None:
            return
        call["state"] = "in_call"
        # Answer with the media we actually started (a subset of the offer).
        types = list(call["media"])
        env = Envelope.media_answer(
            self.identity.fingerprint_display, 0,
            _primary_media(types),
            _MEDIA_PROFILES.get(_primary_media(types), VOICE_PROFILE),
            initiator=call["initiator"],
            types=types,
            profiles=_profiles_for(types),
        )
        try:
            await self._send_envelope(conn, env)
        except Exception as exc:
            self.error.emit(f"call answer failed: {exc}")
        self.call_state_changed.emit(fp, "in_call")

    async def _reject_call(self, fp: str, reason: str, conn) -> None:
        if self.identity is not None:
            env = Envelope.media_reject(self.identity.fingerprint_display, 0, reason)
            try:
                await self._send_envelope(conn, env)
            except Exception:
                pass
        await self._end_call_task(fp)

    async def _hangup_call(self, fp: str, conn) -> None:
        if self._calls.get(fp) is None or self.identity is None:
            return
        env = Envelope.media_hangup(self.identity.fingerprint_display, 0)
        if conn is not None:
            try:
                await self._send_envelope(conn, env)
            except Exception:
                pass
        await self._end_call_task(fp)

    # -- public (non-blocking) call API for the UI -------------------------
    def send_call_offer(self, fp: str) -> bool:
        """Initiate a call. Returns True when the call is being set up (the
        UI then follows ``call_state_changed``); False when refused upfront
        (not connected, already in a call, or neither voice nor video
        backend present)."""
        if self._calls.get(fp) is not None:
            self.error.emit("a call with that peer is already active")
            return False
        if self._connection_for(fp) is None:
            self.error.emit("not connected to that peer")
            return False
        if not self._media_types_available():
            self.error.emit(
                "calls need the voice extra (pip install .[calls]) and/or "
                "the video extra (pip install .[video])"
            )
            return False
        self._submit(self._offer_call(fp))
        return True

    def send_call_answer(self, fp: str) -> bool:
        """Accept an incoming call (UI "Answer"): -> in_call, send answer."""
        call = self._calls.get(fp)
        conn = self._connection_for(fp)
        if call is None or conn is None or call["state"] != "offered":
            return False
        self._submit(self._answer_call(fp, conn))
        return True

    def send_call_reject(self, fp: str, reason: str = "busy") -> bool:
        """Decline an incoming call (UI "Reject")."""
        conn = self._connection_for(fp)
        if conn is None:
            self._end_call(fp)
            return False
        self._submit(self._reject_call(fp, reason, conn))
        return True

    def send_call_hangup(self, fp: str) -> bool:
        """Hang up a call in any live state; tell the peer."""
        if self._calls.get(fp) is None:
            return False
        self._submit(self._hangup_call(fp, self._connection_for(fp)))
        return True

    def set_call_mute(self, fp: str, muted: bool) -> bool:
        """Mute/unmute outbound audio for the call with ``fp``."""
        call = self._calls.get(fp)
        if call is None:
            return False
        call["muted"] = bool(muted)
        return True

    def drop_call(self, fp: str) -> None:
        """Tear down a call locally without sending a hangup (the peer is
        gone — e.g. the connection was dropped)."""
        if self._calls.get(fp) is None:
            return
        try:
            self._submit(self._end_call_task(fp))
        except RuntimeError:
            # Loop already gone: clean up synchronously instead.
            self._end_call(fp)

    def _handle_media(self, fp: str, env: Envelope) -> None:
        action = env.payload.get("action")
        if action == "offer":
            if self._calls.get(fp) is not None:
                # Already in a call with this peer: reject the duplicate.
                self.send_call_reject(fp, reason="busy")
                return
            # The caller only offers media it can do, so accept the offer
            # and let the worker-thread start handle degradation (a camera
            # that dies at start degrades the call to voice, it does not
            # kill it). A completely unusable callee rejects inside
            # _incoming_call.
            self._submit(self._incoming_call(fp, env))
        elif action == "answer":
            # Caller path: we called, the peer answered -> go live. Do not
            # re-send an answer (send_call_answer is the callee/UI path).
            call = self._calls.get(fp)
            if call is None:
                return  # stale answer (call already ended): ignore
            if call["state"] != "calling":
                return
            # Trim to the media the peer will actually stream. The legacy
            # single-type form (a voice-only peer) means voice only.
            mine = call["media"]
            peer = media_env_types(env)
            if not peer:
                peer = [env.payload.get("type")]
                peer = [t for t in peer if t in (MEDIA_VOICE, MEDIA_VIDEO)]
            trimmed = [m for m in mine if m in peer]
            if not trimmed:
                # Malformed answer (no recognisable media): end the call.
                self._submit(self._end_call_task(fp))
                return
            if trimmed != mine:
                # Drop the trimmed media from the call first so the capture
                # threads stop sending immediately; the streams themselves
                # are released on worker threads (stop() joins a thread and
                # can briefly block — never do that on the loop thread).
                call["media"] = trimmed
                if MEDIA_VIDEO in mine and MEDIA_VIDEO not in trimmed:
                    self._submit(self._teardown_video_task(fp, call))
                    self.call_video_changed.emit(fp, False)
                if MEDIA_VOICE in mine and MEDIA_VOICE not in trimmed:
                    self._submit(self._teardown_voice_task(fp, call))
            call["state"] = "in_call"
            self.call_state_changed.emit(fp, "in_call")
        elif action in ("reject", "hangup"):
            self._submit(self._end_call_task(fp))
        elif action == "data":
            try:
                payload = b64_decode(env.payload["payload"])
            except Exception:
                return
            self._deliver_call_frame(
                fp, payload, muted=bool(env.payload.get("mute"))
            )
        elif action == "video":
            try:
                payload = b64_decode(env.payload["payload"])
            except Exception:
                return
            self._deliver_video_frame(
                fp, payload, int(env.payload.get("seq_offset", -1))
            )

    async def _send_envelope(self, conn, env: Envelope) -> None:
        await conn.send_envelope(env)

    def _connection_for(self, fingerprint_display: str):
        if self.dialer is not None:
            conn = self.dialer.connection_for(fingerprint_display)
            if conn is not None:
                return conn
        if self.listener is not None:
            return self.listener.connection_for(fingerprint_display)
        return None

    def _connection_for_device(
        self, device_id: str, session_id: str | None = None
    ):
        connections = []
        if self.dialer is not None:
            connections.extend(self.dialer.connections)
        if self.listener is not None:
            connections.extend(self.listener.connections)
        return next(
            (
                conn
                for conn in connections
                if conn.remote_device_id == device_id
                and (
                    session_id is None or conn.sync_session_id == session_id
                )
                and conn.state == ConnState.CONNECTED
            ),
            None,
        )

    # -- archive -----------------------------------------------------------

    def load_history(self, fingerprint_display: str) -> list[dict]:
        if self.archive is None:
            return []
        return self.archive.load(fingerprint_display)

    def should_archive_chat(self, fingerprint_display: str) -> bool:
        if self.vault is None:
            return False
        settings = self.vault.settings
        return settings.archive_enabled and settings.chat_archive_enabled.get(
            fingerprint_display, True
        )

    def set_chat_archive_enabled(
        self, fingerprint_display: str, enabled: bool
    ) -> None:
        if type(enabled) is not bool:
            raise ValueError("chat archive setting must be a boolean")
        if self.vault is None:
            raise RuntimeError("no identity is loaded")
        if not any(
            peer.fingerprint_display == fingerprint_display
            for peer in self.vault.peers
        ):
            raise ValueError("unknown peer")
        settings = self.vault.settings
        chat_settings = dict(settings.chat_archive_enabled)
        chat_settings[fingerprint_display] = enabled
        self.vault.update_settings(chat_archive_enabled=chat_settings)

    def chat_partition_settings(self, fingerprint_display: str) -> dict:
        if self.vault is None:
            raise RuntimeError("no identity is loaded")
        return dict(
            self.vault.settings.chat_partition_settings.get(
                fingerprint_display,
                {
                    "enabled": False,
                    "quota_bytes": 5 * 1024**3,
                    "retention_days": None,
                },
            )
        )

    def set_chat_partition_settings(
        self,
        fingerprint_display: str,
        enabled: bool,
        quota_bytes: int,
        retention_days: int | None,
    ) -> None:
        if self.vault is None:
            raise RuntimeError("no identity is loaded")
        if not any(
            peer.fingerprint_display == fingerprint_display
            for peer in self.vault.peers
        ):
            raise ValueError("unknown peer")
        preferences = dict(self.vault.settings.chat_partition_settings)
        preferences[fingerprint_display] = {
            "enabled": enabled,
            "quota_bytes": quota_bytes,
            "retention_days": retention_days,
        }
        self.vault.update_settings(chat_partition_settings=preferences)

    def _require_partition(self, fingerprint_display: str) -> PartitionStore:
        if self.vault is None or self.partition_store is None:
            raise RuntimeError("no identity is loaded")
        if not self.chat_partition_settings(fingerprint_display)["enabled"]:
            raise ValueError("Partition storage is not enabled for this chat")
        return self.partition_store

    def partition_files(self, fingerprint_display: str) -> list[PartitionEntry]:
        store = self._require_partition(fingerprint_display)
        preferences = self.chat_partition_settings(fingerprint_display)
        return store.list_files(
            fingerprint_display, preferences["retention_days"]
        )

    def add_partition_file(
        self,
        fingerprint_display: str,
        source: str | Path,
        evict_ids: set[str] | None = None,
    ) -> PartitionEntry:
        store = self._require_partition(fingerprint_display)
        preferences = self.chat_partition_settings(fingerprint_display)
        return store.add_file(
            fingerprint_display,
            source,
            preferences["quota_bytes"],
            evict_ids=evict_ids or set(),
            retention_days=preferences["retention_days"],
        )

    def read_partition_file(
        self, fingerprint_display: str, file_id: str
    ) -> bytes:
        return self._require_partition(fingerprint_display).read_file(
            fingerprint_display, file_id
        )

    def remove_partition_file(
        self, fingerprint_display: str, file_id: str
    ) -> None:
        self._require_partition(fingerprint_display).remove_file(
            fingerprint_display, file_id
        )

    def request_partition_listing(self, fingerprint_display: str) -> None:
        self._require_partition(fingerprint_display)
        if self._connection_for(fingerprint_display) is None:
            raise ConnectionError("connect to the peer before browsing Partition")
        self._run(
            self._send_transfer_control(
                fingerprint_display, CTL_PARTITION_LIST_REQUEST
            )
        )

    def request_partition_file(
        self, fingerprint_display: str, file_id: str
    ) -> None:
        self._require_partition(fingerprint_display)
        if not self._valid_partition_file_id(file_id):
            raise ValueError("invalid Partition file ID")
        if self._connection_for(fingerprint_display) is None:
            raise ConnectionError("connect to the peer before retrieving a file")
        self._run(
            self._send_transfer_control(
                fingerprint_display,
                CTL_PARTITION_FETCH,
                file_id=file_id,
            )
        )

    def _handle_partition_control(
        self, fingerprint_display: str, env: Envelope
    ) -> None:
        payload = env.payload
        if not isinstance(payload, dict):
            self.error.emit("received an invalid Partition message")
            return
        subtype = payload.get("subtype")
        if subtype == CTL_PARTITION_FETCH_ERROR:
            reason = payload.get("reason")
            if not isinstance(reason, str):
                reason = "peer rejected the request"
            self.error.emit(
                f"Partition retrieval failed: {reason[:256]}"
            )
            return
        if subtype == CTL_PARTITION_FETCH:
            file_id = payload.get("file_id")
            if not self._valid_partition_file_id(file_id):
                self.error.emit("received an invalid Partition file request")
                return
            if not self.chat_partition_settings(fingerprint_display)["enabled"]:
                self._schedule_transfer_control(
                    fingerprint_display,
                    CTL_PARTITION_FETCH_ERROR,
                    reason="Partition storage is disabled",
                )
                return
            asyncio.create_task(
                self._offer_partition_file(fingerprint_display, file_id)
            )
            return
        if subtype == CTL_PARTITION_LIST_REQUEST:
            if not self.chat_partition_settings(fingerprint_display)["enabled"]:
                response = []
                enabled = False
            else:
                try:
                    files = self.partition_files(fingerprint_display)
                except Exception as exc:
                    self.error.emit(f"could not read local Partition: {exc}")
                    return
                response = [
                    {
                        "file_id": entry.file_id,
                        "name": entry.name,
                        "size": entry.size,
                        "sha256": entry.sha256,
                        "added_at": entry.added_at,
                    }
                    for entry in files[:200]
                ]
                enabled = True
            asyncio.create_task(
                self._send_transfer_control(
                    fingerprint_display,
                    CTL_PARTITION_LIST,
                    enabled=enabled,
                    files=response,
                )
            )
            return
        if subtype != CTL_PARTITION_LIST:
            self.error.emit("received an unknown Partition message")
            return
        if not self.chat_partition_settings(fingerprint_display)["enabled"]:
            self.error.emit("peer listed Partition while local opt-in is disabled")
            return
        enabled, files = payload.get("enabled"), payload.get("files")
        if type(enabled) is not bool or not isinstance(files, list) or len(files) > 200:
            self.error.emit("received an invalid Partition listing")
            return
        valid_files = []
        seen_ids: set[str] = set()
        for item in files:
            if not isinstance(item, dict):
                self.error.emit("received an invalid Partition file entry")
                return
            file_id = item.get("file_id")
            name, size, digest, added_at = (
                item.get("name"),
                item.get("size"),
                item.get("sha256"),
                item.get("added_at"),
            )
            if (
                not isinstance(file_id, str)
                or len(file_id) != 32
                or any(c not in "0123456789abcdef" for c in file_id)
                or file_id in seen_ids
                or not isinstance(name, str)
                or not name
                or len(name) > 255
                or Path(name).name != name
                or "/" in name
                or "\\" in name
                or any(ord(character) < 32 for character in name)
                or type(size) is not int
                or not 0 <= size <= MAX_DIRECT_FILE_BYTES
                or not isinstance(digest, str)
                or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)
                or isinstance(added_at, bool)
                or not isinstance(added_at, (int, float))
                or not math.isfinite(added_at)
            ):
                self.error.emit("received an invalid Partition file entry")
                return
            valid_files.append(
                {
                    "file_id": file_id,
                    "name": name,
                    "size": size,
                    "sha256": digest,
                    "added_at": float(added_at),
                }
            )
            seen_ids.add(file_id)
        if not enabled and valid_files:
            self.error.emit("disabled Partition listing included files")
            return
        self.partition_listing_received.emit(
            fingerprint_display,
            {"enabled": enabled, "files": valid_files},
        )

    async def _offer_partition_file(
        self, fingerprint_display: str, file_id: str
    ) -> None:
        transfer_id: str | None = None
        try:
            if len(self._outgoing_files) >= MAX_PENDING_FILE_OFFERS:
                raise RuntimeError("too many pending file transfers")
            if any(
                transfer.get("data") is not None
                for transfer in self._outgoing_files.values()
            ):
                raise RuntimeError("another Partition retrieval is in progress")
            data = self.read_partition_file(fingerprint_display, file_id)
            entry = next(
                (
                    item
                    for item in self.partition_files(fingerprint_display)
                    if item.file_id == file_id
                ),
                None,
            )
            if entry is None:
                raise FileNotFoundError("file is no longer in the Partition")
            if len(data) > MAX_DIRECT_FILE_BYTES:
                raise ValueError("file exceeds the direct transfer limit")
            transfer_id = secrets.token_urlsafe(16)
            self._outgoing_files[transfer_id] = {
                "peer": fingerprint_display,
                "name": entry.name,
                "size": len(data),
                "data": data,
            }
            await self._send_transfer_control(
                fingerprint_display,
                CTL_FILE_OFFER,
                transfer_id=transfer_id,
                name=entry.name,
                size=len(data),
            )
            self.file_transfer_updated.emit(
                fingerprint_display,
                transfer_id,
                f"Partition offer sent: {entry.name}",
            )
        except Exception as exc:
            if transfer_id is not None:
                self._outgoing_files.pop(transfer_id, None)
            self.error.emit(f"could not offer Partition file: {exc}")
            try:
                await self._send_transfer_control(
                    fingerprint_display,
                    CTL_PARTITION_FETCH_ERROR,
                    reason=str(exc)[:256],
                )
            except Exception as send_error:
                self.error.emit(
                    f"could not report Partition retrieval failure: {send_error}"
                )

    @staticmethod
    def _valid_partition_file_id(value: object) -> bool:
        return (
            isinstance(value, str)
            and len(value) == 32
            and all(character in "0123456789abcdef" for character in value)
        )

    def send_file(self, fingerprint_display: str, file_path: str | Path) -> str:
        path = Path(file_path)
        if not path.is_file():
            raise ValueError("the selected file does not exist")
        size = path.stat().st_size
        if size > MAX_DIRECT_FILE_BYTES:
            raise ValueError(
                f"file exceeds the {MAX_DIRECT_FILE_BYTES // (1024 * 1024)} MiB limit"
            )
        if self.identity is None or self._connection_for(fingerprint_display) is None:
            raise ConnectionError("connect to the peer before sending a file")
        if len(self._outgoing_files) >= MAX_PENDING_FILE_OFFERS:
            raise RuntimeError("too many pending file transfers")

        transfer_id = secrets.token_urlsafe(16)
        self._outgoing_files[transfer_id] = {
            "peer": fingerprint_display,
            "path": path,
            "name": path.name,
            "size": size,
            "status": "active",
        }
        try:
            self._run(
                self._send_transfer_control(
                    fingerprint_display,
                    CTL_FILE_OFFER,
                    transfer_id=transfer_id,
                    name=path.name,
                    size=size,
                )
            )
        except Exception:
            self._outgoing_files.pop(transfer_id, None)
            raise
        self.file_transfer_updated.emit(
            fingerprint_display, transfer_id, f"Offer sent: {path.name}"
        )
        return transfer_id

    def accept_file(self, fingerprint_display: str, transfer_id: str, path: str | Path) -> None:
        offer = self._incoming_file_offers.get(transfer_id)
        if offer is None or offer["peer"] != fingerprint_display:
            raise ValueError("file offer is no longer available")
        destination = Path(path)
        if not destination.name or not destination.parent.is_dir():
            raise ValueError("choose a file in an existing folder")
        temp_path = destination.with_name(
            f".{destination.name}.{transfer_id}.part"
        )
        stream = temp_path.open("xb")
        self._incoming_files[transfer_id] = {
            **offer,
            "path": destination,
            "temp_path": temp_path,
            "stream": stream,
            "digest": hashlib.sha256(),
            "next_index": 0,
            "received": 0,
            "paused": False,
        }
        try:
            self._run(
                self._send_transfer_control(
                    fingerprint_display,
                    CTL_FILE_ACCEPT,
                    transfer_id=transfer_id,
                )
            )
        except Exception:
            self._discard_incoming_file(transfer_id)
            raise
        self._incoming_file_offers.pop(transfer_id, None)
        self.file_transfer_updated.emit(
            fingerprint_display, transfer_id, "Download started"
        )

    def reject_file(self, fingerprint_display: str, transfer_id: str) -> None:
        offer = self._incoming_file_offers.pop(transfer_id, None)
        if offer is None or offer["peer"] != fingerprint_display:
            return
        self._run(
            self._send_transfer_control(
                fingerprint_display,
                CTL_FILE_REJECT,
                transfer_id=transfer_id,
            )
        )

    def cancel_file_transfer(
        self, fingerprint_display: str, transfer_id: str
    ) -> None:
        outgoing = self._outgoing_files.get(transfer_id)
        if outgoing is not None and outgoing["peer"] == fingerprint_display:
            self._outgoing_files.pop(transfer_id, None)
            self._schedule_transfer_control(
                fingerprint_display,
                CTL_FILE_ERROR,
                transfer_id=transfer_id,
                reason="Transfer canceled by sender",
            )
            self.file_transfer_updated.emit(
                fingerprint_display, transfer_id, "Canceled"
            )
            return
        offer = self._incoming_file_offers.get(transfer_id)
        if offer is not None and offer["peer"] == fingerprint_display:
            self.reject_file(fingerprint_display, transfer_id)
            self.file_transfer_updated.emit(
                fingerprint_display, transfer_id, "Declined"
            )
            return
        incoming = self._incoming_files.get(transfer_id)
        if incoming is not None and incoming["peer"] == fingerprint_display:
            self._discard_incoming_file(transfer_id)
            self._schedule_transfer_control(
                fingerprint_display,
                CTL_FILE_ERROR,
                transfer_id=transfer_id,
                reason="Transfer canceled by recipient",
            )
            self.file_transfer_updated.emit(
                fingerprint_display, transfer_id, "Canceled"
            )
            return
        raise ValueError("transfer is no longer active")

    async def _send_transfer_control(
        self, fingerprint_display: str, subtype: str, **payload: Any
    ) -> None:
        connection = self._connection_for(fingerprint_display)
        if connection is None or self.identity is None:
            raise ConnectionError("not connected to that peer")
        envelope = Envelope.control(
            self.identity.fingerprint_display, 0, subtype, **payload
        )
        await connection.send_envelope(envelope)

    def _handle_file_control(self, fingerprint_display: str, env: Envelope) -> None:
        payload = env.payload
        if not isinstance(payload, dict):
            self.error.emit("received an invalid file-transfer message")
            return
        subtype = payload.get("subtype")
        transfer_id = payload.get("transfer_id")
        if (
            not isinstance(transfer_id, str)
            or len(transfer_id) != 22
            or any(
                character
                not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
                for character in transfer_id
            )
        ):
            self.error.emit("received an invalid file-transfer ID")
            return

        if subtype == CTL_FILE_OFFER:
            name, size = payload.get("name"), payload.get("size")
            if (
                not isinstance(name, str)
                or not name
                or len(name) > 255
                or name in {".", ".."}
                or Path(name).name != name
                or type(size) is not int
                or not 0 <= size <= MAX_DIRECT_FILE_BYTES
            ):
                self.error.emit("received an invalid file offer")
                return
            incoming = self._incoming_files.get(transfer_id)
            if incoming is not None:
                if (
                    incoming["peer"] != fingerprint_display
                    or not incoming.get("paused")
                    or incoming["name"] != name
                    or incoming["size"] != size
                ):
                    self.error.emit("received a conflicting file offer")
                    return
                try:
                    incoming["stream"] = incoming["temp_path"].open("ab")
                    incoming["paused"] = False
                except OSError as exc:
                    self._discard_incoming_file(transfer_id)
                    self.error.emit(f"could not resume received file: {exc}")
                    self._schedule_transfer_control(
                        fingerprint_display,
                        CTL_FILE_ERROR,
                        transfer_id=transfer_id,
                        reason="could not resume destination",
                    )
                    return
                self._schedule_transfer_control(
                    fingerprint_display,
                    CTL_FILE_RESUME,
                    transfer_id=transfer_id,
                    next_index=incoming["next_index"],
                )
                self.file_transfer_updated.emit(
                    fingerprint_display, transfer_id, "Resuming transfer"
                )
                return
            if (
                transfer_id in self._incoming_file_offers
                or len(self._incoming_file_offers) >= MAX_PENDING_FILE_OFFERS
            ):
                if len(self._incoming_file_offers) >= MAX_PENDING_FILE_OFFERS:
                    self.error.emit("too many pending file offers")
                    asyncio.create_task(
                        self._send_transfer_control(
                            fingerprint_display,
                            CTL_FILE_REJECT,
                            transfer_id=transfer_id,
                        )
                    )
                else:
                    self.error.emit("duplicate file offer")
                return
            offer = {
                "peer": fingerprint_display,
                "name": name,
                "size": size,
            }
            self._incoming_file_offers[transfer_id] = offer
            self.file_offer_received.emit(fingerprint_display, {
                "transfer_id": transfer_id,
                "name": name,
                "size": size,
            })
            self.file_transfer_updated.emit(
                fingerprint_display, transfer_id, f"Incoming offer: {name}"
            )
        elif subtype == CTL_FILE_ACCEPT:
            transfer = self._outgoing_files.get(transfer_id)
            if transfer is None or transfer["peer"] != fingerprint_display:
                return
            asyncio.create_task(self._send_file_contents(transfer_id))
        elif subtype == CTL_FILE_RESUME:
            transfer = self._outgoing_files.get(transfer_id)
            next_index = payload.get("next_index")
            if transfer is None or transfer["peer"] != fingerprint_display:
                return
            chunk_count = (
                transfer["size"] + FILE_CHUNK_BYTES - 1
            ) // FILE_CHUNK_BYTES
            if type(next_index) is not int or not 0 <= next_index <= chunk_count:
                self.error.emit("received an invalid file resume offset")
                return
            asyncio.create_task(
                self._send_file_contents(transfer_id, next_index)
            )
        elif subtype == CTL_FILE_REJECT:
            transfer = self._outgoing_files.get(transfer_id)
            if transfer is not None and transfer["peer"] == fingerprint_display:
                self._outgoing_files.pop(transfer_id, None)
                self.file_transfer_updated.emit(
                    fingerprint_display, transfer_id, "Recipient declined"
                )
        elif subtype == CTL_FILE_CHUNK:
            self._receive_file_chunk(fingerprint_display, transfer_id, payload)
        elif subtype == CTL_FILE_COMPLETE:
            if payload.get("ack") is True:
                transfer = self._outgoing_files.get(transfer_id)
                if transfer is not None and transfer["peer"] == fingerprint_display:
                    self._outgoing_files.pop(transfer_id, None)
                    self.file_transfer_updated.emit(
                        fingerprint_display, transfer_id, "Delivered and verified"
                    )
            else:
                self._complete_incoming_file(
                    fingerprint_display, transfer_id, payload
                )
        elif subtype == CTL_FILE_ERROR:
            transfer = self._outgoing_files.get(transfer_id)
            if transfer is not None and transfer["peer"] == fingerprint_display:
                self._outgoing_files.pop(transfer_id, None)
                self.file_transfer_updated.emit(
                    fingerprint_display,
                    transfer_id,
                    str(payload.get("reason", "Transfer failed"))[:256],
                )
            elif transfer_id in self._incoming_files:
                incoming = self._incoming_files[transfer_id]
                if incoming["peer"] == fingerprint_display:
                    self._discard_incoming_file(transfer_id)
                    self.file_transfer_updated.emit(
                        fingerprint_display,
                        transfer_id,
                        str(payload.get("reason", "Transfer failed"))[:256],
                    )
            elif transfer_id in self._incoming_file_offers:
                offer = self._incoming_file_offers.get(transfer_id)
                if offer is not None and offer["peer"] == fingerprint_display:
                    self._incoming_file_offers.pop(transfer_id, None)
                    self.file_transfer_updated.emit(
                        fingerprint_display,
                        transfer_id,
                        str(payload.get("reason", "Transfer failed"))[:256],
                    )

    async def _send_file_contents(
        self, transfer_id: str, start_index: int = 0
    ) -> None:
        transfer = self._outgoing_files.get(transfer_id)
        if transfer is None:
            return
        connection = self._connection_for(transfer["peer"])
        if connection is None:
            transfer["status"] = "paused"
            self.file_transfer_updated.emit(
                transfer["peer"], transfer_id, "Paused; reconnect to retry"
            )
            return
        digest = hashlib.sha256()
        sent = min(start_index * FILE_CHUNK_BYTES, transfer["size"])
        try:
            if sent:
                data = transfer.get("data")
                if isinstance(data, bytes):
                    digest.update(data[:sent])
                else:
                    with Path(transfer["path"]).open("rb") as prefix_source:
                        prefix = prefix_source.read(sent)
                    if len(prefix) != sent:
                        raise ValueError("file changed while it was being sent")
                    digest.update(prefix)
            async def send_chunk(chunk: bytes, index: int) -> None:
                nonlocal sent
                digest.update(chunk)
                sent += len(chunk)
                if sent > transfer["size"]:
                    raise ValueError("file changed while it was being sent")
                envelope = Envelope.control(
                    self.identity.fingerprint_display,
                    0,
                    CTL_FILE_CHUNK,
                    transfer_id=transfer_id,
                    index=index,
                    data=b64_encode(chunk),
                )
                await connection.send_envelope(envelope)

            data = transfer.get("data")
            if isinstance(data, bytes):
                for index, offset in enumerate(
                    range(sent, len(data), FILE_CHUNK_BYTES),
                    start=start_index,
                ):
                    await send_chunk(
                        data[offset : offset + FILE_CHUNK_BYTES], index
                    )
            else:
                path: Path = transfer["path"]
                with path.open("rb") as source:
                    source.seek(sent)
                    index = start_index
                    while chunk := source.read(FILE_CHUNK_BYTES):
                        await send_chunk(chunk, index)
                        index += 1
            if sent != transfer["size"]:
                raise ValueError("file changed while it was being sent")
            await connection.send_envelope(
                Envelope.control(
                    self.identity.fingerprint_display,
                    0,
                    CTL_FILE_COMPLETE,
                    transfer_id=transfer_id,
                    size=sent,
                    sha256=digest.hexdigest(),
                )
            )
            self.file_transfer_updated.emit(
                transfer["peer"], transfer_id, "Awaiting verification"
            )
        except Exception as exc:
            self.error.emit(f"file transfer failed: {exc}")
            current_connection = self._connection_for(transfer["peer"])
            if (
                current_connection is None
                or current_connection.state != ConnState.CONNECTED
            ):
                transfer["status"] = "paused"
                self.file_transfer_updated.emit(
                    transfer["peer"], transfer_id, "Paused; reconnect to retry"
                )
            else:
                self._outgoing_files.pop(transfer_id, None)
                self.file_transfer_updated.emit(
                    transfer["peer"], transfer_id, "Transfer failed"
                )
        except asyncio.CancelledError:
            self._outgoing_files.pop(transfer_id, None)
            raise

    def _receive_file_chunk(
        self, fingerprint_display: str, transfer_id: str, payload: dict[str, Any]
    ) -> None:
        transfer = self._incoming_files.get(transfer_id)
        if (
            transfer is None
            or transfer["peer"] != fingerprint_display
            or transfer.get("paused")
            or transfer["stream"] is None
        ):
            return
        index, encoded = payload.get("index"), payload.get("data")
        max_encoded = ((FILE_CHUNK_BYTES + 2) // 3) * 4
        if (
            type(index) is not int
            or index != transfer["next_index"]
            or not isinstance(encoded, str)
            or len(encoded) > max_encoded
        ):
            self._discard_incoming_file(transfer_id)
            self.error.emit("received an out-of-order file chunk")
            self._schedule_transfer_control(
                fingerprint_display,
                CTL_FILE_ERROR,
                transfer_id=transfer_id,
                reason="invalid chunk order",
            )
            return
        try:
            chunk = b64_decode(encoded)
        except (binascii.Error, ValueError, TypeError):
            self._discard_incoming_file(transfer_id)
            self.error.emit("received an invalid file chunk")
            self._schedule_transfer_control(
                fingerprint_display,
                CTL_FILE_ERROR,
                transfer_id=transfer_id,
                reason="invalid chunk encoding",
            )
            return
        expected_length = min(
            FILE_CHUNK_BYTES,
            transfer["size"] - transfer["received"],
        )
        if not expected_length or len(chunk) != expected_length:
            self._discard_incoming_file(transfer_id)
            self.error.emit("file chunk size did not match the offer")
            self._schedule_transfer_control(
                fingerprint_display,
                CTL_FILE_ERROR,
                transfer_id=transfer_id,
                reason="invalid chunk size",
            )
            return
        try:
            transfer["stream"].write(chunk)
            transfer["digest"].update(chunk)
            transfer["received"] += len(chunk)
            transfer["next_index"] += 1
        except OSError as exc:
            self._discard_incoming_file(transfer_id)
            self.error.emit(f"could not write received file: {exc}")
            self._schedule_transfer_control(
                fingerprint_display,
                CTL_FILE_ERROR,
                transfer_id=transfer_id,
                reason="could not write destination",
            )

    def _complete_incoming_file(
        self, fingerprint_display: str, transfer_id: str, payload: dict[str, Any]
    ) -> None:
        transfer = self._incoming_files.get(transfer_id)
        if transfer is None or transfer["peer"] != fingerprint_display:
            return
        valid = (
            type(payload.get("size")) is int
            and payload["size"] == transfer["size"] == transfer["received"]
            and isinstance(payload.get("sha256"), str)
            and payload["sha256"] == transfer["digest"].hexdigest()
        )
        if not valid:
            self._discard_incoming_file(transfer_id)
            self.error.emit("download failed integrity verification")
            self.file_transfer_updated.emit(
                fingerprint_display, transfer_id, "Integrity check failed"
            )
            self._schedule_transfer_control(
                fingerprint_display,
                CTL_FILE_ERROR,
                transfer_id=transfer_id,
                reason="integrity verification failed",
            )
            return
        try:
            transfer["stream"].close()
            os.replace(transfer["temp_path"], transfer["path"])
        except OSError as exc:
            self._discard_incoming_file(transfer_id)
            self.error.emit(f"could not save received file: {exc}")
            self._schedule_transfer_control(
                fingerprint_display,
                CTL_FILE_ERROR,
                transfer_id=transfer_id,
                reason="could not save file",
            )
            return
        self._incoming_files.pop(transfer_id, None)
        self._schedule_transfer_control(
            fingerprint_display,
            CTL_FILE_COMPLETE,
            transfer_id=transfer_id,
            ack=True,
        )
        self.file_transfer_updated.emit(
            fingerprint_display, transfer_id, f"Downloaded: {transfer['name']}"
        )

    def _schedule_transfer_control(
        self, fingerprint_display: str, subtype: str, **payload: Any
    ) -> None:
        async def send() -> None:
            try:
                await self._send_transfer_control(
                    fingerprint_display, subtype, **payload
                )
            except Exception as exc:
                self.error.emit(f"file transfer control failed: {exc}")

        try:
            asyncio.get_running_loop().create_task(send())
        except RuntimeError:
            self._run(send())

    def _discard_incoming_file(self, transfer_id: str) -> None:
        transfer = self._incoming_files.pop(transfer_id, None)
        if transfer is None:
            return
        if transfer["stream"] is not None:
            transfer["stream"].close()
            transfer["stream"] = None
        transfer["temp_path"].unlink(missing_ok=True)

    def mirror_sync_status(self) -> dict[str, tuple[bool, int]]:
        """Return connection state and unacknowledged event count per mirror."""
        if self.vault is None or self.archive is None:
            return {}
        return {
            mirror.device_id: (
                self._connection_for_device(mirror.device_id) is not None,
                self.archive.pending_sync_count(mirror.device_id),
            )
            for mirror in self.vault.settings.trusted_mirrors
        }

    def _queue_message_sync(self, peer: str, envelope: Envelope) -> None:
        if self.archive is None or self.vault is None:
            return
        device_ids = [
            mirror.device_id for mirror in self.vault.settings.trusted_mirrors
        ]
        self.archive.queue_sync_event(peer, envelope.__dict__, device_ids)
        if device_ids:
            self._schedule_mirror_sync()

    def _schedule_mirror_sync(self, connect_all: bool = False) -> None:
        loop = self._loop
        if loop is None or not loop.is_running():
            return

        def start_if_idle() -> None:
            self._mirror_sync_requested = True
            self._mirror_sync_connect_all |= connect_all
            if self._mirror_sync_task is None or self._mirror_sync_task.done():
                self._mirror_sync_task = asyncio.create_task(
                    self._run_mirror_sync()
                )

        try:
            loop.call_soon_threadsafe(start_if_idle)
        except RuntimeError:
            log.debug("mirror sync scheduling skipped because the loop stopped")

    async def _run_mirror_sync(self) -> None:
        while self._mirror_sync_requested:
            connect_all = self._mirror_sync_connect_all
            self._mirror_sync_requested = False
            self._mirror_sync_connect_all = False
            await self._flush_mirror_sync(connect_all)

    async def _flush_mirror_sync(self, connect_all: bool = False) -> None:
        if self.archive is None or self.vault is None or self.dialer is None:
            return
        for mirror in list(self.vault.settings.trusted_mirrors):
            if self._trusted_mirror_by_id(mirror.device_id) is None:
                continue
            if not mirror.host or not mirror.port:
                continue
            pending = self.archive.pending_sync_events(mirror.device_id)
            if not pending and not connect_all:
                continue
            peer = Peer(
                alias=mirror.label,
                x25519_pub=self.vault.identity.x25519_pub,
                ed25519_pub=self.vault.identity.ed25519_pub,
                host=mirror.host,
                port=mirror.port,
            )
            conn = self._connection_for_device(mirror.device_id)
            owns_connection = conn is None
            try:
                if conn is None:
                    conn = await self.dialer.connect(peer)
                await conn.wait_connected()
                session_id = await conn.wait_sync_session()
                if conn.remote_device_id != mirror.device_id:
                    raise HandshakeError(
                        f"connected to an unexpected mirror at {mirror.host}"
                    )
                await self._start_sync_session(
                    conn, mirror, session_id
                )
            except (
                HandshakeError,
                OSError,
                asyncio.TimeoutError,
                ConnectionError,
            ) as exc:
                log.info(
                    "mirror sync to %s remains queued: %s",
                    mirror.device_id,
                    exc,
                )
            finally:
                if owns_connection:
                    await self.dialer.disconnect(
                        self.vault.identity.fingerprint_display
                    )

    async def _start_sync_session(
        self, conn, mirror: TrustedMirror, session_id: str
    ) -> None:
        key = (mirror.device_id, session_id)
        task = self._sync_session_tasks.get(key)
        if task is None or task.done():
            task = asyncio.create_task(
                self._run_sync_session(conn, mirror, session_id)
            )
            self._sync_session_tasks[key] = task
        await task

    async def _run_sync_session(
        self, conn, mirror: TrustedMirror, session_id: str
    ) -> None:
        done_key = (mirror.device_id, session_id)
        pending = []
        try:
            if self.archive is None or self.vault is None:
                log.warning(
                    "cannot run mirror sync session for %s without an archive and vault",
                    mirror.device_id,
                )
                return
            pending = self.archive.pending_sync_events(mirror.device_id)
            for event in pending:
                if self._trusted_mirror_by_id(mirror.device_id) is None:
                    break
                event_id = event["event_id"]
                waiter = asyncio.get_running_loop().create_future()
                self._sync_ack_waiters[
                    (mirror.device_id, event_id, session_id)
                ] = waiter
                outgoing = Envelope.control(
                    self.vault.identity.fingerprint_display,
                    0,
                    CTL_SYNC_EVENT,
                    device_id=self.vault.settings.device_id,
                    event_id=event_id,
                    session_id=session_id,
                    peer=event["peer"],
                    envelope=event["envelope"],
                )
                await conn.send_envelope(outgoing)
                await asyncio.wait_for(waiter, timeout=15.0)
                self.archive.acknowledge_sync_event(
                    mirror.device_id, event_id
                )
            remote_done_received = done_key in self._sync_done_received
            if remote_done_received:
                self._sync_done_received.discard(done_key)
            done_waiter = asyncio.get_running_loop().create_future()
            if not remote_done_received:
                self._sync_done_waiters[done_key] = done_waiter
            done = Envelope.control(
                self.vault.identity.fingerprint_display,
                0,
                CTL_SYNC_DONE,
                device_id=self.vault.settings.device_id,
                session_id=session_id,
            )
            await conn.send_envelope(done)
            if not remote_done_received:
                await asyncio.wait_for(done_waiter, timeout=15.0)
        except (
            HandshakeError,
            OSError,
            asyncio.TimeoutError,
            ConnectionError,
        ) as exc:
            log.info(
                "mirror sync to %s remains queued: %s",
                mirror.device_id,
                exc,
            )
        except Exception:
            log.exception("mirror sync session with %s failed", mirror.device_id)
        finally:
            for event in pending:
                waiter = self._sync_ack_waiters.pop(
                    (mirror.device_id, event["event_id"], session_id), None
                )
                if waiter is not None and not waiter.done():
                    waiter.cancel()
            done_waiter = self._sync_done_waiters.pop(done_key, None)
            if done_waiter is not None and not done_waiter.done():
                done_waiter.cancel()
            self._sync_done_received.discard(done_key)
            self._sync_session_tasks.pop(done_key, None)

    # -- settings ----------------------------------------------------------

    def settings(self) -> Settings:
        assert self.vault is not None
        return self.vault.settings

    def update_settings(self, **kwargs) -> None:
        assert self.vault is not None
        settings = self.vault.settings
        if {
            "primary_device_id",
            "shared_state_version",
            "revoked_mirror_ids",
        } & kwargs.keys():
            raise ValueError("primary mirror state is managed internally")
        is_primary = settings.device_id == settings.primary_device_id
        requested_shared = kwargs.get("shared_settings", settings.shared_settings)
        if not is_primary and (
            requested_shared != settings.shared_settings
            or (
                "archive_enabled" in settings.shared_settings
                and kwargs.get("archive_enabled", settings.archive_enabled)
                != settings.archive_enabled
            )
        ):
            raise ValueError(
                "Only the primary mirror device can change shared settings"
            )
        if not is_primary and (
            kwargs.get("trusted_mirrors", settings.trusted_mirrors)
            != settings.trusted_mirrors
            or kwargs.get("mirror_pairing_key", settings.mirror_pairing_key)
            != settings.mirror_pairing_key
        ):
            raise ValueError(
                "Only the primary mirror device can manage mirror trust"
            )
        old_shared_settings = list(settings.shared_settings)
        old_shared_values = {
            name: getattr(settings, name)
            for name in old_shared_settings
        }
        old_revoked_mirror_ids = set(settings.revoked_mirror_ids)
        old_port = self.vault.settings.listen_port
        old_mirror_ids = {
            mirror.device_id for mirror in self.vault.settings.trusted_mirrors
        }
        self.vault.update_settings(**kwargs)
        new_port = self.vault.settings.listen_port
        new_mirror_ids = {
            mirror.device_id for mirror in self.vault.settings.trusted_mirrors
        }
        added_mirror_ids = new_mirror_ids - old_mirror_ids
        removed_mirror_ids = old_mirror_ids - new_mirror_ids
        for device_id in removed_mirror_ids:
            if self.archive is not None:
                self.archive.revoke_sync_device(device_id)
            self._schedule_coroutine(self._disconnect_trusted_mirror(device_id))
        if is_primary and (added_mirror_ids or removed_mirror_ids):
            settings.revoked_mirror_ids = sorted(
                (old_revoked_mirror_ids | removed_mirror_ids)
                - added_mirror_ids
            )
            self.vault.save()
        shared_changed = is_primary and (
            old_shared_settings != settings.shared_settings
            or any(
                old_shared_values.get(name) != getattr(settings, name)
                for name in set(old_shared_settings) | set(settings.shared_settings)
            )
        )
        if shared_changed or (is_primary and (added_mirror_ids or removed_mirror_ids)):
            self._queue_shared_state_snapshot()
        if added_mirror_ids:
            self._schedule_mirror_sync(connect_all=True)
        # A port change requires restarting the listener (peers must update
        # their address for this install).
        if new_port != old_port and self.listener is not None:
            self._run(self.listener.stop())
            self._run(self.listener.start("0.0.0.0", new_port))
        if new_port != old_port and self.discovery is not None:
            discovery, self.discovery = self.discovery, None
            self._run(discovery.stop())
        if {"presence_enabled", "auto_connect_enabled"} & kwargs.keys() or (
            new_port != old_port
        ):
            self._sync_discovery_service()
        if kwargs.get("auto_connect_enabled") is False:
            self._schedule_coroutine(self._cancel_auto_connect_attempts())

    async def _cancel_auto_connect_attempts(self) -> None:
        tasks = list(self._auto_connect_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _disconnect_trusted_mirror(self, device_id: str) -> None:
        conn = self._connection_for_device(device_id)
        if conn is not None:
            await conn.close("mirror revoked")

    # -- export / import ----------------------------------------------------

    def export_card_json(self) -> str:
        """Public identity card as JSON (safe to share)."""
        assert self.identity is not None
        return self.identity.to_card_json(
            port=self.settings().listen_port,
            address=self.advertised_address() or None,
        )

    def export_bundle(self, path: str) -> None:
        """Export the full identity bundle (keys, peers, settings, history)."""
        assert self.vault is not None
        archive = self.archive.list_files() if self.archive is not None else {}
        text = self.vault.export_bundle(archive)
        Path(path).write_text(text, encoding="utf-8")

    def import_bundle(self, path: str, pin: str | None) -> None:
        
        text = Path(path).read_text(encoding="utf-8")
        vault = Vault.import_bundle(text, vault_path(), pin, archive_dir())
        self._run(self.shutdown())
        self._adopt_vault(vault)
        self.state_changed.emit("imported", "identity imported")

    # -- add a second device (mirror over the encrypted channel) -----------

    def mirror_to(self, fingerprint_display: str) -> bool:
        """Send this device's full bundle (identity, peers, settings,
        history) to a connected peer so it can become a mirror of us.

        The bundle travels inside the already-encrypted channel, so it is
        protected end to end. The receiving device confirms before it
        replaces its own (throwaway) identity.
        """
        assert self.vault is not None
        conn = self._connection_for(fingerprint_display)
        if conn is None:
            self.error.emit("not connected to that peer")
            return False
        archive = self.archive.list_files() if self.archive is not None else {}
        bundle = self.vault.export_bundle(archive)
        env = Envelope.control(
            self.identity.fingerprint_display,
            0,
            CTL_MIRROR,
            bundle=bundle,
            device_id=self.vault.settings.device_id,
            device_public_key=self.vault.settings.device_public_key,
            host=self.advertised_address(),
            listen_port=self.vault.settings.listen_port,
        )
        try:
            self._run(self._send_envelope(conn, env))
        except Exception as exc:
            self.error.emit(f"mirror failed: {exc}")
            return False
        return True

    def approve_mirror(self, fingerprint_display: str) -> bool:
        """Send a bundle after a user approves an authenticated mirror request."""
        if (
            self.vault is not None
            and self.vault.settings.device_id
            != self.vault.settings.primary_device_id
        ):
            self.error.emit("only the primary mirror device can add mirrors")
            return False
        device_id = self._mirror_request_device_ids.get(fingerprint_display)
        device_public_key = self._mirror_request_device_public_keys.get(
            fingerprint_display
        )
        address = self._mirror_request_addresses.get(fingerprint_display)
        if (
            self.vault is None
            or not self.vault.settings.mirror_pairing_key
            or fingerprint_display not in self._mirror_auth_peers
            or not _is_device_id(device_id)
            or not self._is_device_public_key(device_public_key)
            or address is None
        ):
            self._mirror_auth_peers.discard(fingerprint_display)
            self._mirror_request_device_ids.pop(fingerprint_display, None)
            self._mirror_request_device_public_keys.pop(fingerprint_display, None)
            self._mirror_request_addresses.pop(fingerprint_display, None)
            self.error.emit("mirror request is no longer authorized")
            self.disconnect(fingerprint_display)
            return False
        authorized_peers = set(self._mirror_auth_peers)
        mirror = TrustedMirror(
            device_id=device_id,
            label=f"Mirror {device_id[:8]}",
            fingerprint_display=self.vault.identity.fingerprint_display,
            device_public_key=device_public_key,
            host=address[0],
            port=address[1],
        )
        previous_mirrors = list(self.vault.settings.trusted_mirrors)
        previous_revoked_ids = list(self.vault.settings.revoked_mirror_ids)
        self.vault.settings.revoked_mirror_ids = [
            item
            for item in previous_revoked_ids
            if item != device_id
        ]
        self.vault.settings.trusted_mirrors = [
            item
            for item in previous_mirrors
            if item.device_id != device_id
        ]
        self.vault.settings.trusted_mirrors.append(mirror)
        self.vault.save()
        if self.mirror_to(fingerprint_display):
            self._mirror_auth_peers.clear()
            self._mirror_request_device_ids.clear()
            self._mirror_request_device_public_keys.clear()
            self._mirror_request_addresses.clear()
            self.vault.settings.mirror_pairing_key = None
            self.vault.save()
            self._queue_shared_state_snapshot()
            for other_fp in authorized_peers - {fingerprint_display}:
                self.disconnect(other_fp)
            return True
        self.vault.settings.trusted_mirrors = previous_mirrors
        self.vault.settings.revoked_mirror_ids = previous_revoked_ids
        self.vault.save()
        return False

    def reject_mirror_request(self, fingerprint_display: str) -> None:
        self._mirror_auth_peers.discard(fingerprint_display)
        self._mirror_request_device_ids.pop(fingerprint_display, None)
        self._mirror_request_device_public_keys.pop(fingerprint_display, None)
        self._mirror_request_addresses.pop(fingerprint_display, None)
        self.disconnect(fingerprint_display)

    def pending_mirror(self) -> tuple[str, str] | None:
        """The (source fp display, bundle text) awaiting confirmation, if any."""
        return self._pending_mirror

    def accept_mirror(self, pin: str | None) -> bool:
        """Replace this device's identity with the pending mirror bundle.

        The current (throwaway) identity is discarded; the device becomes a
        full copy of the source — same keys, peers, settings and history.
        """
        if self._pending_mirror is None:
            self.error.emit("no mirror to accept")
            return False
        source_fp, bundle = self._pending_mirror
        source_device_id = self._pending_mirror_source_device_id
        source_device_public_key = self._pending_mirror_source_device_public_key
        local_presence_enabled = (
            self.vault.settings.presence_enabled
            if self.vault is not None
            else False
        )
        local_auto_connect_enabled = (
            self.vault.settings.auto_connect_enabled
            if self.vault is not None
            else False
        )
        try:
            vault = Vault.import_bundle(
                bundle, vault_path(), pin, archive_dir(), replace=True
            )
        except VaultError as exc:
            self.error.emit(f"mirror failed: {exc}")
            return False
        self._pending_mirror = None
        self._pending_mirror_source_device_id = None
        self._pending_mirror_source_device_public_key = None
        if self._mirror_setup_device_id is not None:
            vault.settings.device_id = self._mirror_setup_device_id
        if self._mirror_setup_signing_key is not None:
            vault.settings.device_signing_key = (
                self._mirror_setup_signing_key.hex()
            )
        if _is_device_id(source_device_id):
            vault.settings.primary_device_id = source_device_id
        if (
            _is_device_id(source_device_id)
            and self._is_device_public_key(source_device_public_key)
        ):
            vault.settings.trusted_mirrors = [
                mirror
                for mirror in vault.settings.trusted_mirrors
                if mirror.device_id != source_device_id
            ]
            vault.settings.trusted_mirrors.append(
                TrustedMirror(
                    device_id=source_device_id,
                    label="Primary device",
                    fingerprint_display=source_fp,
                    device_public_key=source_device_public_key,
                    host=(
                        self._mirror_setup_primary_host
                        or self._pending_mirror_source_host
                        or ""
                    ),
                    port=(
                        self._mirror_setup_primary_port
                        or self._pending_mirror_source_port
                        or 0
                    ),
                )
            )
        if self._mirror_setup_listen_port is not None:
            vault.settings.listen_port = self._mirror_setup_listen_port
        vault.settings.presence_enabled = local_presence_enabled
        vault.settings.auto_connect_enabled = local_auto_connect_enabled
        vault.save()
        self._mirror_setup_device_id = None
        self._mirror_setup_signing_key = None
        self._mirror_setup_listen_port = None
        self._mirror_setup_primary_host = None
        self._mirror_setup_primary_port = None
        self._run(self.shutdown())
        self._adopt_vault(vault)
        self._schedule_mirror_sync(connect_all=True)
        self.state_changed.emit("imported", "device mirrored")
        return True

    def reject_mirror(self) -> None:
        """Discard a pending mirror without changing this device."""
        pending = self._pending_mirror
        self._pending_mirror = None
        self._pending_mirror_source_device_id = None
        self._pending_mirror_source_device_public_key = None
        self._pending_mirror_source_host = None
        self._pending_mirror_source_port = None
        if pending is not None:
            self.disconnect(pending[0])

    # -- callbacks from the network layer (loop thread) --------------------

    def _on_message(self, fp: str, env: Envelope) -> None:
        if env.type == TYPE_TEXT:
            if self.archive is not None and self.vault is not None:
                if self.should_archive_chat(fp):
                    is_new = self.archive.append(fp, env.__dict__)
                else:
                    is_new = self.archive.mark_sync_seen(env.id)
                if is_new:
                    self._queue_message_sync(fp, env)
        elif env.type == TYPE_CONTROL and env.payload.get("subtype") == CTL_MIRROR:
            # A peer is offering to mirror us. Hold the bundle until the
            # user confirms (accepting replaces this device's identity).
            self._pending_mirror = (fp, env.payload.get("bundle", ""))
            device_id = env.payload.get("device_id")
            self._pending_mirror_source_device_id = (
                device_id if _is_device_id(device_id) else None
            )
            device_public_key = env.payload.get("device_public_key")
            self._pending_mirror_source_device_public_key = (
                device_public_key
                if self._is_device_public_key(device_public_key)
                else None
            )
            source_host = env.payload.get("host")
            source_port = env.payload.get("listen_port")
            self._pending_mirror_source_host = (
                source_host if isinstance(source_host, str) else None
            )
            self._pending_mirror_source_port = (
                source_port
                if type(source_port) is int and 1 <= source_port <= 65535
                else None
            )
            self.mirror_received.emit(fp)
        elif env.type == TYPE_CONTROL and env.payload.get("subtype") in {
            CTL_PARTITION_LIST_REQUEST,
            CTL_PARTITION_LIST,
        }:
            if env.sender != fp:
                self.error.emit("Partition sender did not match the peer")
                return
            self._handle_partition_control(fp, env)
            return
        elif env.type == TYPE_CONTROL and env.payload.get("subtype") in {
            CTL_FILE_OFFER,
            CTL_FILE_ACCEPT,
            CTL_FILE_REJECT,
            CTL_FILE_CHUNK,
            CTL_FILE_COMPLETE,
            CTL_FILE_ERROR,
        }:
            if env.sender != fp:
                self.error.emit("file-transfer sender did not match the peer")
                return
            self._handle_file_control(fp, env)
            return
        elif (
            env.type == TYPE_CONTROL
            and env.payload.get("subtype") == CTL_SYNC_EVENT
        ):
            self._receive_sync_event(fp, env)
            return
        elif (
            env.type == TYPE_CONTROL
            and env.payload.get("subtype") == CTL_SYNC_ACK
        ):
            self._receive_sync_ack(fp, env)
            return
        elif (
            env.type == TYPE_CONTROL
            and env.payload.get("subtype") == CTL_SYNC_REQUEST
        ):
            self._receive_sync_request(fp, env)
            return
        elif (
            env.type == TYPE_CONTROL
            and env.payload.get("subtype") == CTL_SYNC_DONE
        ):
            self._receive_sync_done(fp, env)
            return
        elif (
            env.type == TYPE_CONTROL
            and env.payload.get("subtype") == CTL_MIRROR_REQUEST
            and fp in self._mirror_auth_peers
        ):
            device_id = env.payload.get("device_id")
            device_public_key = env.payload.get("device_public_key")
            listen_port = env.payload.get("listen_port")
            connection = self._connection_for(fp)
            remote_host = (
                connection.peer.host
                if connection is not None and connection.peer is not None
                else ""
            )
            if _is_device_id(device_id) and self._is_device_public_key(
                device_public_key
            ) and type(listen_port) is int and 1 <= listen_port <= 65535 and remote_host:
                self._mirror_request_device_ids[fp] = device_id
                self._mirror_request_device_public_keys[fp] = device_public_key
                self._mirror_request_addresses[fp] = (remote_host, listen_port)
                self.mirror_requested.emit(fp)
            else:
                self._mirror_auth_peers.discard(fp)
                self._mirror_request_device_ids.pop(fp, None)
                self._mirror_request_device_public_keys.pop(fp, None)
                self._mirror_request_addresses.pop(fp, None)
                self.error.emit("mirror request has invalid device credentials")
        elif env.type == TYPE_MEDIA:
            if env.sender != fp:
                self.error.emit("media sender did not match the peer")
                return
            self._handle_media(fp, env)
            return
        self.message_received.emit(fp, env)

    def _receive_sync_event(self, fp: str, env: Envelope) -> None:
        if self.vault is None or self.archive is None:
            return
        payload = env.payload
        source_device_id = payload.get("device_id")
        event_id = payload.get("event_id")
        session_id = payload.get("session_id")
        peer = payload.get("peer")
        message = payload.get("envelope")
        mirror = (
            self._trusted_mirror_by_id(source_device_id)
            if isinstance(source_device_id, str)
            else None
        )
        is_text = isinstance(message, dict) and message.get("type") == TYPE_TEXT
        is_shared_state = (
            isinstance(message, dict)
            and message.get("type") == TYPE_SYNC_STATE
        )
        shared_state = (
            self._parse_shared_state_snapshot(message)
            if is_shared_state
            else None
        )
        if (
            mirror is None
            or mirror.fingerprint_display != fp
            or fp != self.vault.identity.fingerprint_display
            or env.sender != fp
            or source_device_id == self.vault.settings.device_id
            or not _is_message_id(event_id)
            or not _is_message_id(session_id)
            or not isinstance(peer, str)
            or not isinstance(message, dict)
            or message.get("id") != event_id
            or not (is_text or is_shared_state)
            or not isinstance(message.get("sender"), str)
            or type(message.get("seq")) is not int
            or message.get("seq") < 1
            or type(message.get("ts")) not in (int, float)
            or not math.isfinite(message["ts"])
            or message.get("group") is not None
            and not isinstance(message.get("group"), str)
            or not isinstance(message.get("payload"), dict)
            or (is_text and not isinstance(message["payload"].get("text"), str))
            or (
                is_shared_state
                and (
                    shared_state is None
                    or peer != self.vault.identity.fingerprint_display
                    or message.get("sender")
                    != self.vault.identity.fingerprint_display
                )
            )
        ):
            log.warning("rejected invalid sync event from %s", fp)
            return
        try:
            peer_fp = fingerprint_parse(peer)
            sender_fp = fingerprint_parse(message["sender"])
        except ValueError:
            log.warning("rejected sync event with invalid message fingerprints")
            return
        if sender_fp not in (peer_fp, self.vault.identity.fingerprint):
            log.warning("rejected sync event with inconsistent message sender")
            return
        forward_event = False
        if is_shared_state:
            if message["seq"] <= self.vault.settings.shared_state_version:
                self.archive.mark_sync_seen(event_id)
            else:
                assert shared_state is not None
                old_peers = list(self.vault.peers)
                old_shared_settings = list(self.vault.settings.shared_settings)
                old_shared_values = {
                    name: getattr(self.vault.settings, name)
                    for name in old_shared_settings
                }
                old_mirrors = list(self.vault.settings.trusted_mirrors)
                old_mirror_ids = {
                    mirror.device_id for mirror in old_mirrors
                }
                old_revoked_ids = set(
                    self.vault.settings.revoked_mirror_ids
                )
                peers, shared_settings, values, mirrors, revoked_ids = (
                    shared_state
                )
                self.vault.peers = peers
                self.vault.settings.shared_settings = shared_settings
                self.vault.settings.shared_state_version = message["seq"]
                self.vault.settings.trusted_mirrors = mirrors
                self.vault.settings.revoked_mirror_ids = revoked_ids
                for name, value in values.items():
                    setattr(self.vault.settings, name, value)
                self.vault.save()
                self.archive.mark_sync_seen(event_id)
                if old_peers != peers:
                    self.peers_changed.emit()
                if (
                    old_shared_settings != shared_settings
                    or any(
                        old_shared_values.get(name) != getattr(
                            self.vault.settings, name
                        )
                        for name in set(old_shared_settings) | set(shared_settings)
                    )
                    or old_mirrors != mirrors
                    or old_revoked_ids != set(revoked_ids)
                ):
                    self.settings_changed.emit()
                removed_devices = old_mirror_ids - {
                    mirror.device_id for mirror in mirrors
                }
                removed_devices.update(set(revoked_ids) - old_revoked_ids)
                for device_id in removed_devices:
                    if self.archive is not None:
                        self.archive.revoke_sync_device(device_id)
                    self._schedule_coroutine(
                        self._disconnect_trusted_mirror(device_id)
                    )
                removed_peers = {
                    item.fingerprint_display for item in old_peers
                } - {item.fingerprint_display for item in peers}
                for fingerprint in removed_peers:
                    conn = self._connection_for(fingerprint)
                    if conn is not None:
                        self._schedule_coroutine(
                            conn.close("peer removed from primary device")
                        )
                forward_event = True
        elif self.vault.settings.archive_enabled:
            is_new = self.archive.append(peer, message)
            forward_event = is_new
        else:
            is_new = self.archive.mark_sync_seen(event_id)
            forward_event = is_new
        if forward_event and is_text:
            synced_envelope = Envelope(
                type=message["type"],
                sender=message["sender"],
                seq=int(message.get("seq", 0)),
                ts=float(message.get("ts", 0.0)),
                payload=message["payload"],
                group=message.get("group"),
                id=event_id,
            )
            self.message_received.emit(peer, synced_envelope)
        if forward_event:
            other_devices = [
                item.device_id
                for item in self.vault.settings.trusted_mirrors
                if item.device_id != source_device_id
            ]
            self.archive.queue_sync_event(
                peer, message, other_devices, exclude_device_id=source_device_id
            )
            if other_devices:
                self._schedule_mirror_sync()
        self._schedule_coroutine(
            self._send_sync_ack(source_device_id, event_id, session_id)
        )

    def _parse_shared_state_snapshot(
        self, message: dict
    ) -> tuple[
        list[Peer], list[str], dict[str, Any], list[TrustedMirror], list[str]
    ] | None:
        if self.vault is None:
            return None
        payload = message.get("payload")
        if (
            not isinstance(payload, dict)
            or payload.get("author_device_id")
            != self.vault.settings.primary_device_id
        ):
            return None
        signature = payload.get("signature")
        primary_id = self.vault.settings.primary_device_id
        primary_mirror = self._trusted_mirror_by_id(primary_id)
        if self.vault.settings.device_id == primary_id:
            primary_public_key = self.vault.settings.device_public_key
        elif (
            primary_mirror is not None
            and primary_mirror.fingerprint_display
            == self.vault.identity.fingerprint_display
        ):
            primary_public_key = primary_mirror.device_public_key
        else:
            return None
        if not isinstance(signature, str) or not primary_public_key:
            return None
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                Ed25519PublicKey,
            )

            Ed25519PublicKey.from_public_bytes(
                b64_decode(primary_public_key)
            ).verify(
                b64_decode(signature),
                _shared_state_signing_bytes(message),
            )
        except (InvalidSignature, binascii.Error, TypeError, ValueError):
            return None

        peer_data = payload.get("peers")
        shared_settings = payload.get("shared_settings")
        values = payload.get("values")
        mirror_data = payload.get("mirrors")
        revoked_ids = payload.get("revoked_mirror_ids")
        if (
            not isinstance(peer_data, list)
            or not isinstance(shared_settings, list)
            or not all(
                isinstance(name, str) and name in SHAREABLE_SETTINGS
                for name in shared_settings
            )
            or len(set(shared_settings)) != len(shared_settings)
            or not isinstance(values, dict)
            or set(values) != set(shared_settings)
            or not isinstance(mirror_data, list)
            or not isinstance(revoked_ids, list)
            or not all(_is_device_id(item) for item in revoked_ids)
            or len(set(revoked_ids)) != len(revoked_ids)
            or primary_id in revoked_ids
        ):
            return None
        if any(
            name == "archive_enabled" and type(values[name]) is not bool
            for name in shared_settings
        ):
            return None
        peers = []
        seen_fingerprints: set[str] = set()
        mirrors = []
        seen_device_ids: set[str] = set()
        local_device_id = self.vault.settings.device_id
        try:
            for item in mirror_data:
                if not isinstance(item, dict):
                    return None
                mirror = TrustedMirror.from_dict(item)
                if (
                    not _is_device_id(mirror.device_id)
                    or mirror.fingerprint_display
                    != self.vault.identity.fingerprint_display
                    or mirror.device_id in seen_device_ids
                ):
                    return None
                seen_device_ids.add(mirror.device_id)
                if (
                    mirror.device_id != local_device_id
                    and mirror.device_id not in revoked_ids
                    and mirror.device_public_key
                ):
                    mirrors.append(mirror)
            if primary_id not in seen_device_ids:
                return None

            for item in peer_data:
                if not isinstance(item, dict):
                    return None
                if (
                    not isinstance(item.get("alias"), str)
                    or not isinstance(item.get("x25519_pub"), str)
                    or not isinstance(item.get("ed25519_pub"), str)
                    or not isinstance(item.get("host"), str)
                    or type(item.get("port")) is not int
                    or not 0 <= item["port"] <= 65535
                    or (
                        item.get("psk") is not None
                        and not isinstance(item.get("psk"), str)
                    )
                ):
                    return None
                peer = Peer.from_dict(item)
                if (
                    not isinstance(peer.alias, str)
                    or not isinstance(peer.host, str)
                    or not 0 <= peer.port <= 65535
                    or len(peer.x25519_pub) != 32
                    or len(peer.ed25519_pub) != 32
                    or peer.fingerprint == self.vault.identity.fingerprint
                    or peer.fingerprint_display in seen_fingerprints
                ):
                    return None
                seen_fingerprints.add(peer.fingerprint_display)
                peers.append(peer)
        except (binascii.Error, KeyError, TypeError, ValueError):
            return None
        return peers, list(shared_settings), values, mirrors, list(revoked_ids)

    def _receive_sync_ack(self, fp: str, env: Envelope) -> None:
        if self.vault is None:
            return
        device_id = env.payload.get("device_id")
        event_id = env.payload.get("event_id")
        session_id = env.payload.get("session_id")
        mirror = (
            self._trusted_mirror_by_id(device_id)
            if isinstance(device_id, str)
            else None
        )
        if (
            mirror is None
            or mirror.fingerprint_display != fp
            or env.sender != fp
            or not _is_message_id(event_id)
            or not _is_message_id(session_id)
        ):
            log.warning("rejected invalid sync acknowledgement from %s", fp)
            return
        waiter = self._sync_ack_waiters.get((device_id, event_id, session_id))
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    def _receive_sync_request(self, fp: str, env: Envelope) -> None:
        if self.vault is None:
            return
        device_id = env.payload.get("device_id")
        session_id = env.payload.get("session_id")
        mirror = (
            self._trusted_mirror_by_id(device_id)
            if isinstance(device_id, str)
            else None
        )
        conn = (
            self._connection_for_device(device_id, session_id)
            if isinstance(device_id, str) and isinstance(session_id, str)
            else None
        )
        if (
            mirror is None
            or mirror.fingerprint_display != fp
            or fp != self.vault.identity.fingerprint_display
            or env.sender != fp
            or not _is_message_id(session_id)
            or conn is None
        ):
            log.warning("rejected invalid sync request from %s", fp)
            return
        if self.archive is None or conn is None:
            log.warning("cannot start mirror sync session from %s", fp)
            return
        self._schedule_coroutine(
            self._start_sync_session(conn, mirror, session_id)
        )

    def _receive_sync_done(self, fp: str, env: Envelope) -> None:
        if self.vault is None:
            return
        device_id = env.payload.get("device_id")
        session_id = env.payload.get("session_id")
        mirror = (
            self._trusted_mirror_by_id(device_id)
            if isinstance(device_id, str)
            else None
        )
        if (
            mirror is None
            or mirror.fingerprint_display != fp
            or env.sender != fp
            or not _is_message_id(session_id)
        ):
            log.warning("rejected invalid sync completion from %s", fp)
            return
        done_key = (device_id, session_id)
        waiter = self._sync_done_waiters.get(done_key)
        if waiter is not None and not waiter.done():
            waiter.set_result(None)
        else:
            self._sync_done_received.add(done_key)

    async def _send_sync_ack(
        self, device_id: str, event_id: str, session_id: str
    ) -> None:
        conn = self._connection_for_device(device_id, session_id)
        if conn is None:
            log.warning("cannot acknowledge sync event: mirror disconnected")
            return
        assert self.identity is not None and self.vault is not None
        ack = Envelope.control(
            self.identity.fingerprint_display,
            0,
            CTL_SYNC_ACK,
            device_id=self.vault.settings.device_id,
            event_id=event_id,
            session_id=session_id,
        )
        try:
            await conn.send_envelope(ack)
        except (ConnectionError, OSError) as exc:
            log.info("could not acknowledge sync event %s: %s", event_id, exc)

    def _schedule_coroutine(self, coro) -> None:
        loop = self._loop
        if loop is None or not loop.is_running():
            coro.close()
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is loop:
            loop.create_task(coro)
        else:
            asyncio.run_coroutine_threadsafe(coro, loop)

    def _on_state(self, fp: str, state: str) -> None:
        self.state_changed.emit(fp, state)
        if state == ConnState.CONNECTED.value:
            self._schedule_coroutine(self._retry_paused_file_offers(fp))
        if (
            self.identity is not None
            and fp == self.identity.fingerprint_display
            and state == ConnState.CONNECTED.value
        ):
            self._schedule_mirror_sync()

    async def _retry_paused_file_offers(self, fingerprint_display: str) -> None:
        for transfer_id, transfer in list(self._outgoing_files.items()):
            if (
                transfer["peer"] != fingerprint_display
                or transfer.get("status") != "paused"
            ):
                continue
            transfer["status"] = "active"
            try:
                await self._send_transfer_control(
                    fingerprint_display,
                    CTL_FILE_OFFER,
                    transfer_id=transfer_id,
                    name=transfer["name"],
                    size=transfer["size"],
                )
                self.file_transfer_updated.emit(
                    fingerprint_display,
                    transfer_id,
                    "Retrying from the beginning",
                )
            except Exception as exc:
                transfer["status"] = "paused"
                self.error.emit(f"could not retry file offer: {exc}")

    def _on_closed(self, fp: str, reason: str | None) -> None:
        self.drop_call(fp)
        self._mirror_auth_peers.discard(fp)
        self._mirror_request_device_ids.pop(fp, None)
        self._mirror_request_device_public_keys.pop(fp, None)
        self._mirror_request_addresses.pop(fp, None)
        for transfer_id, transfer in list(self._outgoing_files.items()):
            if transfer["peer"] == fp:
                transfer["status"] = "paused"
                self.file_transfer_updated.emit(
                    fp, transfer_id, "Paused; reconnect to retry"
                )
        for transfer_id, offer in list(self._incoming_file_offers.items()):
            if offer["peer"] == fp:
                self._incoming_file_offers.pop(transfer_id, None)
        for transfer_id, transfer in list(self._incoming_files.items()):
            if transfer["peer"] == fp:
                stream = transfer["stream"]
                if stream is not None:
                    stream.close()
                transfer["stream"] = None
                transfer["paused"] = True
                self.file_transfer_updated.emit(
                    fp, transfer_id, "Paused; reconnect to resume"
                )
        self.connection_lost.emit(fp, reason or "connection lost")

    @staticmethod
    def _is_device_public_key(value: object) -> bool:
        if not isinstance(value, str):
            return False
        try:
            return len(b64_decode(value)) == 32
        except (binascii.Error, ValueError, TypeError):
            return False
