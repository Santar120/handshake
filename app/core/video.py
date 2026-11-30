"""VP8 video codec for video calls (Phase 7, step 5).

Mirrors :mod:`handshake.core.audio`: a small, self-contained codec wrapper
around PyAV's ``av.codec`` API. We carry video ourselves over the encrypted
channel — no WebRTC.

VP8 (``libvpx``) is chosen deliberately over H.264: PyAV's binary wheels
ship libvpx on both macOS and Windows (the H.264 encoder is only present in
some platform builds), and VP8's low-latency mode suits a live 1:1 chat
call. Frames are small by design — 320×180 at 10 fps, ~512 kbps — because
this is a face-to-face chat call, not a video stream; the packets are a few
hundred bytes to a few KB, comfortably inside the channel's frame limit.

``Vp8Codec`` encodes RGB frames (``numpy`` ``(H, W, 3)`` uint8, or ``bytes``
raw RGB) to a single VP8 packet each and decodes packets back to RGB bytes.
Feed frames continuously; like Opus, the decoder applies a small, bounded
delay, so a receiver reorders/drops frames by their per-call ``seq_offset``
rather than by position.
"""

from __future__ import annotations

import av
import numpy as np

from ..protocol.messages import b64_decode, b64_encode

__all__ = ["Vp8Codec", "VIDEO_WIDTH", "VIDEO_HEIGHT", "VIDEO_FPS", "VIDEO_BIT_RATE"]

# Deliberately small: a 1:1 call, not a video stream. 320×180 @ 10 fps keeps
# packets tiny (a few hundred bytes, keyframes a few KB) over the TCP channel.
VIDEO_WIDTH = 320
VIDEO_HEIGHT = 180
VIDEO_FPS = 10
VIDEO_BIT_RATE = 512_000

# One wire packet of video, base64-encoded (mirrors the audio "data" action).
VIDEO_ACTION = "video"


class Vp8Codec:
    """Encode/decode 320×180 RGB frames to/from VP8 packets.

    ``encode_frame`` takes one RGB frame (``(H, W, 3)`` uint8 ndarray or
    ``W*H*3`` raw bytes) and returns a single VP8 packet as ``bytes`` (the
    first keyframe is emitted up front, so the first encoded frame is a
    keyframe). ``decode_packet`` returns the RGB ``bytes`` for a packet, or
    None when the decoder is still buffering (VP8's small delay).
    """

    def __init__(
        self,
        width: int = VIDEO_WIDTH,
        height: int = VIDEO_HEIGHT,
        bit_rate: int = VIDEO_BIT_RATE,
    ) -> None:
        if width % 2 or height % 2:
            raise ValueError("width and height must be even (yuv420p)")
        self._width = width
        self._height = height
        self._enc = av.codec.Codec("libvpx", "w").create("video")
        self._enc.width = width
        self._enc.height = height
        self._enc.pix_fmt = "yuv420p"
        self._enc.bit_rate = bit_rate
        self._enc.open()
        self._dec = av.codec.Codec("libvpx", "r").create("video")
        self._dec.open()
        self._pts = 0
        self._flushed = False

    @property
    def width(self) -> int:
        return self._width

    @property
    def height(self) -> int:
        return self._height

    @property
    def frame_bytes(self) -> int:
        return self._width * self._height * 3

    def _to_frame(self, rgb: np.ndarray) -> av.VideoFrame:
        f = av.VideoFrame.from_ndarray(rgb, format="rgb24")
        f = f.reformat(format="yuv420p")
        f.pts = self._pts
        self._pts += 1
        return f

    def encode_frame(self, frame: np.ndarray | bytes) -> bytes:
        """Encode one RGB frame to a single VP8 packet (bytes)."""
        if isinstance(frame, (bytes, bytearray)):
            if len(frame) != self.frame_bytes:
                raise ValueError(
                    f"expected {self.frame_bytes} bytes of RGB, got {len(frame)}"
                )
            rgb = np.frombuffer(frame, dtype=np.uint8).reshape(
                self._height, self._width, 3
            )
        else:
            rgb = frame
        if rgb.shape != (self._height, self._width, 3):
            raise ValueError(f"expected ({self._height}, {self._width}, 3), got {rgb.shape}")
        # VP8 emits exactly one packet per input frame (verified: zero
        # empty-encodes across bursts), so no None-flush fallback is needed.
        # (Sending None would permanently EOF the encoder.)
        packets = list(self._enc.encode(self._to_frame(np.ascontiguousarray(rgb))))
        if not packets:
            return b""
        return bytes(packets[0])

    def decode_packet(self, packet: bytes) -> bytes | None:
        """Decode one VP8 packet to RGB bytes, or None while the decoder is
        buffering (bounded delay at the start of a stream)."""
        if not packet:
            return None
        out = self._dec.decode(av.packet.Packet(packet))
        if not out:
            return None
        frame = out[0]
        if frame.format.name != "rgb24":
            frame = frame.reformat(format="rgb24")
        return frame.to_ndarray(format="rgb24").tobytes()

    # -- wire helpers -----------------------------------------------------
    def encode_wire(self, frame: np.ndarray | bytes) -> dict:
        """Encode a frame and return the media payload dict
        ``{"payload": base64}`` for the ``video`` envelope action."""
        packet = self.encode_frame(frame)
        return {"payload": b64_encode(packet)} if packet else {}

    def decode_wire(self, payload: dict) -> bytes | None:
        """Inverse of :meth:`encode_wire`: base64 -> decode -> RGB bytes."""
        raw = payload.get("payload")
        if not raw:
            return None
        try:
            return self.decode_packet(b64_decode(raw))
        except Exception:
            return None

    def flush(self) -> list[bytes]:
        """Flush the encoder; return any trailing packets.

        Idempotent: sending ``None`` to the encoder permanently ends it, so
        only the first call actually flushes.
        """
        if self._flushed:
            return []
        self._flushed = True
        return [bytes(p) for p in self._enc.encode(None)]
