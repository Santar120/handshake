"""Tests for per-conversation local settings."""

from __future__ import annotations

from app.ui.chat_settings_dialog import ChatSettingsDialog


def test_archive_preference_is_per_chat_and_respects_global_setting(qapp):
    dialog = ChatSettingsDialog("Bob", False, True)
    assert dialog.windowTitle() == "Bob — Chat settings"
    assert dialog.archive_check.isChecked() is False
    assert dialog.archive_check.isEnabled()

    globally_disabled = ChatSettingsDialog("Bob", True, False)
    assert globally_disabled.archive_check.isChecked()
    assert not globally_disabled.archive_check.isEnabled()
