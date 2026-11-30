"""Headless tests for camera capture and the video sink (Phase 7, step 5).

Camera tests use an injected fake ``cv`` module — no webcam or OpenCV
required. OpenCV itself is only exercised when present (it ships binary
wheels; the ``[video]`` extra).
"""

from __future__ import annotations

import builtins
import threading
import time

import numpy as np
import pytest

from app.core.video_io import Camera, VideoSink, is_available, load_cv


class _FakeCap:
    def __init__(self, opened: bool, fail_after: int | None = None):
        self._opened = opened
        self._fail_after = fail_after
        self._n = 0
        self.released = False

    def isOpened(self) -> bool:
        return self._opened

    def set(self, *args) -> bool:  # noqa: A003
        return True

    def read(self):
        if self._fail_after is not None and self._n >= self._fail_after:
            return False, None
        self._n += 1
        f = np.zeros((4, 6, 3), np.uint8)
        f[..., 0] = self._n  # B channel
        f[..., 2] = self._n * 10  # R channel
        return True, f

    def release(self) -> None:
        self.released = True


def _fake_cv(opened: bool = True, fail_after: int | None = None):
    cap = _FakeCap(opened, fail_after)
    cap._cap_ref = cap

    class _CV:
        COLOR_BGR2RGB = 0

        @staticmethod
        def VideoCapture(_idx=0):
            return cap

        @staticmethod
        def cvtColor(frame, _code):
            return frame[:, :, ::-1].copy()  # BGR -> RGB

    _CV._cap = cap
    return _CV


def _wait(pred, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


def test_camera_feeds_rgb_frames():
    frames: list[np.ndarray] = []
    got_enough = threading.Event()
    cv = _fake_cv()

    def on_frame(rgb):
        frames.append(rgb)
        if len(frames) >= 4:
            got_enough.set()

    cam = Camera(on_frame, cv=cv, fps=200)
    assert cam.start() is True
    assert got_enough.wait(5), f"only got {len(frames)} frames"
    cam.stop()

    assert cam.error is None
    assert not cam.running
    assert cv._cap.released
    # First frame: source BGR = (B=n, G=0, R=10n) with n=1 -> RGB (10, 0, 1)
    rgb = frames[0]
    assert rgb.shape == (4, 6, 3)
    assert int(rgb[0, 0, 0]) == 10  # R (was BGR channel 2)
    assert int(rgb[0, 0, 2]) == 1  # B (was BGR channel 0)
    assert len(frames) >= 4


def test_camera_no_device_reports_error():
    errors: list[str] = []
    cam = Camera(lambda f: None, cv=_fake_cv(opened=False), on_error=errors.append)
    # start() opens synchronously: a missing device fails immediately.
    assert cam.start() is False
    assert cam.error is not None
    assert "no camera" in cam.error
    assert errors and "no camera" in errors[0]
    cam.stop()


def test_camera_drop_reports_error():
    errors: list[str] = []
    frames: list[np.ndarray] = []
    stopped = threading.Event()
    cam = Camera(
        lambda f: (frames.append(f), stopped.set()),
        cv=_fake_cv(fail_after=2),
        on_error=lambda e: errors.append(e),
        fps=200,
    )
    assert cam.start() is True  # opens fine, then drops mid-stream
    assert _wait(lambda: cam.error is not None), "read failure not surfaced"
    assert cam.error == "camera read failed"
    assert len(frames) == 2
    assert errors == ["camera read failed"]
    assert not cam.running
    cam.stop()


def test_camera_no_backend_reports_error():
    # The video backend (OpenCV) itself is missing: start() fails synchronously
    # and never spawns a thread.
    errors: list[str] = []

    class _NoCV:
        class VideoCapture:
            def __init__(self, *a, **k):
                raise RuntimeError("No module named 'cv2'")

    cam = Camera(lambda f: None, cv=_NoCV(), on_error=errors.append)
    assert cam.start() is False
    assert cam.error is not None
    assert "backend unavailable" in cam.error
    assert errors
    cam.stop()


def test_start_is_idempotent():
    cam = Camera(lambda f: None, cv=_fake_cv(), fps=10)
    assert cam.start() is True
    t1 = cam._thread
    assert cam.start() is True  # second call is a no-op, still "open"
    assert cam._thread is t1
    cam.stop()


def test_load_cv_missing_raises_helpful_error(monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "cv2":
            raise ImportError("No module named 'cv2'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert is_available() is False
    with pytest.raises(RuntimeError, match=r"pip install \.\[video\]"):
        load_cv()


def test_load_cv_present():
    if not is_available():
        pytest.skip("OpenCV not installed in this environment")
    cv = load_cv()
    assert cv is not None


def test_video_sink_latest_seq_frozen():
    sink = VideoSink()
    assert sink.latest() is None
    assert sink.seq() == -1
    assert sink.frozen is False

    sink.update(b"frame1")
    assert sink.latest() == b"frame1"
    assert sink.seq() == 0
    sink.update(b"frame2")
    assert sink.latest() == b"frame2"
    assert sink.seq() == 1

    sink.set_frozen(True)
    assert sink.frozen
    sink.set_frozen(False)
    assert not sink.frozen

    sink.clear()
    assert sink.latest() is None
    assert sink.seq() == -1


def test_video_sink_thread_safety_smoke():
    sink = VideoSink()
    stop = threading.Event()

    def writer():
        i = 0
        while not stop.is_set():
            sink.update(f"f{i}".encode())
            i += 1
            time.sleep(0.002)

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    try:
        last = -1
        for _ in range(50):
            s = sink.seq()
            assert s >= last  # monotonic from the reader's view
            last = s
            sink.latest()
            time.sleep(0.002)
    finally:
        stop.set()
        t.join(timeout=3)
    assert sink.seq() >= 0
