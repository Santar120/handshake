"""Local screen capture for screen sharing (Phase 7).

Mirrors :mod:`handshake.core.video_io`'s ``Camera``: a small
:class:`ScreenCapture` class owns a thread that grabs the local screen,
resizes it to fit a bounded streaming size (preserving aspect ratio), converts
it to RGB, and feeds raw RGB ``bytes`` to an ``on_frame`` callback. The VP8
codec (:class:`video.Vp8Codec`, built to the negotiated size) and the
remote-frame ``VideoSink`` are *reused* from the video layer — screen share
rides the same ``media`` transport as video.

The capture backend is :mod:`mss`, a thin wrapper over the native screen API
on macOS/Windows/Linux. It's an **optional extra** (``pip install .[screen]``);
without it the app degrades to "screen sharing unavailable", exactly like voice
degrades without PyAudio and video without OpenCV. ``Pillow`` (a core
dependency) does the resize, and ``av`` (core) provides the codec.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional

from PIL import Image

__all__ = [
    "is_available",
    "load_mss",
    "ScreenCapture",
    "fit_even",
    "SCREEN_MAX_WIDTH",
    "SCREEN_MAX_HEIGHT",
    "SCREEN_FPS",
    "SCREEN_BIT_RATE",
]

# Streaming size cap: the captured screen is scaled (aspect-preserving) to fit
# inside this box. 720p keeps on-screen text readable while keeping VP8 packets
# small; the negotiated width/height are exposed on the instance so the codec
# can be built to match.
SCREEN_MAX_WIDTH = 1280
SCREEN_MAX_HEIGHT = 720
# Frame rate + bitrate for a screen-share stream. Screen content is far more
# complex than a talking head, so the bitrate is higher than video's 512 kbps;
# inter-frame VP8 compression keeps a nearly-static screen tiny (tens of bytes).
SCREEN_FPS = 10
SCREEN_BIT_RATE = 1_500_000


def is_available() -> bool:
    """Return True when a screen-capture backend (``mss``) can be imported."""
    try:
        import mss  # type: ignore[import-not-found]

        return True
    except Exception:
        return False


def load_mss() -> Any:
    """Import ``mss``, raising a helpful error when it isn't installed."""
    try:
        import mss  # type: ignore[import-not-found]

        return mss
    except ImportError as e:
        raise RuntimeError(
            "mss isn't installed, so screen sharing is unavailable. "
            "Install it with: pip install .[screen]"
        ) from e


