"""Tests for video-call signaling (Phase 7, step 3).

Reuses the harness from ``test_call_signaling`` (two real AppCores, each on
its own asyncio loop, fake connections delivering envelopes cross-thread,
fake audio backend) plus the fake video backend (``_FakeVideo``: fake camera
+ real, dependency-free ``VideoSink``). Verifies:

* the media negotiation — the offer carries the types we can stream, the
  answer the subset the callee accepts, the caller trims to match;
* graceful degradation (dead camera / missing backend / voice-only or
  video-only peers, incl. the legacy single-type wire format);
* the video frame transport (VP8 packets in the ``media`` "video" action,
  decoded into the remote sink, stale frames dropped).
"""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np

from app.core.appcore import AppCore
from app.protocol.messages import MEDIA_VIDEO, MEDIA_VOICE, Envelope
from app.core.video import VIDEO_HEIGHT, VIDEO_WIDTH
from tests.conftest import spin_until
from tests.test_call_signaling import _FakeAudio, _link, _state, _wait


def _call_in_both(a: AppCore, b: AppCore, a_fp: str, b_fp: str) -> None:
    """Drive a call offer->answer until both sides are in_call."""
    assert a.send_call_offer(b_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "calling")
    assert _wait(lambda: _state(b, a_fp) == "offered")
    assert b.send_call_answer(a_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "in_call" and _state(b, a_fp) == "in_call")


def test_video_call_negotiates_and_streams(qapp, tmp_path: Path):
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(
        tmp_path, video_a=True, video_b=True
    )  # both full
    _call_in_both(a, b, a_fp, b_fp)

    # Both negotiated voice + video.
    assert a.call_media(b_fp) == [MEDIA_VOICE, MEDIA_VIDEO]
    assert b.call_media(a_fp) == [MEDIA_VOICE, MEDIA_VIDEO]
    assert a.call_video_on(b_fp) and b.call_video_on(a_fp)

    # Video flows in both directions (VP8 packets, "video" action).
    assert _wait(lambda: b_conn.video_count() >= 3, timeout=20)
    assert _wait(lambda: a_conn.video_count() >= 3, timeout=20)

    # Bob's sink holds a decoded, recognisable frame (the fake camera
    # streams moving non-zero gradients; VP8 is lossy but not destructive).
    b_sink = b.call_video_sink(a_fp)
    assert b_sink is not None
    assert _wait(lambda: b_sink.latest() is not None, timeout=20)
    raw = b_sink.latest()
    frame = np.frombuffer(raw, np.uint8).reshape(VIDEO_HEIGHT, VIDEO_WIDTH, 3)
    assert int(frame.sum()) > 0  # not a black/empty frame

    # Audio is still flowing in the same call.
    assert _wait(lambda: b_conn.data_count() >= 2, timeout=20)

    a.send_call_hangup(b_fp)
    assert _wait(lambda: _state(a, b_fp) is None)
    assert _wait(lambda: _state(b, a_fp) is None)
    # The call dicts are gone (streams torn down).
    assert a._calls.get(b_fp) is None
    assert b._calls.get(a_fp) is None


