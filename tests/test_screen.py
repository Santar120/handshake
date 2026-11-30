"""Tests for the local screen-capture layer (Phase 7 screen share, step 1).

Everything runs against a fake ``mss``-shaped backend — no real screen is
ever touched in the suite (and no OS permission prompt can fire).
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from app.core import screen as screen_mod
from app.core.screen import ScreenCapture, fit_even, is_available, load_mss


def _wait(cond, timeout: float = 5.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.01)
    return bool(cond())


def _fake_monitors(w: int, h: int) -> list[dict]:
    # mss: monitors[0] = all screens, 1 = primary, 2+ = others.
    return [
        {"left": -w, "top": -h, "width": 2 * w, "height": 2 * h},
        {"left": 0, "top": 0, "width": w, "height": h},
    ]


def _screen_frame(mon: dict, tick: int) -> bytes:
    """A (w, h, 3) moving-gradient frame as flat RGB bytes."""
    import numpy as np

    yy, xx = np.mgrid[0 : mon["height"], 0 : mon["width"]]
    rgb = np.zeros((mon["height"], mon["width"], 3), np.uint8)
    rgb[..., 0] = (xx + tick * 17) % 256
    rgb[..., 1] = (yy + tick * 11) % 256
    rgb[..., 2] = (xx + yy + tick * 5) % 256
    return rgb.tobytes()


class _FakeShot:
    def __init__(self, mon: dict, rgb: bytes) -> None:
        self.width = mon["width"]
        self.height = mon["height"]
        self.rgb = rgb


class _FakeSct:
    """Mimics an ``mss.mss()`` instance: ``.monitors``, ``.grab(region)``
    (region is the monitor dict itself), ``.close()``. ``fail_first`` makes
    the very first grab raise (the start() probe); ``fail_grab_after`` makes
    grabs N+1.. raise (a screen that drops mid-share)."""

    def __init__(self, monitors: list[dict], fail_first: bool = False,
                 fail_grab_after: int | None = None) -> None:
        self.monitors = monitors
        self._fail_first = fail_first
        self._fail_grab_after = fail_grab_after
        self._grabs = 0
        self.closed = False

    def grab(self, region: dict) -> _FakeShot:
        self._grabs += 1
        if self._fail_first and self._grabs == 1:
            raise RuntimeError("screen grab failed")
        if self._fail_grab_after is not None and self._grabs > self._fail_grab_after:
            raise RuntimeError("screen grab failed")
        return _FakeShot(region, _screen_frame(region, self._grabs))

    def close(self) -> None:
        self.closed = True


class _FakeMss:
    """Stands in for the ``mss`` module (``mss.mss()`` factory)."""

    def __init__(self, monitors: list[dict], fail_first: bool = False,
                 fail_grab_after: int | None = None) -> None:
        self._monitors = monitors
        self._fail_first = fail_first
        self._fail_grab_after = fail_grab_after
        self.instances: list[_FakeSct] = []

    def mss(self) -> _FakeSct:
        sct = _FakeSct(self._monitors, self._fail_first, self._fail_grab_after)
        self.instances.append(sct)
        return sct


def _capture(mon_w: int, mon_h: int, on_frame, monitor: int = 1,
             fail_first: bool = False, fail_grab_after: int | None = None,
             fps: int = 200, on_error=None) -> tuple[ScreenCapture, _FakeMss]:
    fake = _FakeMss(_fake_monitors(mon_w, mon_h), fail_first, fail_grab_after)
    cam = ScreenCapture(on_frame, monitor=monitor, mss=fake,
                        fps=fps, on_error=on_error)
    return cam, fake


# -- fit_even ---------------------------------------------------------------

def test_fit_even_prespects_aspect_ratio():
    # 16:9 monitor scales to the full 1280x720 cap.
    assert fit_even(1920, 1080) == (1280, 720)
    # 4:3 monitor is width-limited; height follows the ratio (even).
    w, h = fit_even(1710, 1107)
    assert (w, h) == (1112, 720)
    assert w % 2 == 0 and h % 2 == 0
    # Result always fits the cap.
    for w2, h2 in ((1920, 1080), (2560, 1440), (1710, 1107), (300, 200)):
        rw, rh = fit_even(w2, h2)
        assert rw <= 1280 and rh <= 720


def test_fit_even_never_upscales_small_screens():
    assert fit_even(300, 200) == (300, 200)
    assert fit_even(640, 480) == (640, 480)


def test_fit_even_handles_degenerate_input():
    assert fit_even(0, 0) == (2, 2)
    assert fit_even(-5, 10) == (2, 2)
    assert fit_even(1, 1) == (2, 2)


# -- availability / backend -------------------------------------------------

def test_is_available_matches_backend_presence():
    spec = __import__("importlib.util", fromlist=["util"]).find_spec("mss")
    assert is_available() is not None
    assert is_available() == (spec is not None)


def test_load_mss_missing_raises_helpful_error(monkeypatch):
    # sys.modules[name] = None makes `import name` raise ImportError.
    monkeypatch.setitem(sys.modules, "mss", None)
    with pytest.raises(RuntimeError, match="pip install .\\[screen\\]"):
        load_mss()


# -- capture loop -----------------------------------------------------------

def test_screen_capture_feeds_resized_rgb_frames():
    frames: list[bytes] = []
    got_enough = threading.Event()

    def on_frame(rgb: bytes) -> None:
        frames.append(rgb)
        if len(frames) >= 2:
            got_enough.set()

    cam, fake = _capture(1600, 900, on_frame)  # 16:9 -> 1280x720
    assert cam.start() is True
    assert (cam.width, cam.height) == (1280, 720)
    assert got_enough.wait(5), f"only got {len(frames)} frames"
    cam.stop()

    assert len(frames) >= 2
    for f in frames[:2]:
        assert len(f) == 1280 * 720 * 3  # raw RGB at the negotiated size
    assert frames[0] != frames[1]  # moving content actually flows
    assert not cam.running
    assert cam.error is None
    assert fake.instances and fake.instances[-1].closed


def test_small_screen_is_not_upscaled():
    frames: list[bytes] = []
    got_one = threading.Event()
    cam, _ = _capture(300, 200, lambda rgb: (frames.append(rgb), got_one.set()))
    assert cam.start() is True
    assert (cam.width, cam.height) == (300, 200)
    assert got_one.wait(5)
    cam.stop()
    assert len(frames[0]) == 300 * 200 * 3


def test_capture_uses_requested_monitor():
    frames: list[bytes] = []
    got_one = threading.Event()
    fake = _FakeMss(_fake_monitors(640, 400) + [{"left": 640, "top": 0,
                                                 "width": 320, "height": 200}])
    cam = ScreenCapture(lambda rgb: (frames.append(rgb), got_one.set()),
                        monitor=2, mss=fake, fps=200)
    assert cam.start() is True
    # Monitor 2 is 320x200 (fits the cap): the frame must come from there.
    assert (cam.width, cam.height) == (320, 200)
    assert got_one.wait(5)
    cam.stop()
    assert len(frames[0]) == 320 * 200 * 3


# -- degradation paths ------------------------------------------------------

def test_capture_without_backend_fails_cleanly(monkeypatch):
    monkeypatch.setitem(sys.modules, "mss", None)  # real load path
    errors: list[str] = []
    cam = ScreenCapture(lambda rgb: None, on_error=errors.append)
    assert cam.start() is False
    assert cam.error is not None and "backend unavailable" in cam.error
    assert errors and "backend unavailable" in errors[0]
    assert not cam.running
    cam.stop()


def test_capture_probe_grab_fails():
    errors: list[str] = []
    cam, fake = _capture(640, 400, lambda rgb: None,
                         fail_first=True, on_error=errors.append)
    assert cam.start() is False
    assert cam.error is not None and "no screen available" in cam.error
    assert errors and "no screen available" in errors[0]
    assert not cam.running
    assert fake.instances and fake.instances[-1].closed
    cam.stop()


def test_capture_with_no_monitors_fails_cleanly():
    errors: list[str] = []
    fake = _FakeMss([])
    cam = ScreenCapture(lambda rgb: None, mss=fake, on_error=errors.append)
    assert cam.start() is False
    assert cam.error is not None and "no screen available" in cam.error
    assert errors
    assert not cam.running
    cam.stop()


def test_capture_drop_mid_share_reports_error():
    frames: list[bytes] = []
    errors: list[str] = []
    # Probe grab + 2 more frames succeed; the 4th grab raises (screen dropped).
    cam, _ = _capture(640, 400, lambda rgb: frames.append(rgb),
                      fail_grab_after=3, on_error=errors.append)
    assert cam.start() is True
    assert _wait(lambda: cam.error is not None), "drop not surfaced"
    assert cam.error == "screen grab failed"
    assert len(frames) == 2  # probe excluded; two live frames before the drop
    assert errors == ["screen grab failed"]
    assert not cam.running
    cam.stop()


def test_start_is_idempotent():
    cam, _ = _capture(640, 400, lambda rgb: None)
    assert cam.start() is True
    t1 = cam._thread
    assert cam.start() is True  # second call is a no-op, still capturing
    assert cam._thread is t1
    cam.stop()
