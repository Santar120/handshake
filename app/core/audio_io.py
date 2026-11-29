"""Audio input/output for calls (Phase 7).

Wraps a PortAudio stream (via the optional PyAudio package) so the rest of
the app can capture microphone audio as 20 ms frames at the codec rate and
play back decoded PCM, without any caller touching PortAudio directly.
PyAudio is an *optional* dependency (``pip install .[calls]``; it needs the
PortAudio C library); when it is not installed the call controls stay
disabled and this module degrades gracefully (``is_available()`` is False and
:py:meth:`Microphone.start` / :py:meth:`Speaker.start` raise
``RuntimeError``).

Two thin classes with a small, injectable surface so tests can substitute a
fake PortAudio object for real hardware:

* :class:`Microphone` — runs the input stream on its own thread, resamples
  the device's native rate to the codec rate (48 kHz) with a streaming
  resampler, and delivers full 20 ms frames to a callback.
* :class:`Speaker` — a bounded queue of outgoing frames played back by a
  worker thread that resamples to the device's output rate; on overrun it
  drops the *oldest* frame so live audio never stalls.

Each class owns its **own** PortAudio instance (created on :meth:`start`,
``terminate``d on :meth:`stop`) — they must not share one, because PortAudio
streams and the per-direction resampler state are not safe to mix across
threads. Both take ``codec`` and ``portaudio`` as constructor arguments
(defaulting to the real :class:`~handshake.core.audio.OpusCodec` / PyAudio)
so a test can pass fakes and the production code stays a thin wiring layer.
"""

from __future__ import annotations

import queue
import threading
from typing import Any, Callable, Optional

from .audio import OpusCodec, Resampler

__all__ = ["Microphone", "Speaker", "is_available", "load_pyaudio"]


def is_available() -> bool:
    """Return True when an audio backend (PyAudio) can be imported."""
    return load_pyaudio() is not None


def load_pyaudio() -> Optional[Any]:
    """Import and return the ``pyaudio`` module, or None if unavailable.

    PyAudio is an optional dependency, so an import error simply means "calls
    are not available on this machine".
    """
    try:
        import pyaudio  # type: ignore[import-not-found]
    except Exception:  # ImportError or a broken PortAudio build
        return None
    return pyaudio


def _portaudio_int16(pa: Any) -> int:
    """The PortAudio 16-bit integer format constant (8), from module or object."""
    return int(getattr(pa, "paInt16", 8))


