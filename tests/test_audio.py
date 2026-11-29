"""Headless tests for the Opus audio codec (Phase 7, step 1).

No audio hardware is needed: everything here is pure encode/decode of PCM
bytes. A continuous 440 Hz sine is the workhorse signal — it is loud,
stationary, and any meaningful corruption or desync shows up as a drop in
correlation. Opus has a fixed internal encoder delay (~31 ms at 48 kHz), so
comparisons first locate that delay via a bounded cross-correlation search
(`_aligned_corr`) rather than assuming sample-for-sample position.
"""

from __future__ import annotations

import numpy as np
import pytest

av = pytest.importorskip("av")  # the codec needs PyAV

from app.core.audio import (
    FRAME_BYTES,
    FRAME_SAMPLES,
    OpusCodec,
    SAMPLE_RATE,
)


def _sine(duration_s: float, freq: float = 440.0, rate: int = SAMPLE_RATE) -> bytes:
    n = int(duration_s * rate)
    t = np.arange(n) / rate
    return (np.sin(2 * np.pi * freq * t) * 12000).astype("<i2").tobytes()


def _chunks(pcm: bytes, chunk: int = FRAME_BYTES) -> list[bytes]:
    return [pcm[i : i + chunk] for i in range(0, len(pcm), chunk) if len(pcm[i : i + chunk]) == chunk]


def _aligned_corr(a: np.ndarray, out: np.ndarray, max_shift: int = 4000, step: int = 8) -> tuple[float, int]:
    """Best correlation between source ``a`` and decoded ``out`` over a range
    of decoded-side start offsets.

    Opus has a small fixed internal delay, so ``out[k] ~= a[k - d]`` for a
    constant d. We find d by sliding the start of ``out`` (keeping a fixed
    overlap length) rather than comparing position-for-position.
    """
    best_corr, best_shift = -2.0, 0
    for s in range(0, min(max_shift, len(out)), step):
        length = min(len(a), len(out)) - s
        if length < FRAME_SAMPLES:
            break
        c = np.corrcoef(a[:length], out[s : s + length])[0, 1]
        if np.isfinite(c) and c > best_corr:
            best_corr, best_shift = float(c), s
    return best_corr, best_shift


def test_constants_are_opus_native():
    assert SAMPLE_RATE == 48000
    assert FRAME_SAMPLES == 960  # 20 ms
    assert FRAME_BYTES == 1920  # s16 mono


def test_encode_produces_small_opus_packets():
    codec = OpusCodec()
    for chunk in _chunks(_sine(0.2)):
        packet = codec.encode_frame(chunk)
        assert 0 < len(packet) < 1000  # Opus compresses 1920 B of PCM a lot


def test_round_trip_recovers_the_signal():
    codec = OpusCodec()
    src = _sine(1.0)
    packets = [codec.encode_frame(c) for c in _chunks(src)]
    out = np.frombuffer(
        b"".join(codec.decode_frame(p) for p in packets), dtype="<i2"
    )
    a = np.frombuffer(src, dtype="<i2")
    # The encoder has a fixed internal delay; align before comparing.
    best_corr, shift = _aligned_corr(a, out)
    assert best_corr > 0.95, (
        f"decoded signal does not match source (best corr {best_corr:.3f} at shift {shift})"
    )


def test_round_trip_across_independent_codec_instances():
    """Simulates the wire: encoder on one 'device', decoder on another."""
    src = _sine(1.0)
    sender = OpusCodec()
    receiver = OpusCodec()
    packets = [sender.encode_frame(c) for c in _chunks(src)]
    out = np.frombuffer(
        b"".join(receiver.decode_frame(p) for p in packets), dtype="<i2"
    )
    a = np.frombuffer(src, dtype="<i2")
    best_corr, _shift = _aligned_corr(a, out)
    assert best_corr > 0.95, f"decoded signal does not match source (corr {best_corr:.3f})"


def test_decode_returns_full_frames():
    codec = OpusCodec()
    for c in _chunks(_sine(0.2)):
        assert len(codec.decode_frame(codec.encode_frame(c))) == FRAME_BYTES


def test_encode_rejects_wrong_sized_frame():
    codec = OpusCodec()
    with pytest.raises(ValueError):
        codec.encode_frame(b"\x00" * 100)


def test_resample_44_1k_to_48k():
    """A 44.1 kHz stream resamples to ~48 kHz with continuous output."""
    codec = OpusCodec()
    src = _sine(0.5, rate=44100)
    chunk = 882 * 2  # 20 ms at 44.1 kHz
    out = b""
    for i in range(0, len(src), chunk):
        out += codec.resample(src[i : i + chunk], 44100)
    out += codec.flush_resampler(44100)
    samples = len(out) // 2
    expected = int(0.5 * 48000)
    assert abs(samples - expected) <= 2 * SAMPLE_RATE * 0.02  # within ~40 ms


def test_resample_native_rate_is_passthrough():
    codec = OpusCodec()
    data = b"\x01\x02" * 50
    assert codec.resample(data, SAMPLE_RATE) == data


def test_quiet_audio_encodes_and_decodes_silence():
    codec = OpusCodec()
    silence = _chunks(b"\x00" * FRAME_SAMPLES * 5)
    out = np.frombuffer(
        b"".join(codec.decode_frame(codec.encode_frame(c)) for c in silence),
        dtype="<i2",
    )
    assert np.abs(out).max() < 32  # decoded silence stays (nearly) silent
