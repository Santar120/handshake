"""Tests for ChatView: date dividers and bubble context menu wiring."""

from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QLabel

from app.core.appcore import AppCore
from app.core.identity import new_identity
from app.core.vault import Vault
from app.protocol.messages import Envelope
from app.ui.main_window import ChatView

PEER_FP = "AAAA BBBB CCCC DDDD EEEE FFFF GGGG HHHH"


def _core(tmp_path: Path) -> AppCore:
    core = AppCore()
    core.vault = Vault.create(tmp_path / "vault.json", new_identity("Alice"), None)
    core.dialer = None
    core.listener = None
    return core


def _view(qapp, tmp_path: Path) -> ChatView:
    cv = ChatView(_core(tmp_path))
    cv.show()
    qapp.processEvents()
    return cv


def _dividers(cv: ChatView) -> list[str]:
    return [
        lbl.text()
        for lbl in cv.findChildren(QLabel)
        if lbl.objectName() == "date_divider"
    ]


def _text_env(sender: str, seq: int, text: str, ts: float | None = None) -> Envelope:
    env = Envelope.text(sender, seq, text)
    if ts is not None:
        env.ts = ts
    return env


def test_date_divider_between_days(qapp, tmp_path: Path):
    cv = _view(qapp, tmp_path)
    my_fp = cv._core.identity.fingerprint_display

    cv._add_bubble(_text_env(PEER_FP, 1, "old", ts=time.time() - 86400))
    cv._add_bubble(_text_env(my_fp, 2, "newer"))
    qapp.processEvents()

    # One divider per day boundary: yesterday's message, then today's.
    assert _dividers(cv) == ["Yesterday", "Today"]


def test_no_divider_within_same_day(qapp, tmp_path: Path):
    cv = _view(qapp, tmp_path)
    my_fp = cv._core.identity.fingerprint_display

    cv._add_bubble(_text_env(PEER_FP, 1, "one"))
    cv._add_bubble(_text_env(my_fp, 2, "two"))
    cv._add_bubble(_text_env(PEER_FP, 3, "three"))
    qapp.processEvents()

    assert _dividers(cv) == ["Today"]


def test_bubble_has_context_menu(qapp, tmp_path: Path):
    cv = _view(qapp, tmp_path)
    my_fp = cv._core.identity.fingerprint_display

    cv._add_bubble(_text_env(my_fp, 1, "right click me"))
    qapp.processEvents()

    bubbles = cv.findChildren(QFrame, "bubble_mine")
    assert len(bubbles) == 1
    assert (
        bubbles[0].contextMenuPolicy()
        == Qt.ContextMenuPolicy.CustomContextMenu
    )


def test_call_controls_only_show_when_connected(qapp, tmp_path, monkeypatch):
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    monkeypatch.setattr(cv._core, "is_connected", lambda _fp: False)
    monkeypatch.setattr(cv._core, "voice_available", lambda: True)
    monkeypatch.setattr(cv._core, "video_available", lambda: True)
    cv._refresh_status()
    assert not cv._voice_call_btn.isVisible()
    assert not cv._video_call_btn.isVisible()
    assert not cv._call_panel.isVisible()

    monkeypatch.setattr(cv._core, "is_connected", lambda _fp: True)
    cv._refresh_status()
    # Both buttons are real now: each is enabled when its backend is present.
    assert cv._voice_call_btn.isVisible()
    assert cv._voice_call_btn.isEnabled()
    assert cv._video_call_btn.isVisible()
    assert cv._video_call_btn.isEnabled()
    assert not cv._call_panel.isVisible()


def test_video_button_disabled_when_backend_missing(qapp, tmp_path, monkeypatch):
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    monkeypatch.setattr(cv._core, "is_connected", lambda _fp: True)
    monkeypatch.setattr(cv._core, "video_available", lambda: False)
    cv._refresh_status()
    assert cv._video_call_btn.isVisible()
    assert not cv._video_call_btn.isEnabled()
    assert "pip install" in cv._video_call_btn.toolTip()


