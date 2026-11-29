"""Headless tests for the audio I/O layer (Phase 7, step 2).

These tests substitute a fake PortAudio object (``FakePyAudio``) for real
hardware: the fake input "device" generates a continuous 440 Hz sine wave at
its declared native rate (so the resampler is genuinely exercised at
44.1 kHz), and the fake output "device" records everything written to it. No
microphone or speakers are touched.
"""

import math
import struct
import sys
import threading
import time

import numpy as np
import pytest

from app.core import audio_io
from app.core.audio import OpusCodec
from tests.test_audio import _aligned_corr


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class FakeStream:
    """Stand-in for a PortAudio stream.

    Input: ``source`` is a callable(n_frames) -> bytes producing a
    continuous signal (phase persists across calls). Output: ``records``
    collects the bytes written; optionally ``write_gate`` blocks ``write``
    until set (to simulate a blocked output for the overflow test).
    """

    def __init__(self, source=None, records=None, write_gate=None):
        self._source = source
        self._records = records
        self._write_gate = write_gate
        self.closed = False
        self.stopped = False

    def read(self, num_frames, exception_on_overflow=True):
        if self._source is None:
            return b"\x00" * (num_frames * 2)
        return self._source(num_frames)

    def write(self, frames, exception_on_underflow=False):
        if self._write_gate is not None and not self._write_gate.is_set():
            self._write_gate.wait(timeout=1.0)
        if self._records is not None:
            self._records.append(bytes(frames))

    def stop_stream(self):
        self.stopped = True

    def close(self):
        self.closed = True


def make_sine_source(rate, hz=440.0, amp=8000):
    """Return a callable producing a continuous sine (int16 LE) at ``rate``."""
    state = {"i": 0}

    def src(n):
        out = []
        for _ in range(n):
            v = int(amp * math.sin(2 * math.pi * hz * state["i"] / rate))
            state["i"] += 1
            out.append(v)
        return struct.pack("<%dh" % n, *out)

    return src


class FakePyAudio:
    """Fake PortAudio *instance* (what ``pyaudio.PyAudio()`` returns)."""

    paInt16 = 8  # value matches the real constant

    def __init__(self, input_info=None, output_info=None):
        self._input = input_info
        self._output = output_info
        self.terminated = False
        self.last_open_kwargs = None
        self.open_count = 0

    def get_default_input_device_info(self):
        if self._input is None:
            raise OSError("no default input device")
        return dict(self._input)

    def get_default_output_device_info(self):
        if self._output is None:
            raise OSError("no default output device")
        return dict(self._output)

    def open(self, **kwargs):
        self.last_open_kwargs = kwargs
        self.open_count += 1
        if kwargs.get("input"):
            return FakeStream(source=self._input.get("source"))
        return FakeStream(records=self._output.get("records"),
                          write_gate=self._output.get("write_gate"))

    def terminate(self):
        self.terminated = True


def wait_until(pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.005)
    return False


def sine_reference(rate, hz=440.0, amp=8000, n=0):
    t = np.arange(n) / rate
    return (amp * np.sin(2 * math.pi * hz * t)).astype(np.float64)


FRAME_BYTES = OpusCodec(48000).frame_bytes


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------
def test_is_available_true_when_pyaudio_importable():
    assert audio_io.is_available() is True


def test_is_available_false_when_pyaudio_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "pyaudio", None)
    assert audio_io.is_available() is False
    with pytest.raises(RuntimeError):
        audio_io.Microphone(lambda f: None).start()
    with pytest.raises(RuntimeError):
        audio_io.Speaker().start()


# ---------------------------------------------------------------------------
# Microphone
# ---------------------------------------------------------------------------
def test_mic_resamples_44k_device_to_48k_frames():
    rate = 44100
    fake = FakePyAudio(input_info={"index": 7, "defaultSampleRate": rate,
                                   "source": make_sine_source(rate)})
    frames = []
    mic = audio_io.Microphone(frames.append, codec=OpusCodec(), portaudio=fake)
    mic.start()
    assert mic.running
    assert wait_until(lambda: len(frames) >= 10)
    mic.stop()
    assert not mic.running
    assert fake.terminated
    # Each delivered frame is a full 20 ms (960 sample) chunk at 48 kHz,
    # except possibly a short tail from the resampler flush on stop.
    assert all(len(f) >= FRAME_BYTES for f in frames[:-1])
    total = np.frombuffer(b"".join(frames), dtype="<i2").astype(np.float64)
    ref = sine_reference(48000, n=int(len(total) * 0.8))
    corr, _ = _aligned_corr(ref, total, max_shift=4000)
    assert corr > 0.95