def fit_even(
    native_w: int,
    native_h: int,
    max_w: int = SCREEN_MAX_WIDTH,
    max_h: int = SCREEN_MAX_HEIGHT,
) -> tuple[int, int]:
    """Fit a native screen size into a max box, preserving aspect ratio and
    rounding to even dimensions (VP8/yuv420p requires even width and height).
    Never upscales a screen that is already small; returns at least (2, 2)."""
    if native_w <= 0 or native_h <= 0:
        return 2, 2
    scale = min(max_w / native_w, max_h / native_h, 1.0)
    w = max(2, int(round(native_w * scale)) // 2 * 2)
    h = max(2, int(round(native_h * scale)) // 2 * 2)
    return w, h


class ScreenCapture:
    """Capture the local screen on a background thread.

    ``on_frame(rgb)`` is invoked once per frame with raw RGB ``bytes``
    (``width * height * 3``) at the negotiated streaming size (see
    :meth:`start`). ``start()`` opens the backend **synchronously** on the
    calling thread (call it from a worker thread — the OS screen-recording
    permission prompt can block) and does one probe grab to confirm capture
    works and to determine the streaming size; it returns True only when the
    screen is actually capturable. If the screen can't be captured, or it
    drops mid-share, ``error`` is set and ``on_error`` (if given) is called —
    the caller then degrades to not-sharing instead of failing the call.

    ``width``/``height`` are the negotiated streaming dimensions (the captured
    screen fit into ``max_width``×``max_height`` preserving aspect ratio);
    build the VP8 codec to match before starting to send frames.
    """

    def __init__(
        self,
        on_frame: Callable[[bytes], None],
        max_width: int = SCREEN_MAX_WIDTH,
        max_height: int = SCREEN_MAX_HEIGHT,
        fps: int = SCREEN_FPS,
        monitor: int = 1,  # mss: 0 = all screens, 1 = primary, 2+ = others
        mss: Any = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._on_frame = on_frame
        self._max_width = max_width
        self._max_height = max_height
        self._fps = max(1, fps)
        self._monitor = monitor
        self._mss = mss  # injectable for tests; None = real mss
        self._on_error = on_error
        self._sct: Any = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._error: Optional[str] = None
        self._lock = threading.Lock()
        # Negotiated streaming size (set by start()).
        self._width = 0
        self._height = 0

    @property
    def error(self) -> Optional[str]:
        with self._lock:
            return self._error

    @property
    def width(self) -> int:
        return self._width

    @property
    def height(self) -> int:
        return self._height

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        """Open the backend (synchronously) and do one probe grab, then spawn
        the capture thread. Returns True only when the screen is capturable;
        False (with ``error``/``on_error`` set) otherwise. Idempotent: a second
        call is a no-op."""
        with self._lock:
            if self._thread is not None:
                return True
        try:
            mss = self._mss
            if mss is None:
                mss = load_mss()
                self._mss = mss
            sct = mss.mss()
        except Exception as e:
            self._fail(f"screen backend unavailable: {e}")
            return False
        self._sct = sct
        # Determine the streaming size from the target monitor, then do one
        # probe grab to confirm capture works (this is what surfaces the OS
        # screen-recording permission prompt — on this worker thread).
        try:
            monitors = sct.monitors
            if self._monitor >= len(monitors):
                self._monitor = 1 if len(monitors) > 1 else 0
            mon = monitors[self._monitor]
            self._width, self._height = fit_even(
                mon["width"], mon["height"], self._max_width, self._max_height
            )
            sct.grab(mon)
        except Exception as e:
            self._fail(f"no screen available: {e}")
            self._release()
            return False
        with self._lock:
            if self._thread is not None:
                self._release()  # lost the race; already capturing
                return True
            self._thread = threading.Thread(
                target=self._run, name="screen-capture", daemon=True
            )
            self._thread.start()
        return True

    def stop(self) -> None:
        """Signal the capture thread to stop, wait for it, release the backend."""
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=3)
        self._release()
        # Clear only after the thread has exited, so start() can never spawn a
        # second capture while one is still winding down.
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
            sct, self._sct = self._sct, None
        if sct is not None:
            try:
                sct.close()
            except Exception:
                pass

    def _grab_rgb(self) -> Optional[bytes]:
        """Grab the target monitor, resize to the streaming size, and return
        raw RGB bytes (None on failure)."""
        sct = self._sct
        if sct is None:
            return None
        mon = sct.monitors[self._monitor]
        shot = sct.grab(mon)
        # mss's .rgb is already 3-channel RGB in the correct order; resize it
        # with Pillow to the negotiated streaming size (no-op if it already
        # matches).
        img = Image.frombytes("RGB", (shot.width, shot.height), shot.rgb)
        if (shot.width, shot.height) != (self._width, self._height):
            img = img.resize((self._width, self._height))
        return img.tobytes()

    def _run(self) -> None:
        interval = 1.0 / self._fps
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            try:
                rgb = self._grab_rgb()
            except Exception:
                rgb = None  # a raised grab (display dropped, screen locked,
                # …) degrades cleanly instead of killing the thread.
            if rgb is None:
                self._fail("screen grab failed")
                return
            self._on_frame(rgb)
            elapsed = time.monotonic() - t0
            if elapsed < interval:
                self._stop_event.wait(interval - elapsed)
        self._release()