def test_video_button_starts_call(qapp, tmp_path, monkeypatch):
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    monkeypatch.setattr(cv._core, "is_connected", lambda _fp: True)
    monkeypatch.setattr(cv._core, "video_available", lambda: True)
    offered: list = []
    monkeypatch.setattr(cv._core, "send_call_offer", lambda fp: offered.append(fp) or True)
    cv._refresh_status()
    cv._on_video_call()
    assert offered == [PEER_FP]


def test_voice_button_disabled_when_audio_unavailable(qapp, tmp_path, monkeypatch):
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    monkeypatch.setattr(cv._core, "is_connected", lambda _fp: True)
    monkeypatch.setattr(cv._core, "voice_available", lambda: False)
    cv._refresh_status()
    assert cv._voice_call_btn.isVisible()
    assert not cv._voice_call_btn.isEnabled()


def test_voice_button_starts_call(qapp, tmp_path, monkeypatch):
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    monkeypatch.setattr(cv._core, "is_connected", lambda _fp: True)
    monkeypatch.setattr(cv._core, "voice_available", lambda: True)
    offered: list = []
    monkeypatch.setattr(cv._core, "send_call_offer", lambda fp: offered.append(fp) or True)
    cv._refresh_status()
    cv._on_voice_call()
    assert offered == [PEER_FP]


def test_call_ui_offered_shows_answer_and_reject(qapp, tmp_path, monkeypatch):
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    cv._peer_alias = "Bob"
    monkeypatch.setattr(cv._core, "is_connected", lambda _fp: True)
    monkeypatch.setattr(cv._core, "voice_available", lambda: True)
    cv._refresh_status()
    cv.on_call_state(PEER_FP, "offered")
    qapp.processEvents()
    assert cv._call_panel.isVisible()
    assert "Incoming call" in cv._call_status.text()
    assert cv._call_answer_btn.isVisible()
    assert cv._call_reject_btn.isVisible()
    assert not cv._call_mute_btn.isVisible()
    assert not cv._voice_call_btn.isVisible()  # panel replaces the header button


def test_call_ui_in_call_shows_mute_and_hangup(qapp, tmp_path, monkeypatch):
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    monkeypatch.setattr(cv._core, "is_connected", lambda _fp: True)
    monkeypatch.setattr(cv._core, "voice_available", lambda: True)
    monkeypatch.setattr(cv._core, "call_muted", lambda _fp: False)
    cv._refresh_status()
    cv.on_call_state(PEER_FP, "in_call")
    qapp.processEvents()
    assert cv._call_panel.isVisible()
    assert cv._call_status.text() == "In call"
    assert cv._call_mute_btn.isVisible()
    assert cv._call_hangup_btn.isVisible()
    assert not cv._call_answer_btn.isVisible()
    assert not cv._call_reject_btn.isVisible()


def test_call_ui_button_handlers_talk_to_core(qapp, tmp_path, monkeypatch):
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    monkeypatch.setattr(cv._core, "is_connected", lambda _fp: True)
    monkeypatch.setattr(cv._core, "voice_available", lambda: True)
    monkeypatch.setattr(cv._core, "call_muted", lambda _fp: False)
    calls: list = []
    monkeypatch.setattr(cv._core, "send_call_answer",
                        lambda fp: calls.append(("answer", fp)) or True)
    monkeypatch.setattr(cv._core, "send_call_reject",
                        lambda fp, reason="busy": calls.append(("reject", fp, reason)) or True)
    monkeypatch.setattr(cv._core, "send_call_hangup",
                        lambda fp: calls.append(("hangup", fp)) or True)
    monkeypatch.setattr(cv._core, "set_call_mute",
                        lambda fp, muted: calls.append(("mute", fp, muted)) or True)
    cv._refresh_status()
    cv.on_call_state(PEER_FP, "offered")
    cv._on_call_answer()
    cv._on_call_reject()
    cv.on_call_state(PEER_FP, "in_call")
    cv._on_call_mute(True)
    cv._on_call_hangup()
    assert ("answer", PEER_FP) in calls
    assert ("reject", PEER_FP, "busy") in calls
    assert ("mute", PEER_FP, True) in calls
    assert ("hangup", PEER_FP) in calls


