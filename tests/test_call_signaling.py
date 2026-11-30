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
    """Stands in for the ``audio_io`` module."""

    def __init__(self, available: bool = True):
        self._available = available
        self.Microphone = _FakeMic
        self.Speaker = _FakeSpeaker

    def is_available(self) -> bool:
        return self._available


# ---------------------------------------------------------------------------
# Core wiring
# ---------------------------------------------------------------------------
def _make_core(tmp_path: Path, alias: str, fake_audio: _FakeAudio) -> AppCore:
    """A real AppCore with a vault, an audio backend, and its own background
    asyncio loop — but no networking (dialer/listener stay None)."""
    core = AppCore()
    core.vault = Vault.create(tmp_path / f"vault_{alias}.json", new_identity(alias), None)
    core.archive = Archive(core.vault._key, tmp_path / f"archive_{alias}")
    core.dialer = None
    core.listener = None
    core._audio_mod = fake_audio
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


def _link(tmp_path: Path, available: bool = True):
    fake_a = _FakeAudio(available)
    fake_b = _FakeAudio(available)
    a = _make_core(tmp_path, "Alice", fake_a)
    b = _make_core(tmp_path, "Bob", fake_b)
    a_fp = a.identity.fingerprint_display
    b_fp = b.identity.fingerprint_display
    a_conn = _Conn(a, a_fp, b, b_fp)
    b_conn = _Conn(b, b_fp, a, a_fp)
    a._connection_for = lambda fp: a_conn if fp == b_fp else None  # type: ignore
    b._connection_for = lambda fp: b_conn if fp == a_fp else None  # type: ignore
    return a, b, a_fp, b_fp, a_conn, b_conn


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
    a, b, a_fp, b_fp, a_conn, b_conn = _link(tmp_path)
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
    a, b, a_fp, b_fp, a_conn, b_conn = _link(tmp_path)
    assert a.send_call_offer(b_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "calling")
    assert _wait(lambda: _state(b, a_fp) == "offered")

    assert b.send_call_reject(a_fp, reason="busy") is True
    assert _wait(lambda: _state(b, a_fp) is None)
    assert _wait(lambda: _state(a, b_fp) is None)  # caller observed the reject


def test_duplicate_offer_rejected(tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn = _link(tmp_path)
    assert a.send_call_offer(b_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "calling")
    errs: list = []
    a.error.connect(errs.append)
    assert a.send_call_offer(b_fp) is False  # already active
    assert any("already active" in e for e in errs)
    a.send_call_hangup(b_fp)
    assert _wait(lambda: _state(a, b_fp) is None)


def test_stale_answer_ignored(tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn = _link(tmp_path)
    assert _state(b, a_fp) is None
    env = Envelope.media_answer(a_fp, 1, "voice", "opus/48k/mono/20ms", initiator=True)
    b._on_message(a_fp, env)  # no call in flight: must be ignored, not crash
    time.sleep(0.05)
    assert _state(b, a_fp) is None


def test_media_not_leaked_to_generic_message_received(tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn = _link(tmp_path)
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
def test_offer_fails_without_audio(tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn = _link(tmp_path, available=False)
    errs: list = []
    a.error.connect(errs.append)
    assert a.send_call_offer(b_fp) is False
    assert _state(a, b_fp) is None
    assert any("PyAudio" in e for e in errs)


def test_offer_fails_when_not_connected(tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn = _link(tmp_path)
    a._connection_for = lambda fp: None  # type: ignore
    errs: list = []
    a.error.connect(errs.append)
    assert a.send_call_offer(b_fp) is False
    assert any("not connected" in e for e in errs)


# ---------------------------------------------------------------------------
# Audio transport
# ---------------------------------------------------------------------------
def test_call_data_roundtrip_opus(tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn = _link(tmp_path)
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
    a, b, a_fp, b_fp, a_conn, b_conn = _link(tmp_path)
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
