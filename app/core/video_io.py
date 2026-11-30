"""Camera capture and remote-frame display for video calls (Phase 7).

The camera/IO layer mirrors :mod:`handshake.core.audio_io`: a small
``Camera`` class owns a capture thread that feeds RGB frames to a callback,
and a ``VideoSink`` holds the latest decoded *remote* frame for the UI to
render. Everything is injectable — OpenCV itself is optional (the
``[video]`` extra), and tests run against a fake capture with no camera or
screen involved.

OpenCV (``cv2``) provides ``VideoCapture`` for the webcam. It ships binary
wheels for macOS/Windows/Linux, so no C library is required — but it stays
an *optional* extra so the core app installs and runs without it, degrading
to "video unavailable" exactly like voice degrades without PyAudio.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional

from .video import VIDEO_FPS, VIDEO_HEIGHT, VIDEO_WIDTH

__all__ = ["is_available", "load_cv", "Camera", "VideoSink"]


def is_available() -> bool:
    """Return True when a video backend (OpenCV) can be imported."""
    try:
        import cv2  # type: ignore[import-not-found]

        return True
    except Exception:
        return False


def load_cv() -> Any:
    """Import OpenCV, raising a helpful error when it isn't installed."""
    try:
        import cv2  # type: ignore[import-not-found]

        return cv2
    except ImportError as e:
        raise RuntimeError(
            "OpenCV isn't installed, so video calls are unavailable. "
            "Install it with: pip install .[video]"
        ) from e


class Camera:
    """Capture frames from the default webcam on a background thread.

    ``on_frame(rgb)`` is invoked once per frame with an ``(H, W, 3)`` uint8
    ``numpy`` array in RGB order (OpenCV delivers BGR; we convert).
    ``start()`` opens the device **synchronously** on the calling thread
    (call it from a worker thread — the OS camera-permission prompt can
    block) and returns True only when the camera is actually open, then
    spawns the capture thread. If the device can't be opened, or it drops
    mid-call, ``error`` is set and ``on_error`` (if given) is called with
    the reason — the caller then degrades to voice-only instead of failing
    the whole call.
    """

    def __init__(
        self,
        on_frame: Callable[[Any], None],
        width: int = VIDEO_WIDTH,
        height: int = VIDEO_HEIGHT,
        fps: int = VIDEO_FPS,
        cv: Any = None,
        index: int = 0,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._on_frame = on_frame
        self._width = width
        self._height = height
        self._fps = max(1, fps)
        self._cv = cv  # injectable for tests; None = real OpenCV
        self._index = index
        self._on_error = on_error
        self._cap: Any = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._error: Optional[str] = None
        self._lock = threading.Lock()

    @property
    def error(self) -> Optional[str]:
        with self._lock:
            return self._error

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        """Open the device (synchronously, on the calling thread) and, if
        it opens, spawn the capture thread. Returns True only when the
        camera is open and capturing; False (with ``error``/``on_error`` set)
        when it can't be opened. Idempotent: a second call is a no-op.
        """
        with self._lock:
            if self._thread is not None:
                return True
        try:
            cv = self._cv
            if cv is None:
                cv = load_cv()
                self._cv = cv
            cap = cv.VideoCapture(self._index)
        except Exception as e:
            self._fail(f"video backend unavailable: {e}")
            return False
        self._cap = cap
        if not cap.isOpened():
            self._fail(f"no camera available (device {self._index})")
            self._release()
            return False
        with self._lock:
            if self._thread is not None:
                self._release()  # lost the race; already capturing
                return True
            self._thread = threading.Thread(
                target=self._run, name="video-camera", daemon=True
            )
            self._thread.start()
        return True

    def stop(self) -> None:
        """Signal the capture thread to stop, wait for it, release the camera."""
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=3)
        self._release()
        # Clear only after the thread has exited, so start() can never
        # spawn a second capture while one is still winding down.
        if self._thread is t:
            self._thread = None

    def _fail(self, reason: str) -> None:
        with self._lock:
            if self._error is None:
                self._error = reason
        self._release()
        self._stop_event.set()
        if self._on_error is not None:
            try:
                self._on_error(reason)
            except Exception:
                pass

    def _release(self) -> None:
        # Atomic claim: stop() and the capture thread can both release.
        with self._lock:
            cap, self._cap = self._cap, None
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass

    def _run(self) -> None:
        cv = self._cv
        cap = self._cap  # opened by start(); released via the atomic _release()
        if cap is None:
            return
        try:
            cap.set(cv.VideoCapture.CAP_PROP_FRAME_WIDTH, self._width)
            cap.set(cv.VideoCapture.CAP_PROP_FRAME_HEIGHT, self._height)
        except Exception:
            pass  # size is advisory; we resize below if needed
        interval = 1.0 / self._fps
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            ok, frame = cap.read()
            if not ok or frame is None:
                self._fail("camera read failed")
                return
            rgb = cv.cvtColor(frame, cv.COLOR_BGR2RGB)
            self._on_frame(rgb)
            elapsed = time.monotonic() - t0
            if elapsed < interval:
                self._stop_event.wait(interval - elapsed)
        self._release()


class VideoSink:
    """Holds the latest decoded remote video frame for display.

    The call thread (or the loop thread delivering media) calls ``update()``
    with raw RGB ``bytes``; the UI polls ``latest()`` on a timer. A tiny
    sequence number lets the UI skip re-rendering when nothing new arrived.
    ``frozen`` marks a paused/stopped video (e.g. the peer turned video off)
    so the UI can grey out the pane instead of showing a stale frame as
    "live".
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._frame: Optional[bytes] = None
        self._seq = -1
        self._frozen = False

    def update(self, rgb: bytes) -> None:
        with self._lock:
            self._frame = rgb
            self._seq += 1
            self._frozen = False

    def latest(self) -> Optional[bytes]:
        with self._lock:
            return self._frame

    def seq(self) -> int:
        with self._lock:
            return self._seq

    def set_frozen(self, frozen: bool) -> None:
        with self._lock:
            self._frozen = frozen

    @property
    def frozen(self) -> bool:
        with self._lock:
            return self._frozen

    def clear(self) -> None:
        with self._lock:
            self._frame = None
            self._seq = -1