def test_call_ui_ended_restores_voice_button(qapp, tmp_path, monkeypatch):
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    monkeypatch.setattr(cv._core, "is_connected", lambda _fp: True)
    monkeypatch.setattr(cv._core, "voice_available", lambda: True)
    monkeypatch.setattr(cv._core, "call_muted", lambda _fp: False)
    cv._refresh_status()
    assert cv._voice_call_btn.isVisible()
    cv.on_call_state(PEER_FP, "in_call")
    qapp.processEvents()
    assert not cv._voice_call_btn.isVisible()
    assert cv._call_panel.isVisible()
    cv.on_call_state(PEER_FP, "ended")
    qapp.processEvents()
    assert cv._call_state is None
    assert cv._voice_call_btn.isVisible()
    assert not cv._call_panel.isVisible()


# -- video UI (Phase 7, step 8) --------------------------------------------

def _video_core_state(cv, monkeypatch, video_available=True):
    """Monkeypatch the core the way a video-capable, connected call looks."""
    monkeypatch.setattr(cv._core, "is_connected", lambda _fp: True)
    monkeypatch.setattr(cv._core, "voice_available", lambda: True)
    monkeypatch.setattr(cv._core, "video_available", lambda: video_available)
    monkeypatch.setattr(cv._core, "call_muted", lambda _fp: False)
    monkeypatch.setattr(cv._core, "call_video_on", lambda _fp: False)
    monkeypatch.setattr(cv._core, "call_video_sink", lambda _fp: None)
    monkeypatch.setattr(cv._core, "call_local_video_sink", lambda _fp: None)


def test_video_panes_show_when_call_has_video(qapp, tmp_path, monkeypatch):
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    _video_core_state(cv, monkeypatch)
    cv._refresh_status()
    cv.on_call_video(PEER_FP, True)
    cv.on_call_state(PEER_FP, "in_call")
    qapp.processEvents()
    assert cv._call_panel.isVisible()
    assert cv._remote_video_pane.isVisible()
    assert cv._local_video_pane.isVisible()
    assert cv._video_poll_timer.isActive()
    # No frames yet: both panes show the waiting placeholder (no pixmap).
    assert cv._remote_video_pane._frame.text() == cv._remote_video_pane.PLACEHOLDER
    assert cv._remote_video_pane._frame.pixmap().isNull()


def test_video_panes_hidden_for_voice_only_call(qapp, tmp_path, monkeypatch):
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    _video_core_state(cv, monkeypatch)
    cv._refresh_status()
    cv.on_call_state(PEER_FP, "in_call")  # no on_call_video(True)
    qapp.processEvents()
    assert cv._call_panel.isVisible()
    assert not cv._remote_video_pane.isVisible()
    assert not cv._local_video_pane.isVisible()
    assert not cv._video_poll_timer.isActive()


def test_offered_call_shows_local_pane_only(qapp, tmp_path, monkeypatch):
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    cv._peer_alias = "Bob"
    _video_core_state(cv, monkeypatch)
    cv._refresh_status()
    cv.on_call_video(PEER_FP, True)
    cv.on_call_state(PEER_FP, "offered")
    qapp.processEvents()
    # Our camera is already running (self-view); no remote video yet.
    assert cv._local_video_pane.isVisible()
    assert not cv._remote_video_pane.isVisible()


