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


def test_partition_preferences_default_to_disabled_and_are_editable(qapp):
    dialog = ChatSettingsDialog("Bob", True, True)

    assert not dialog.partition_check.isChecked()
    assert dialog.partition_quota.value() == 5
    assert dialog.partition_preferences() == {
        "enabled": False,
        "quota_bytes": 5 * 1024**3,
        "retention_days": None,
    }

    dialog.partition_check.setChecked(True)
    dialog.partition_quota.setValue(20)
    dialog.partition_retention.setCurrentIndex(
        dialog.partition_retention.findData("custom")
    )
    dialog.custom_retention.setValue(45)
    assert dialog.partition_preferences() == {
        "enabled": True,
        "quota_bytes": 20 * 1024**3,
        "retention_days": 45,
    }
