"""Message envelopes and control subtypes (PROTOCOL.md §7)."""

from __future__ import annotations

import base64
import os
import time
from dataclasses import dataclass, field
from typing import Any

# Message types
TYPE_TEXT = "text"
TYPE_TYPING = "typing"
TYPE_CONTROL = "control"
TYPE_MEDIA = "media"  # Phase 7 (voice active; screen share scaffolded)
TYPE_SYNC_STATE = "sync_state"

# Control subtypes
CTL_KEYCHECK = "keycheck"
CTL_PING = "ping"
CTL_PONG = "pong"
CTL_CONNECT = "connect"
CTL_DISCONNECT = "disconnect"
CTL_ROTATE = "rotate"
CTL_MIRROR = "mirror"
CTL_MIRROR_REQUEST = "mirror_request"
CTL_SYNC_EVENT = "sync_event"
CTL_SYNC_ACK = "sync_ack"
CTL_SYNC_REQUEST = "sync_request"
CTL_SYNC_DONE = "sync_done"
CTL_FILE_OFFER = "file_offer"
CTL_FILE_ACCEPT = "file_accept"
CTL_FILE_REJECT = "file_reject"
CTL_FILE_CHUNK = "file_chunk"
CTL_FILE_COMPLETE = "file_complete"
CTL_FILE_ERROR = "file_error"
CTL_FILE_RESUME = "file_resume"
CTL_PARTITION_LIST_REQUEST = "partition_list_request"
CTL_PARTITION_LIST = "partition_list"
CTL_PARTITION_FETCH = "partition_fetch"
CTL_PARTITION_FETCH_ERROR = "partition_fetch_error"

# Media subtypes
CTL_MEDIA_OFFER = "media_offer"
CTL_MEDIA_ANSWER = "media_answer"
CTL_MEDIA_REJECT = "media_reject"
CTL_MEDIA_HANGUP = "hangup"
CTL_MEDIA_DATA = "data"

# Voice-call codec profile (no SDP — we carry media ourselves; see PLAN.md
# Phase 7). "voice" = Opus mono 48 kHz, 20 ms frames.
MEDIA_VOICE = "voice"
MEDIA_VIDEO = "video"
VOICE_PROFILE = "opus/48k/mono/20ms"

# Screen share subtypes
CTL_SCREEN_SHARE_CONFIG = "screen_share_config"
CTL_SCREEN_SHARE_START = "screen_share_start"
CTL_SCREEN_SHARE_STOP = "screen_share_stop"


def b64_encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64_decode(text: str) -> bytes:
    return base64.b64decode(text)


def new_message_id() -> str:
    """Globally unique message id (128 random bits, base64url).

    Assigned once by the sender; used for deduplication and sync so the
    same message is never stored twice, no matter how many times or from
    how many devices it is seen.
    """
    return base64.urlsafe_b64encode(os.urandom(16)).decode("ascii").rstrip("=")