def test_remote_pane_renders_sink_frames(qapp, tmp_path, monkeypatch):
    from app.core.video_io import VideoSink

    sink = VideoSink()
    # Solid red 320x180 frame, as Vp8Codec.decode_packet would deliver it.
    sink.update(b"\xff\x00\x00" * 320 * 180)
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    _video_core_state(cv, monkeypatch)
    monkeypatch.setattr(cv._core, "call_video_sink", lambda _fp: sink)
    cv._refresh_status()
    cv.on_call_video(PEER_FP, True)
    cv.on_call_state(PEER_FP, "in_call")
    qapp.processEvents()
    cv._poll_video_panes()
    pane = cv._remote_video_pane
    pix = pane._frame.pixmap()
    assert pix is not None and (pix.width(), pix.height()) == (160, 90)
    color = pix.toImage().pixelColor(80, 45).getRgb()
    assert color[0] > 200 and color[1] < 30 and color[2] < 30  # red-ish


def test_video_trim_hides_panes(qapp, tmp_path, monkeypatch):
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    _video_core_state(cv, monkeypatch)
    cv._refresh_status()
    cv.on_call_video(PEER_FP, True)
    cv.on_call_state(PEER_FP, "in_call")
    qapp.processEvents()
    assert cv._remote_video_pane.isVisible()
    assert cv._video_poll_timer.isActive()
    # The call gets trimmed to voice (e.g. the peer has no camera): the
    # video leg's signal tells the UI to put the panes away.
    cv.on_call_video(PEER_FP, False)
    qapp.processEvents()
    assert cv._call_panel.isVisible()  # the (voice) call itself continues
    assert not cv._remote_video_pane.isVisible()
    assert not cv._local_video_pane.isVisible()
    assert not cv._video_poll_timer.isActive()


def test_hangup_resets_video_panes(qapp, tmp_path, monkeypatch):
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    _video_core_state(cv, monkeypatch)
    cv._refresh_status()
    cv.on_call_video(PEER_FP, True)
    cv.on_call_state(PEER_FP, "in_call")
    qapp.processEvents()
    cv.on_call_state(PEER_FP, "ended")
    qapp.processEvents()
    assert not cv._call_panel.isVisible()
    assert not cv._remote_video_pane.isVisible()
    assert not cv._video_poll_timer.isActive()
    assert cv._video_on is False or cv._call_state is None


def test_main_window_routes_call_video_changed(qapp, tmp_path, monkeypatch):
    from app.ui.main_window import MainWindow

    core = _core(tmp_path)
    window = MainWindow(core)
    chat = window._chat_view
    chat._peer_fp = PEER_FP
    window.show()
    core.call_video_changed.emit(PEER_FP, True)
    qapp.processEvents()
    assert chat._video_on is True
    core.call_video_changed.emit(PEER_FP, False)
    qapp.processEvents()
    assert chat._video_on is False


def test_local_archive_preference_can_be_disabled_from_chat_settings(
    qapp, tmp_path: Path, monkeypatch
):
    from app.core.vault import Peer
    from app.ui.chat_settings_dialog import ChatSettingsDialog
    from app.ui.main_window import MainWindow

    core = _core(tmp_path)
    peer_identity = new_identity("Bob")
    peer = Peer(
        alias=peer_identity.alias,
        x25519_pub=peer_identity.x25519_pub,
        ed25519_pub=peer_identity.ed25519_pub,
        host="127.0.0.1",
        port=41338,
    )
    core.vault.add_peer(peer)
    window = MainWindow(core)

    def disable_archive(dialog):
        dialog.archive_check.setChecked(False)
        dialog.partition_check.setChecked(True)
        dialog.partition_quota.setValue(12)
        dialog.partition_retention.setCurrentIndex(
            dialog.partition_retention.findData(90)
        )
        return ChatSettingsDialog.Accepted

    monkeypatch.setattr(ChatSettingsDialog, "exec", disable_archive)
    try:
        assert core.should_archive_chat(peer.fingerprint_display)
        window._open_peer_settings(peer)
        assert not core.should_archive_chat(peer.fingerprint_display)
        assert (
            core.settings().chat_archive_enabled[peer.fingerprint_display]
            is False
        )
        assert core.chat_partition_settings(peer.fingerprint_display) == {
            "enabled": True,
            "quota_bytes": 12 * 1024**3,
            "retention_days": 90,
        }
    finally:
        window.close()
