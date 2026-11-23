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


def test_call_controls_only_show_when_connected_and_are_not_fake_enabled(
    qapp, tmp_path: Path, monkeypatch
):
    cv = _view(qapp, tmp_path)
    cv._peer_fp = PEER_FP
    monkeypatch.setattr(cv._core, "is_connected", lambda _fp: False)
    cv._refresh_status()
    assert not cv._voice_call_btn.isVisible()
    assert not cv._video_call_btn.isVisible()

    monkeypatch.setattr(cv._core, "is_connected", lambda _fp: True)
    cv._refresh_status()
    assert cv._voice_call_btn.isVisible()
    assert cv._video_call_btn.isVisible()
    assert not cv._voice_call_btn.isEnabled()
    assert not cv._video_call_btn.isEnabled()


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