def test_caller_trims_to_voice_when_callee_camera_dead(qapp, tmp_path: Path):
    # Bob's OpenCV is present but his camera won't open: his call degrades
    # to voice at start, he answers voice-only, and Alice trims to voice
    # and stops sending video.
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(
        tmp_path, video_a=True, video_b=True, cam_b=False
    )
    assert a.send_call_offer(b_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "calling")
    assert _wait(lambda: _state(b, a_fp) == "offered")
    assert b.call_media(a_fp) == [MEDIA_VOICE]  # degraded at start

    video_off: list = []
    a.call_video_changed.connect(lambda fp, on: video_off.append((fp, on)))
    assert b.send_call_answer(a_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "in_call" and _state(b, a_fp) == "in_call")

    # Alice trims to voice; her camera stops; video stops flowing.
    assert a.call_media(b_fp) == [MEDIA_VOICE]
    assert not a.call_video_on(b_fp)
    assert _wait(lambda: a._calls[b_fp]["camera"] is None, timeout=10)
    frozen = a_conn.video_count()
    time.sleep(0.5)
    assert a_conn.video_count() == frozen  # no new video after the trim
    assert b.call_media(a_fp) == [MEDIA_VOICE]
    # And the UI was told video is off.
    spin_until(qapp, lambda: any(on is False for _, on in video_off))

    # Voice still works in the trimmed call.
    assert _wait(lambda: b_conn.data_count() >= 2, timeout=20)
    a.send_call_hangup(b_fp)
    assert _wait(lambda: _state(a, b_fp) is None)
    assert _wait(lambda: _state(b, a_fp) is None)


def test_caller_trims_when_callee_lacks_video_backend(tmp_path: Path):
    # Bob has no video backend at all: the intersection of the offer
    # (voice+video) and his capabilities is voice only.
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(
        tmp_path, video_a=True, video_b=False
    )
    _call_in_both(a, b, a_fp, b_fp)
    assert a.call_media(b_fp) == [MEDIA_VOICE]
    assert b.call_media(a_fp) == [MEDIA_VOICE]
    assert _wait(lambda: a._calls[b_fp]["camera"] is None, timeout=10)
    a.send_call_hangup(b_fp)
    assert _wait(lambda: _state(a, b_fp) is None)


def test_video_only_call_when_callee_lacks_audio(tmp_path: Path):
    # Bob has no audio backend but a working camera: he accepts video only;
    # Alice trims to video only (her mic stops) and they video-call.
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(
        tmp_path, video_a=True, video_b=True
    )
    # Model Bob without a voice backend (swap in an unavailable fake).
    b._audio_mod = _FakeAudio(available=False)
    assert a.send_call_offer(b_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "calling")
    assert _wait(lambda: _state(b, a_fp) == "offered")
    assert b.call_media(a_fp) == [MEDIA_VIDEO]
    assert b.send_call_answer(a_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "in_call" and _state(b, a_fp) == "in_call")

    # Alice trimmed to video only: her mic is stopped, so no *new* audio flows
    # (a few voice frames may have gone during the brief "calling" window).
    assert a.call_media(b_fp) == [MEDIA_VIDEO]
    assert a.call_video_on(b_fp)
    assert _wait(lambda: a._calls[b_fp]["mic"] is None, timeout=10)
    frozen_voice = a_conn.data_count()
    time.sleep(0.5)
    assert a_conn.data_count() == frozen_voice  # mic stopped, no new voice
    # Bob's video reaches Alice.
    assert _wait(lambda: b_conn.video_count() >= 2, timeout=20)
    a.send_call_hangup(b_fp)
    assert _wait(lambda: _state(a, b_fp) is None)
    assert _wait(lambda: _state(b, a_fp) is None)


def test_video_only_offer_rejected_by_voice_only_peer(tmp_path: Path):
    # Alice can only do video (no mic); Bob has a mic but no camera/backend.
    # Bob accepts the video offer, his video start fails, and because voice
    # was never offered he rejects with "no-video" — Alice's call ends.
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(
        tmp_path, available=False, video_a=True, video_b=False
    )
    assert a.send_call_offer(b_fp) is True  # Alice *can* video
    # Gate on the reject envelope Bob actually sends (monotonic — no race on
    # Alice's transient "calling" state, which the reject can overtake before
    # we first poll). Then assert the reason and that Alice's call ended.
    assert _wait(lambda: any(
        e.payload.get("action") == "reject" for e in b_conn.sent))
    reject = next(e for e in b_conn.sent if e.payload.get("action") == "reject")
    assert reject.payload["reason"] == "no-video"
    assert _wait(lambda: _state(b, a_fp) is None)
    assert _wait(lambda: _state(a, b_fp) is None)  # caller saw the reject


