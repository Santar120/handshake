"""Tests for AppCore voice-call signaling (Phase 7, step 3).

A fake audio backend (``_FakeAudio``) replaces the real ``audio_io`` so no
microphone or speakers are touched: the fake mic synthesises a continuous
440 Hz tone at 48 kHz and the fake speaker records the decoded PCM. Two
AppCore instances each run a **real asyncio loop on their own thread** (like
the production AppCore); a pair of fake connections delivers each sent
envelope to the peer's ``_on_message`` — the same cross-thread,
signal-emitting path the real encrypted connection uses, so the tests also
exercise the thread-safety of the call state machine.
"""

from __future__ import annotations

import asyncio
import math
import struct
import threading
import time
from pathlib import Path

import numpy as np

from app.core.appcore import AppCore
from app.core.archive import Archive
from app.core.identity import new_identity
from app.core.vault import Vault
from app.protocol.messages import Envelope


# ---------------------------------------------------------------------------
# Fake audio backend (no real hardware)
# ---------------------------------------------------------------------------
class _FakeMic:
    """Emits 960-sample (20 ms) 48 kHz frames of a 440 Hz tone on a thread."""

    def __init__(self, on_frame, rate: int = 48000, hz: float = 440.0, amp: int = 8000):
        self._on_frame = on_frame
        self.rate = rate
        self.hz = hz
        self.amp = amp
        self._running = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._running.set()
        self._thread = threading.Thread(target=self._loop, name="fake-mic", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        i = 0
        while self._running.is_set():
            vals = [int(self.amp * math.sin(2 * math.pi * self.hz * (i + k) / self.rate))
                    for k in range(960)]
            i += 960
            self._on_frame(struct.pack("<960h", *vals))
            time.sleep(0.02)

    def stop(self) -> None:
        if self._thread is None:
            return
        self._running.clear()
        self._thread.join(timeout=1.0)
        self._thread = None

    @property
    def running(self) -> bool:
        return self._running.is_set()


class _FakeSpeaker:
    """Records every PCM block written to it (no real output device)."""

    def __init__(self, codec=None, records=None):
        self.codec = codec
        self.records: list[bytes] = records if records is not None else []
        self._running = threading.Event()

    def start(self) -> None:
        self._running.set()

    def stop(self) -> None:
        self._running.clear()

    def write(self, pcm: bytes) -> None:
        if self._running.is_set():
            self.records.append(bytes(pcm))

    @property
    def running(self) -> bool:
        return self._running.is_set()


class _FakeAudio:
    """Stands in for the ``audio_io`` module. When ``available`` is False the
    backend is modelled as *missing*: constructing a Mic/Speaker succeeds but
    ``start()`` raises ImportError — exactly like the real module, whose lazy
    ``load_pyaudio()`` fires on start (not on import/construction)."""

    def __init__(self, available: bool = True):
        self._available = available

        def _mic_factory(on_frame, **kwargs):
            inner = _FakeMic(on_frame, **kwargs)
            orig_start = inner.start

            def start():
                if not self._available:
                    raise ImportError("No module named 'pyaudio'")
                orig_start()

            inner.start = start
            return inner

        def _speaker_factory(codec=None, **kwargs):
            inner = _FakeSpeaker(codec=codec, **kwargs)
            orig_start = inner.start

            def start():
                if not self._available:
                    raise ImportError("No module named 'pyaudio'")
                orig_start()

            inner.start = start
            return inner

        self.Microphone = _mic_factory
        self.Speaker = _speaker_factory

    def is_available(self) -> bool:
        return self._available


# ---------------------------------------------------------------------------
# Fake video backend (no real webcam / OpenCV)
# ---------------------------------------------------------------------------
def _moving_frame(i: int):
    """A 320x180 RGB frame that changes with ``i`` (non-zero, moving)."""
    import numpy as np

    from app.core.video import VIDEO_HEIGHT, VIDEO_WIDTH

    yy, xx = np.mgrid[0:VIDEO_HEIGHT, 0:VIDEO_WIDTH]
    rgb = np.zeros((VIDEO_HEIGHT, VIDEO_WIDTH, 3), np.uint8)
    rgb[..., 0] = (xx + i * 25) % 256
    rgb[..., 1] = (yy + i * 25) % 256
    rgb[..., 2] = (xx + yy + i * 50) % 256
    return rgb


class _FakeCamera:
    """Mimics ``video_io.Camera``: a capture thread feeding moving RGB frames
    to ``on_frame``. When ``ok`` is False the camera never starts and reports
    the error via ``on_error`` (as the real Camera does on a dead device)
    instead of raising — matching the real module's graceful degradation."""

    def __init__(self, on_frame, ok: bool = True, fps: int = 30,
                 on_error=None):
        self._on_frame = on_frame
        self._ok = ok
        self._fps = max(1, fps)
        self._on_error = on_error
        self._running = threading.Event()
        self._thread: threading.Thread | None = None
        self.started = False
        self._error: str | None = None

    @property
    def error(self) -> str | None:
        # Mirror the real Camera.error so AppCore can surface the reason.
        return self._error

    def start(self) -> bool:
        if self._thread is not None:
            return True
        self.started = True
        if not self._ok:
            self._error = "no camera available (device 0)"
            if self._on_error is not None:
                self._on_error(self._error)
            return False
        self._running.set()
        self._thread = threading.Thread(target=self._loop,
                                        name="fake-cam", daemon=True)
        self._thread.start()
        return True

    def _loop(self) -> None:
        i = 0
        interval = 1.0 / self._fps
        while self._running.is_set():
            t0 = time.monotonic()
            self._on_frame(_moving_frame(i))
            i += 1
            elapsed = time.monotonic() - t0
            if elapsed < interval:
                self._running.wait(interval - elapsed)

    def stop(self) -> None:
        self._running.clear()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None

    @property
    def running(self) -> bool:
        return self._running.is_set()


class _FakeVideo:
    """Stands in for the ``video_io`` module. Reuses the real (dependency-free)
    ``VideoSink`` and a fake camera that never touches a webcam."""

    def __init__(self, available: bool = True, camera_ok: bool = True):
        from app.core.video_io import VideoSink

        self._available = available
        self._camera_ok = camera_ok
        self.VideoSink = VideoSink  # the sink itself needs no OpenCV

        def _camera_factory(on_frame, **kwargs):
            # A device without the backend has no Camera at all — mirror the
            # real module by raising (AppCore degrades from this).
            if not self._available:
                raise ImportError("No module named 'cv2'")
            return _FakeCamera(on_frame, ok=self._camera_ok,
                               on_error=kwargs.get("on_error"))

        self.Camera = _camera_factory

    def is_available(self) -> bool:
        return self._available


# ---------------------------------------------------------------------------
# Core wiring
# ---------------------------------------------------------------------------
def _make_core(tmp_path: Path, alias: str, fake_audio: _FakeAudio,
               fake_video: "_FakeVideo | None" = None) -> AppCore:
    """A real AppCore with a vault, an audio (+ optional video) backend, and
    its own background asyncio loop — but no networking (dialer/listener
    stay None). Pass a ``_FakeVideo`` to model the device's video backend
    (``available=False`` models a machine without OpenCV)."""
    core = AppCore()
    core.vault = Vault.create(tmp_path / f"vault_{alias}.json", new_identity(alias), None)
    core.archive = Archive(core.vault._key, tmp_path / f"archive_{alias}")
    core.dialer = None
    core.listener = None
    core._audio_mod = fake_audio
    if fake_video is not None:
        core._video_mod = fake_video
    t = threading.Thread(target=core._run_loop, name=f"core-loop-{alias}", daemon=True)
    t.start()
    assert core._ready.wait(timeout=5), "core loop did not start"
    return core


class _Conn:
    """A connection whose sends are delivered (synchronously) to the peer's
    ``_on_message`` — the way the real encrypted connection routes them,
    including the cross-thread hand-off."""

    def __init__(self, owner: AppCore, owner_fp: str, other: AppCore, other_fp: str):
        self.owner = owner
        self.owner_fp = owner_fp
        self.other = other
        self.other_fp = other_fp
        self.sent: list = []

    async def send_envelope(self, env) -> None:
        self.sent.append(env)
        # From the peer's viewpoint the sender is `owner` (owner_fp).
        self.other._on_message(self.owner_fp, env)

    def data_count(self) -> int:
        return sum(1 for e in self.sent if e.payload.get("action") == "data")

    def video_count(self) -> int:
        return sum(1 for e in self.sent if e.payload.get("action") == "video")


def _link(tmp_path: Path, available: bool = True,
          video_a: bool | None = None, video_b: bool | None = None,
          cam_a: bool = True, cam_b: bool = True):
    """Wire two cores. Both cores ALWAYS get a fake video backend (so no real
    camera / OpenCV is ever touched in tests). ``video_a``/``video_b`` default
    to False (voice-only, the pre-video behaviour — keeps the existing voice
    tests unchanged); the video tests pass True explicitly. ``cam_a``/
    ``cam_b`` False model a present-but-dead camera. Returns (a, b, a_fp,
    b_fp, a_conn, b_conn, fake_a, fake_b, fake_va, fake_vb)."""
    fake_a = _FakeAudio(available)
    fake_b = _FakeAudio(available)
    fake_va = _FakeVideo(video_a if video_a is not None else False, camera_ok=cam_a)
    fake_vb = _FakeVideo(video_b if video_b is not None else False, camera_ok=cam_b)
    a = _make_core(tmp_path, "Alice", fake_a, fake_va)
    b = _make_core(tmp_path, "Bob", fake_b, fake_vb)
    a_fp = a.identity.fingerprint_display
    b_fp = b.identity.fingerprint_display
    a_conn = _Conn(a, a_fp, b, b_fp)
    b_conn = _Conn(b, b_fp, a, a_fp)
    a._connection_for = lambda fp: a_conn if fp == b_fp else None  # type: ignore
    b._connection_for = lambda fp: b_conn if fp == a_fp else None  # type: ignore
    return a, b, a_fp, b_fp, a_conn, b_conn, fake_a, fake_b, fake_va, fake_vb


def _wait(cond, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return False


def _state(core: AppCore, fp: str) -> str | None:
    return core.call_state(fp)


def _tone_fit(x: np.ndarray, rate: int = 48000, hz: float = 440.0) -> tuple[float, float]:
    """Least-squares fit of a hz sine (any phase) to x; return (amplitude,
    correlation). A clean round-tripped tone fits tightly."""
    n = len(x)
    t = np.arange(n) / rate
    phase = 2 * math.pi * hz * t
    design = np.vstack([np.cos(phase), np.sin(phase)]).T
    coef, *_ = np.linalg.lstsq(design, x, rcond=None)
    amp = float(math.hypot(*coef))
    fitted = design @ coef
    corr = float(np.corrcoef(x, fitted)[0, 1])
    return amp, corr


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------
def test_call_state_machine_offer_answer_hangup(qapp, tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(tmp_path)
    a_states: list = []
    b_states: list = []
    a.call_state_changed.connect(lambda fp, st: a_states.append((fp, st)))
    b.call_state_changed.connect(lambda fp, st: b_states.append((fp, st)))

    assert a.send_call_offer(b_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "calling")
    assert _wait(lambda: _state(b, a_fp) == "offered")

    assert b.send_call_answer(a_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "in_call")
    assert _wait(lambda: _state(b, a_fp) == "in_call")

    assert a.send_call_hangup(b_fp) is True
    assert _wait(lambda: _state(a, b_fp) is None)
    assert _wait(lambda: _state(b, a_fp) is None)
    # Signals recorded the expected progression on each side (delivered via
    # the Qt queue once the event loop spins).
    from tests.conftest import spin_until

    spin_until(qapp, lambda: [st for _, st in a_states] == ["calling", "in_call", "ended"])
    spin_until(qapp, lambda: [st for _, st in b_states] == ["offered", "in_call", "ended"])
    assert a_states[-1] == (b_fp, "ended")
    assert b_states[-1] == (a_fp, "ended")


def test_call_reject_terminates_caller(tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(tmp_path)
    assert a.send_call_offer(b_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "calling")
    assert _wait(lambda: _state(b, a_fp) == "offered")

    assert b.send_call_reject(a_fp, reason="busy") is True
    assert _wait(lambda: _state(b, a_fp) is None)
    assert _wait(lambda: _state(a, b_fp) is None)  # caller observed the reject


def test_duplicate_offer_rejected(tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(tmp_path)
    assert a.send_call_offer(b_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "calling")
    errs: list = []
    a.error.connect(errs.append)
    assert a.send_call_offer(b_fp) is False  # already active
    assert any("already active" in e for e in errs)
    a.send_call_hangup(b_fp)
    assert _wait(lambda: _state(a, b_fp) is None)


def test_stale_answer_ignored(tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(tmp_path)
    assert _state(b, a_fp) is None
    env = Envelope.media_answer(a_fp, 1, "voice", "opus/48k/mono/20ms", initiator=True)
    b._on_message(a_fp, env)  # no call in flight: must be ignored, not crash
    time.sleep(0.05)
    assert _state(b, a_fp) is None


def test_media_not_leaked_to_generic_message_received(tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(tmp_path)
    received: list = []
    b.message_received.connect(lambda fp, env: received.append(env))
    assert a.send_call_offer(b_fp) is True
    assert _wait(lambda: _state(b, a_fp) == "offered")
    assert b.send_call_answer(a_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "in_call" and _state(b, a_fp) == "in_call")
    # Let a couple of audio frames flow.
    assert _wait(lambda: b_conn.data_count() >= 2)
    a.send_call_hangup(b_fp)
    assert _wait(lambda: _state(a, b_fp) is None)
    time.sleep(0.05)
    assert received == []  # media is consumed by the call handler, not the chat


# ---------------------------------------------------------------------------
# Offer gating
# ---------------------------------------------------------------------------
def test_offer_fails_without_any_media(tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(
        tmp_path, available=False, video_a=False
    )
    errs: list = []
    a.error.connect(errs.append)
    assert a.send_call_offer(b_fp) is False
    assert _state(a, b_fp) is None
    assert any("pip install" in e for e in errs)


def test_offer_without_audio_degrades_to_video(tmp_path: Path):
    # No voice backend, but the video backend is present: the call is offered
    # as video-only rather than refused outright.
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(
        tmp_path, available=False, video_a=True, video_b=True
    )
    assert a.send_call_offer(b_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "calling")
    assert _wait(lambda: _state(b, a_fp) == "offered")
    assert a.call_media(b_fp) == ["video"]
    a.send_call_hangup(b_fp)
    assert _wait(lambda: _state(a, b_fp) is None)
    assert _wait(lambda: _state(b, a_fp) is None)


def test_offer_fails_when_not_connected(tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(tmp_path)
    a._connection_for = lambda fp: None  # type: ignore
    errs: list = []
    a.error.connect(errs.append)
    assert a.send_call_offer(b_fp) is False
    assert any("not connected" in e for e in errs)


# ---------------------------------------------------------------------------
# Audio transport
# ---------------------------------------------------------------------------
def test_call_data_roundtrip_opus(tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(tmp_path)
    assert a.send_call_offer(b_fp) is True
    assert _wait(lambda: _state(b, a_fp) == "offered")
    assert b.send_call_answer(a_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "in_call" and _state(b, a_fp) == "in_call")

    b_speaker = b._calls[a_fp]["speaker"]
    # Wait until Bob has played back a decent amount of Alice's tone.
    assert _wait(lambda: sum(len(x) for x in b_speaker.records) >= 20 * 960 * 2, timeout=15)
    a.send_call_hangup(b_fp)

    total = np.frombuffer(b"".join(b_speaker.records), dtype="<i2").astype(np.float64)
    assert len(total) >= 10 * 960  # actually received audio
    amp, corr = _tone_fit(total)
    assert amp > 5000, f"expected ~8000 amplitude, got {amp}"
    assert corr > 0.98, f"round-tripped tone not clean (corr={corr})"


def test_call_mute_stops_outbound(tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(tmp_path)
    assert a.send_call_offer(b_fp) is True
    assert _wait(lambda: _state(b, a_fp) == "offered")
    assert b.send_call_answer(a_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "in_call" and _state(b, a_fp) == "in_call")

    assert _wait(lambda: a_conn.data_count() >= 3)
    assert a.set_call_mute(b_fp, True)
    frozen = a_conn.data_count()
    time.sleep(0.3)
    assert a_conn.data_count() == frozen  # muted: nothing new transmitted

    assert a.set_call_mute(b_fp, False)
    assert _wait(lambda: a_conn.data_count() > frozen)  # unmuted: resumes
    a.send_call_hangup(b_fp)
