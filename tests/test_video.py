"""Headless tests for the VP8 video codec (Phase 7, step 5).

Synthetic moving-gradient frames stand in for camera frames. Like the Opus
tests, these run fully offline — ``av``'s libvpx encoder/decoder is built
into the PyAV wheels on every platform.
"""

from __future__ import annotations

import numpy as np
import pytest

from app.core.video import (
    VIDEO_BIT_RATE,
    VIDEO_FPS,
    VIDEO_HEIGHT,
    VIDEO_WIDTH,
    Vp8Codec,
)
from app.protocol.messages import b64_decode, b64_encode


def _frame(i: int) -> np.ndarray:
    """A 320×180 RGB test frame that changes with ``i`` (moving pattern)."""
    yy, xx = np.mgrid[0:VIDEO_HEIGHT, 0:VIDEO_WIDTH]
    rgb = np.zeros((VIDEO_HEIGHT, VIDEO_WIDTH, 3), np.uint8)
    rgb[..., 0] = (xx + i * 25) % 256
    rgb[..., 1] = (yy + i * 25) % 256
    rgb[..., 2] = (xx + yy + i * 50) % 256
    return rgb


def _as_rgb(raw: bytes) -> np.ndarray:
    return np.frombuffer(raw, dtype=np.uint8).reshape(
        VIDEO_HEIGHT, VIDEO_WIDTH, 3
    ).astype(int)


def _fid(a: np.ndarray, b: np.ndarray) -> float:
    """Mean absolute difference between two RGB frames (0 = identical)."""
    return float(np.abs(a.astype(int) - b.astype(int)).mean())


def test_constants():
    assert (VIDEO_WIDTH, VIDEO_HEIGHT) == (320, 180)
    assert VIDEO_FPS == 10
    assert VIDEO_BIT_RATE == 512_000
    c = Vp8Codec()
    assert (c.width, c.height) == (320, 180)
    assert c.frame_bytes == 320 * 180 * 3


def test_odd_dimensions_rejected():
    with pytest.raises(ValueError):
        Vp8Codec(width=321, height=180)


def test_encode_frame_bytes_roundtrip():
    c = Vp8Codec()
    packet = c.encode_frame(_frame(0).tobytes())  # raw bytes input path
    assert isinstance(packet, (bytes, bytearray))
    assert len(packet) > 0
    dec = Vp8Codec()
    out = dec.decode_packet(bytes(packet))
    assert out is not None
    assert len(out) == c.frame_bytes


def test_wrong_input_shape_rejected():
    c = Vp8Codec()
    with pytest.raises(ValueError):
        c.encode_frame(np.zeros((4, 4, 3), np.uint8))
    with pytest.raises(ValueError):
        c.encode_frame(b"short")


def test_encode_wire_roundtrip():
    c = Vp8Codec()
    wire = c.encode_wire(_frame(0))
    assert set(wire) == {"payload"}
    # payload is base64, decodes to a real VP8 packet (non-empty)
    assert len(b64_decode(wire["payload"])) > 0
    dec = Vp8Codec()
    out = dec.decode_wire(wire)
    assert out is not None and len(out) == c.frame_bytes


def test_cold_decoder_receives_first_frame():
    # The remote side starts decoding from the stream's first packet (which
    # the encoder emits as a keyframe) — it must get a usable frame, no warmup.
    enc, dec = Vp8Codec(), Vp8Codec()
    assert dec.decode_wire(enc.encode_wire(_frame(0))) is not None


def test_wire_malformed_payload_returns_none():
    c = Vp8Codec()
    assert c.decode_wire({}) is None
    assert c.decode_wire({"payload": "!!!"}) is None  # not base64
    assert c.decode_packet(b"") is None


def test_roundtrip_fidelity_and_distinctness():
    """Decode a short burst and check both: frames match their source (lossy
    tolerance) and consecutive frames are clearly distinct (so a receiver can
    tell frames apart)."""
    enc, dec = Vp8Codec(), Vp8Codec()
    decoded = []
    for i in range(10):
        decoded.append(dec.decode_wire(enc.encode_wire(_frame(i))))
    assert all(d is not None for d in decoded)

    fids = [_fid(_as_rgb(d), _frame(i)) for i, d in enumerate(decoded)]
    assert max(fids) < 40, f"frames too far from source: {fids}"

    dists = [_fid(_as_rgb(decoded[i]), _as_rgb(decoded[i + 1])) for i in range(9)]
    assert min(dists) > 15, f"consecutive frames too similar: {dists}"


def test_flush_returns_packets():
    c = Vp8Codec()
    for i in range(3):
        c.encode_frame(_frame(i))
    # Flush is a list of (possibly empty) bytes; calling it on an idle
    # encoder yields nothing — no crash either way.
    for p in c.flush():
        assert isinstance(p, bytes)
    assert c.flush() == []