def test_mic_native_48k_device_passes_through():
    rate = 48000
    fake = FakePyAudio(input_info={"index": 1, "defaultSampleRate": rate,
                                   "source": make_sine_source(rate)})
    frames = []
    mic = audio_io.Microphone(frames.append, codec=OpusCodec(), portaudio=fake)
    mic.start()
    assert wait_until(lambda: len(frames) >= 8)
    mic.stop()
    assert mic.device_rate == 48000
    total = np.frombuffer(b"".join(frames), dtype="<i2").astype(np.float64)
    ref = sine_reference(48000, n=int(len(total) * 0.8))
    corr, _ = _aligned_corr(ref, total, max_shift=2000)
    assert corr > 0.98
    # Frames are exactly 1920 bytes (whole 20 ms) for all but the flush tail.
    assert all(len(f) == FRAME_BYTES for f in frames[:-1])


def test_mic_start_without_input_device_raises():
    fake = FakePyAudio(input_info=None)
    mic = audio_io.Microphone(lambda f: None, codec=OpusCodec(), portaudio=fake)
    with pytest.raises(OSError):
        mic.start()
    assert not mic.running


def test_mic_stop_is_idempotent_and_start_once():
    fake = FakePyAudio(input_info={"index": 1, "defaultSampleRate": 48000,
                                   "source": make_sine_source(48000)})
    mic = audio_io.Microphone(lambda f: None, codec=OpusCodec(), portaudio=fake)
    mic.start()
    mic.start()  # second call is a no-op
    assert fake.open_count == 1
    mic.stop()
    mic.stop()   # second stop is a no-op
    assert not mic.running


def test_mic_write_to_callback_after_stop_is_not_called():
    fake = FakePyAudio(input_info={"index": 1, "defaultSampleRate": 48000,
                                   "source": make_sine_source(48000)})
    frames = []
    mic = audio_io.Microphone(frames.append, codec=OpusCodec(), portaudio=fake)
    mic.start()
    assert wait_until(lambda: len(frames) >= 4)
    mic.stop()
    count = len(frames)  # includes any resampler-flush tail delivered by stop()
    time.sleep(0.05)
    assert len(frames) == count  # no further callbacks after stop


# ---------------------------------------------------------------------------
# Speaker
# ---------------------------------------------------------------------------
def test_speaker_resamples_48k_to_44k_device():
    rate = 44100
    records: list[bytes] = []
    fake = FakePyAudio(output_info={"index": 3, "defaultSampleRate": rate,
                                    "records": records})
    spk = audio_io.Speaker(codec=OpusCodec(), portaudio=fake)
    spk.start()
    assert spk.running
    ref = sine_reference(48000, n=8 * 960)
    pcm = ref.astype(np.int16).tobytes()
    for i in range(8):
        spk.write(pcm[i * FRAME_BYTES:(i + 1) * FRAME_BYTES])
    assert wait_until(lambda: len(records) >= 1)
    spk.stop()
    assert not spk.running
    assert fake.terminated
    total = np.frombuffer(b"".join(records), dtype="<i2").astype(np.float64)
    # Playback happens at the device rate; compare the first 70% of the
    # captured output against a full-length 44.1 kHz reference (the
    # resampler's fixed delay keeps the tail from lining up).
    dev_ref = sine_reference(rate, n=len(total))
    corr, _ = _aligned_corr(dev_ref, total[: int(len(total) * 0.7)], max_shift=4000)
    assert corr > 0.9


def test_speaker_write_drops_oldest_on_overflow():
    gate = threading.Event()  # keep write() blocked so the queue fills
    fake = FakePyAudio(output_info={"index": 3, "defaultSampleRate": 48000,
                                    "records": [], "write_gate": gate})
    max_frames = 4
    spk = audio_io.Speaker(codec=OpusCodec(), portaudio=fake, max_frames=max_frames)
    spk.start()
    frame = b"\x01" * FRAME_BYTES
    for _ in range(max_frames + 10):
        spk.write(frame)
        time.sleep(0.01)
    assert spk._queue.qsize() <= max_frames
    gate.set()  # unblock the writer so stop() can finish
    spk.stop()


def test_speaker_write_before_start_is_ignored():
    fake = FakePyAudio(output_info={"index": 3, "defaultSampleRate": 48000,
                                    "records": []})
    spk = audio_io.Speaker(codec=OpusCodec(), portaudio=fake)
    spk.write(b"\x01" * FRAME_BYTES)  # not running: dropped
    assert spk._queue.qsize() == 0
    spk.stop()  # idempotent when never started