def test_legacy_voice_only_peer_still_works(tmp_path: Path):
    # A voice-only peer speaks the legacy wire format: offer/answer carry a
    # single "type" and no "types" list. Alice (video-capable) offers
    # voice+video; Bob answers in legacy voice-only form; Alice trims to
    # voice and they voice-call.
    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(
        tmp_path, video_a=True, video_b=False  # Alice video-capable, Bob not
    )
    assert a.send_call_offer(b_fp) is True
    assert _wait(lambda: _state(a, b_fp) == "calling")
    assert _wait(lambda: _state(b, a_fp) == "offered")
    # Deliver a legacy-format answer (single "type", no "types") by hand.
    # The sender must be Bob (b_fp) — the answer comes from the callee.
    legacy = Envelope.media_answer(b_fp, 1, MEDIA_VOICE, "opus/48k/mono/20ms",
                                   initiator=True)
    assert "types" not in legacy.payload
    a._on_message(b_fp, legacy)
    assert _wait(lambda: _state(a, b_fp) == "in_call")
    assert a.call_media(b_fp) == [MEDIA_VOICE]
    assert _wait(lambda: a._calls[b_fp]["camera"] is None, timeout=10)
    a.send_call_hangup(b_fp)
    assert _wait(lambda: _state(a, b_fp) is None)


def test_stale_video_frames_are_dropped(tmp_path: Path):
    from app.core.video import Vp8Codec

    a, b, a_fp, b_fp, a_conn, b_conn, *_ = _link(
        tmp_path, video_a=True, video_b=True
    )
    _call_in_both(a, b, a_fp, b_fp)

    # Freeze the natural two-way flow so we can drive the receive path
    # deterministically, and reset Bob's receive sequence so the injected
    # seq numbers start from a clean slate.
    for core, fp in ((a, b_fp), (b, a_fp)):
        call = core._calls[fp]
        if call.get("camera") is not None:
            call["camera"].stop()
        if call.get("mic") is not None:
            call["mic"].stop()
        call["camera"] = None
        call["mic"] = None
        call["video_seq_rx"] = -1
        if call.get("vsink") is not None:
            call["vsink"].clear()

    b_sink = b.call_video_sink(a_fp)
    assert b_sink is not None
    assert b_sink.latest() is None  # cleared for a clean-slate check

    def _keyframe(byte: int) -> bytes:
        # A fresh encoder's first frame is a keyframe, so each is decodable
        # independently by b's (single, stateful) VP8 decoder.
        rgb = np.full((VIDEO_HEIGHT, VIDEO_WIDTH, 3), byte, np.uint8)
        return Vp8Codec().encode_frame(rgb)

    # Deliver a frame at seq 5: the sink must update.
    b._deliver_video_frame(a_fp, _keyframe(200), seq_offset=5)
    assert b_sink.latest() is not None
    after_first = b_sink.latest()

    # A stale frame (lower seq) must be dropped: sink unchanged.
    b._deliver_video_frame(a_fp, _keyframe(10), seq_offset=3)
    assert b_sink.latest() is after_first

    # A newer frame (higher seq) must be accepted: sink changes.
    b._deliver_video_frame(a_fp, _keyframe(60), seq_offset=7)
    assert b_sink.latest() is not after_first

    a.send_call_hangup(b_fp)
    assert _wait(lambda: _state(a, b_fp) is None)
    assert _wait(lambda: _state(b, a_fp) is None)

    # After the call ends, video envelopes are ignored entirely.
    # (media_video base64-encodes the raw packet itself.)
    held = b_sink.latest()
    stale = Envelope.media_video(a_fp, 1, _keyframe(99), seq_offset=99)
    b._on_message(a_fp, stale)
    time.sleep(0.05)
    assert b_sink.latest() is held  # unchanged once the call is gone