@dataclass
class Envelope:
    type: str
    sender: str  # fingerprint display form
    seq: int
    ts: float
    payload: dict[str, Any] = field(default_factory=dict)
    group: str | None = None
    id: str = field(default_factory=new_message_id)

    def to_json(self) -> bytes:
        import json

        doc = {
            "type": self.type,
            "sender": self.sender,
            "group": self.group,
            "seq": self.seq,
            "ts": self.ts,
            "payload": self.payload,
            "id": self.id,
        }
        return json.dumps(doc, sort_keys=True).encode("utf-8")

    @classmethod
    def from_json(cls, data: bytes) -> "Envelope":
        import json

        doc = json.loads(data)
        return cls(
            type=doc["type"],
            sender=doc["sender"],
            group=doc.get("group"),
            seq=int(doc["seq"]),
            ts=float(doc["ts"]),
            payload=doc.get("payload", {}),
            id=doc.get("id") or new_message_id(),
        )

    # -- constructors ------------------------------------------------------

    @classmethod
    def text(cls, sender: str, seq: int, text: str, group: str | None = None) -> "Envelope":
        return cls(
            type=TYPE_TEXT,
            sender=sender,
            seq=seq,
            ts=time.time(),
            payload={"text": text},
            group=group,
        )

    @classmethod
    def typing(cls, sender: str, seq: int) -> "Envelope":
        return cls(type=TYPE_TYPING, sender=sender, seq=seq, ts=time.time())

    @classmethod
    def control(
        cls, sender: str, seq: int, subtype: str, **extra: Any
    ) -> "Envelope":
        payload = {"subtype": subtype, **extra}
        return cls(type=TYPE_CONTROL, sender=sender, seq=seq, ts=time.time(), payload=payload)

    @classmethod
    def media_offer(
        cls, sender: str, seq: int, media_type: str, profile: str,
        initiator: bool, *, types: list[str] | None = None,
        profiles: dict[str, str] | None = None,
    ) -> "Envelope":
        """Offer a media call. ``type``/``profile`` are the legacy single-media
        fields (kept so voice-only peers keep working); ``types``/``profiles``
        are the new multi-media form — the list of media types the caller will
        stream and the per-type codec profile. When omitted they default to the
        single legacy media, so an old peer reading this still gets voice."""
        payload = {"action": "offer", "type": media_type, "profile": profile,
                   "initiator": initiator}
        if types is not None:
            payload["types"] = list(types)
        if profiles is not None:
            payload["profiles"] = dict(profiles)
        return cls(type=TYPE_MEDIA, sender=sender, seq=seq, ts=time.time(),
                   payload=payload)

    @classmethod
    def media_answer(
        cls, sender: str, seq: int, media_type: str, profile: str,
        initiator: bool, *, types: list[str] | None = None,
        profiles: dict[str, str] | None = None,
    ) -> "Envelope":
        """Answer a media call. Same dual-field shape as :meth:`media_offer`;
        ``types`` is the subset the callee will actually stream (the
        intersection of what it was offered and what it can do)."""
        payload = {"action": "answer", "type": media_type, "profile": profile,
                   "initiator": initiator}
        if types is not None:
            payload["types"] = list(types)
        if profiles is not None:
            payload["profiles"] = dict(profiles)
        return cls(type=TYPE_MEDIA, sender=sender, seq=seq, ts=time.time(),
                   payload=payload)

    @classmethod
    def media_reject(cls, sender: str, seq: int, reason: str) -> "Envelope":
        return cls(
            type=TYPE_MEDIA,
            sender=sender,
            seq=seq,
            ts=time.time(),
            payload={"action": "reject", "type": "media", "reason": reason},
        )

    @classmethod
    def media_hangup(cls, sender: str, seq: int) -> "Envelope":
        return cls(
            type=TYPE_MEDIA,
            sender=sender,
            seq=seq,
            ts=time.time(),
            payload={"action": "hangup"},
        )

    @classmethod
    def media_data(
        cls, sender: str, seq: int, payload: bytes, *,
        mute: bool = False, seq_offset: int = 0,
    ) -> "Envelope":
        """One 20 ms Opus packet of a live call, base64-encoded into the
        envelope. ``mute`` carries a silence frame during mute; ``seq_offset``
        is the sender's per-call frame counter (0-based)."""
        return cls(
            type=TYPE_MEDIA,
            sender=sender,
            seq=seq,
            ts=time.time(),
            payload={"action": "data", "payload": b64_encode(payload),
                     "mute": mute, "seq_offset": seq_offset},
        )

    @classmethod
    def media_video(
        cls, sender: str, seq: int, payload: bytes, *,
        seq_offset: int = 0,
    ) -> "Envelope":
        """One VP8 video packet of a live call, base64-encoded into the
        envelope. ``seq_offset`` is the sender's per-call frame counter
        (0-based) so the receiver can drop out-of-order/stale frames. A video
        frame is a few hundred bytes to a few KB, far under the frame limit."""
        return cls(
            type=TYPE_MEDIA,
            sender=sender,
            seq=seq,
            ts=time.time(),
            payload={"action": "video", "payload": b64_encode(payload),
                     "seq_offset": seq_offset},
        )

    @classmethod
    def screen_share_config(
        cls, sender: str, seq: int, enabled: bool, frame_rate: str, bitrate_tier: str
    ) -> "Envelope":
        return cls(
            type=TYPE_MEDIA,
            sender=sender,
            seq=seq,
            ts=time.time(),
            payload={
                "type": "screen_share_config",
                "enabled": enabled,
                "frame_rate": frame_rate,
                "bitrate_tier": bitrate_tier,
            },
        )

    @classmethod
    def screen_share_start(cls, sender: str, seq: int) -> "Envelope":
        return cls(
            type=TYPE_MEDIA,
            sender=sender,
            seq=seq,
            ts=time.time(),
            payload={"type": "screen_share_start"},
        )

    @classmethod
    def screen_share_stop(cls, sender: str, seq: int) -> "Envelope":
        return cls(
            type=TYPE_MEDIA,
            sender=sender,
            seq=seq,
            ts=time.time(),
            payload={"type": "screen_share_stop"},
        )


# -- media-envelope readers -------------------------------------------------
def media_env_types(env: Envelope) -> list[str]:
    """The media types an offer/answer envelope carries. New peers send a
    ``types`` list; a voice-only (legacy) peer sends a single ``type`` —
    which we normalise to a one-element list."""
    types = env.payload.get("types")
    if types:
        return [t for t in types if t in (MEDIA_VOICE, MEDIA_VIDEO)]
    t = env.payload.get("type")
    return [t] if t in (MEDIA_VOICE, MEDIA_VIDEO) else []


def media_env_profiles(env: Envelope) -> dict[str, str]:
    """The per-type codec profiles an offer/answer envelope carries (new
    ``profiles`` map, else the legacy single ``type``/``profile`` pair)."""
    profiles = env.payload.get("profiles")
    if profiles:
        return {t: str(p) for t, p in profiles.items()}
    t = env.payload.get("type")
    if t and env.payload.get("profile"):
        return {t: str(env.payload["profile"])}
    return {}