class Microphone:
    """Capture microphone audio and deliver 20 ms PCM frames to a callback.

    The capture thread reads whatever the default input device produces at
    its native rate, resamples to the codec rate (48 kHz) with a streaming
    resampler, and buffers the resampled samples until a full 20 ms frame
    (960 samples) is ready, at which point ``on_frame`` is invoked with that
    frame. The resampler's trailing samples are flushed on :meth:`stop`
    (delivered as one possibly-short final frame).
    """

    def __init__(
        self,
        on_frame: Callable[[bytes], None],
        codec: Optional[OpusCodec] = None,
        portaudio: Optional[Any] = None,
        sample_rate: int = 0,
    ) -> None:
        # ``portaudio`` is an already-constructed PortAudio object (the
        # ``pyaudio.PyAudio()`` instance); None means "create one on start".
        self._on_frame = on_frame
        self._codec = codec if codec is not None else OpusCodec()
        self._pa = portaudio
        self._sample_rate = sample_rate if sample_rate else self._codec.sample_rate
        self._thread: Optional[threading.Thread] = None
        self._running = threading.Event()
        self._stream = None
        self._device_rate: int = self._sample_rate

    # -- lifecycle ------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        if self._pa is None:
            mod = load_pyaudio()
            if mod is None:
                raise RuntimeError("PyAudio is not available; voice calls are disabled (pip install .[calls])")
            self._pa = mod.PyAudio()
        info = self._pa.get_default_input_device_info()
        if info is None:
            raise RuntimeError("No default input device (microphone) is available")
        self._device_rate = int(info["defaultSampleRate"])
        self._stream = self._pa.open(
            format=_portaudio_int16(self._pa), channels=1, rate=self._device_rate,
            input=True, input_device_index=info["index"], frames_per_buffer=320)
        self._running.set()
        self._thread = threading.Thread(target=self._capture_loop, name="audio-mic", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._thread is None:
            return
        self._running.clear()
        try:
            self._thread.join(timeout=2.0)
        except Exception:
            pass
        self._thread = None
        self._close_stream()
        # Flush any trailing resampled samples into a final partial frame.
        tail = self._codec.flush_resampler(self._device_rate)
        if tail:
            try:
                self._on_frame(tail)
            except Exception:
                pass

    def _close_stream(self) -> None:
        for closer in (self._stream and self._stream.stop_stream,
                       self._stream and self._stream.close,
                       self._pa and self._pa.terminate):
            if closer:
                try:
                    closer()
                except Exception:
                    pass
        self._stream = None
        self._pa = None

    @property
    def running(self) -> bool:
        return self._running.is_set()

    @property
    def device_rate(self) -> int:
        return self._device_rate

    # -- capture loop ---------------------------------------------------
    def _capture_loop(self) -> None:
        stream = self._stream
        pending = bytearray()
        frame_bytes = self._codec.frame_bytes
        while self._running.is_set():
            try:
                raw = stream.read(320, exception_on_overflow=False)
            except Exception:
                break
            if not raw:
                continue
            chunk = self._codec.resample(raw, self._device_rate)
            if chunk:
                pending.extend(chunk)
            while len(pending) >= frame_bytes:
                frame = bytes(pending[:frame_bytes])
                del pending[:frame_bytes]
                try:
                    self._on_frame(frame)
                except Exception:
                    pass


class Speaker:
    """Play back decoded audio through the default output device.

    Frames are queued and played by a worker thread that resamples them to
    the device's output rate and writes them to the stream. The queue is
    bounded (``max_frames``); when it overflows the *oldest* frame is dropped
    so live audio stays in sync instead of building up latency.
    """

    def __init__(
        self,
        codec: Optional[OpusCodec] = None,
        portaudio: Optional[Any] = None,
        max_frames: int = 128,
        sample_rate: int = 0,
    ) -> None:
        self._codec = codec if codec is not None else OpusCodec()
        self._pa = portaudio
        self._sample_rate = sample_rate if sample_rate else self._codec.sample_rate
        self._queue: "queue.Queue[bytes]" = queue.Queue(maxsize=max_frames)
        self._thread: Optional[threading.Thread] = None
        self._running = threading.Event()
        self._stream = None
        self._resampler: Optional[Resampler] = None
        self._device_rate: int = self._sample_rate

    # -- lifecycle ------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        if self._pa is None:
            mod = load_pyaudio()
            if mod is None:
                raise RuntimeError("PyAudio is not available; voice calls are disabled (pip install .[calls])")
            self._pa = mod.PyAudio()
        info = self._pa.get_default_output_device_info()
        if info is None:
            raise RuntimeError("No default output device (speakers) is available")
        self._device_rate = int(info["defaultSampleRate"])
        self._resampler = Resampler(self._device_rate)
        self._stream = self._pa.open(
            format=_portaudio_int16(self._pa), channels=1, rate=self._device_rate,
            output=True, output_device_index=info["index"], frames_per_buffer=320)
        self._running.set()
        self._thread = threading.Thread(target=self._play_loop, name="audio-speaker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._thread is None:
            return
        self._running.clear()
        try:
            self._thread.join(timeout=2.0)
        except Exception:
            pass
        self._thread = None
        self._close_stream()

    def _close_stream(self) -> None:
        for closer in (self._stream and self._stream.stop_stream,
                       self._stream and self._stream.close,
                       self._pa and self._pa.terminate):
            if closer:
                try:
                    closer()
                except Exception:
                    pass
        self._stream = None
        self._resampler = None
        self._pa = None

    @property
    def running(self) -> bool:
        return self._running.is_set()

    @property
    def device_rate(self) -> int:
        return self._device_rate

    # -- feed / playback ------------------------------------------------
    def write(self, pcm_48k: bytes) -> None:
        """Queue a frame of 48 kHz PCM for playback (drops oldest on overflow)."""
        if not self._running.is_set():
            return
        try:
            self._queue.put_nowait(pcm_48k)
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(pcm_48k)
            except queue.Full:
                pass

    def _play_loop(self) -> None:
        stream = self._stream
        resampler = self._resampler
        while self._running.is_set():
            try:
                frame = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            out = resampler.resample(frame, self._sample_rate)
            if out:
                try:
                    stream.write(out, exception_on_underflow=False)
                except Exception:
                    pass
