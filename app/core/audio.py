"""Opus audio codec for voice media (Phase 7).

This is a pure, hardware-free module. It turns 16-bit mono PCM at 48 kHz
into compact Opus packet bytes and back, so the result can be carried in a
``media`` envelope over the encrypted channel and decoded on the other
side. Microphone capture and speaker playback live in a separate adapter
(kept out of this module on purpose) so this file can be unit-tested
headlessly with no audio hardware.

All PCM is little-endian signed 16-bit, mono, 48000 Hz. One Opus frame is
20 ms = 960 samples = 1920 bytes.

The codec is built on PyAV (FFmpeg). PyAV 19 uses a new codec API: contexts
are created with ``av.codec.Codec(name, mode).create("audio")``, packets have
no ``.to_bytes()`` (read via ``memoryview``), and the decoder emits float32
(``fltp``) which is scaled back to s16 here.
"""

from __future__ import annotations

import av
import numpy as np

SAMPLE_RATE = 48000  # Opus-native rate; capture/playback resample to this
CHANNELS = 1  # mono
FRAME_MS = 20  # one Opus frame
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 960
FRAME_BYTES = FRAME_SAMPLES * CHANNELS * 2  # 1920 bytes of s16
DEFAULT_BIT_RATE = 32_000  # voice; comfortably under the 64 KiB chunk limit


def _pcm_to_frame(pcm: bytes, sample_rate: int) -> av.AudioFrame:
    """Wrap raw s16 mono PCM bytes as a 1-channel audio frame.

    ``np.frombuffer`` yields a read-only array; copy it so PyAV can write
    (some PyAV versions require a writable buffer).
    """
    arr = np.frombuffer(pcm, dtype="<i2").copy()
    frame = av.AudioFrame.from_ndarray(arr.reshape(1, -1), format="s16", layout="mono")
    frame.sample_rate = sample_rate
    return frame


def _frame_to_pcm(frame: av.AudioFrame) -> np.ndarray:
    """Flatten a decoded frame to an s16 numpy array.

    The Opus decoder emits float32 (``fltp``) in [-1, 1]; scale to s16.
    Non-float outputs (e.g. s16) are converted directly.
    """
    arr = frame.to_ndarray().flatten()
    if np.issubdtype(arr.dtype, np.floating):
        arr = np.clip(arr * 32767.0, -32768, 32767)
    return arr.astype("<i2")


class Resampler:
    """Streaming s16 mono resampler to a fixed target rate.

    One instance is used for one direction of a live stream (e.g. mic
    capture, or playback), so its internal state is not shared across
    independent streams. Feed chunks continuously; call ``flush`` when the
    stream ends to return the trailing samples.
    """

    def __init__(self, target_rate: int = SAMPLE_RATE) -> None:
        self._target_rate = target_rate
        self._by_src: dict[int, av.AudioResampler] = {}

    def resample(self, pcm: bytes, src_rate: int) -> bytes:
        """Resample a chunk of s16 mono PCM from ``src_rate``; returns
        however many samples have been produced so far (may be empty)."""
        if src_rate == self._target_rate or not pcm:
            return pcm
        rs = self._by_src.get(src_rate)
        if rs is None:
            rs = av.AudioResampler(format="s16", layout="mono", rate=self._target_rate)
            self._by_src[src_rate] = rs
        frame = _pcm_to_frame(pcm, src_rate)
        out = list(rs.resample(frame))  # no flush: keep state for the next chunk
        if not out:
            return b""
        return np.concatenate([_frame_to_pcm(f) for f in out]).tobytes()

    def flush(self, src_rate: int) -> bytes:
        """Return any trailing resampled samples for ``src_rate``."""
        if src_rate == self._target_rate:
            return b""
        rs = self._by_src.get(src_rate)
        if rs is None:
            return b""
        out = list(rs.resample(None))
        if not out:
            return b""
        return np.concatenate([_frame_to_pcm(f) for f in out]).tobytes()


class OpusCodec:
    """Encode/decode 48 kHz mono s16 PCM to/from Opus packets.

    Use ``encode_frame`` for each 20 ms chunk of captured audio and
    ``decode_frame`` for each received packet. Feed frames continuously;
    Opus has a small fixed internal delay that averages out over a stream.
    """

    def __init__(self, sample_rate: int = SAMPLE_RATE, bit_rate: int = DEFAULT_BIT_RATE) -> None:
        self._sample_rate = sample_rate
        self._bit_rate = bit_rate
        self._enc = av.codec.Codec("opus", "w").create("audio")
        self._enc.sample_rate = sample_rate
        self._enc.layout = "mono"
        self._enc.format = "s16"
        self._enc.bit_rate = bit_rate
        self._enc.open()
        self._dec = av.codec.Codec("opus", "r").create("audio")
        self._dec.sample_rate = sample_rate
        self._dec.layout = "mono"
        self._dec.open()
        self._pts = 0  # running sample position for encoder timestamps
        self._resampler = Resampler(sample_rate)

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def frame_bytes(self) -> int:
        return FRAME_BYTES

    # -- encode ---------------------------------------------------------
    def encode_frame(self, pcm: bytes) -> bytes:
        """Encode one 20 ms frame of s16 mono PCM to a single Opus packet."""
        if len(pcm) != FRAME_BYTES:
            raise ValueError(f"expected {FRAME_BYTES} bytes of s16 mono PCM, got {len(pcm)}")
        frame = _pcm_to_frame(pcm, self._sample_rate)
        frame.pts = self._pts
        self._pts += FRAME_SAMPLES
        packets = list(self._enc.encode(frame))
        if not packets:
            raise RuntimeError("Opus encoder produced no packet")
        return bytes(memoryview(packets[0]))

    def flush(self) -> list[bytes]:
        """Flush the encoder, returning any trailing packets."""
        return [bytes(memoryview(p)) for p in self._enc.encode(None)]

    # -- decode ---------------------------------------------------------
    def decode_frame(self, packet: bytes) -> bytes:
        """Decode one Opus packet to one frame of s16 mono PCM (FRAME_BYTES).

        Opus may emit a short frame at the tail of a stream; the result is
        zero-padded (or trimmed) to a full frame so the caller always gets a
        stable 20 ms chunk.
        """
        outs = list(self._dec.decode(av.packet.Packet(packet)))
        if not outs:
            outs = list(self._dec.decode(None))
        pcm = np.concatenate([_frame_to_pcm(f) for f in outs]) if outs else np.zeros(0, dtype="<i2")
        if pcm.size < FRAME_SAMPLES:
            pcm = np.concatenate([pcm, np.zeros(FRAME_SAMPLES - pcm.size, dtype="<i2")])
        return pcm[:FRAME_SAMPLES].tobytes()

    # -- resample -------------------------------------------------------
    def resample(self, pcm: bytes, src_rate: int) -> bytes:
        """Streaming resample of s16 mono PCM from ``src_rate`` to the codec
        rate (see :class:`Resampler`)."""
        return self._resampler.resample(pcm, src_rate)

    def flush_resampler(self, src_rate: int) -> bytes:
        """Flush the streaming resampler, returning any trailing samples."""
        return self._resampler.flush(src_rate)
