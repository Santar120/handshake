"""Local settings for one conversation."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QSpinBox,
    QVBoxLayout,
)


class ChatSettingsDialog(QDialog):
    def __init__(
        self,
        peer_alias: str,
        archive_enabled: bool,
        global_archive_enabled: bool,
        parent=None,
        partition_settings: dict | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"{peer_alias} — Chat settings")
        self.setMinimumWidth(360)

        layout = QVBoxLayout(self)
        title = QLabel("Chat settings")
        title.setObjectName("h1")
        layout.addWidget(title)

        self.archive_check = QCheckBox("Store this conversation locally")
        self.archive_check.setChecked(archive_enabled)
        self.archive_check.setEnabled(global_archive_enabled)
        self.archive_check.setToolTip(
            "The global chat history setting must be enabled to store messages."
            if not global_archive_enabled
            else "Turn off to stop archiving future messages in this chat. "
            "Existing history is kept."
        )
        layout.addWidget(self.archive_check)

        description = QLabel(
            "This preference applies only on this device. Existing archived "
            "messages are not deleted when storage is turned off."
        )
        description.setObjectName("muted")
        description.setWordWrap(True)
        layout.addWidget(description)

        partition_settings = partition_settings or {
            "enabled": False,
            "quota_bytes": 5 * 1024**3,
            "retention_days": None,
        }
        self.partition_check = QCheckBox("Enable local Partition storage")
        self.partition_check.setChecked(partition_settings["enabled"])
        layout.addWidget(self.partition_check)

        partition_form = QFormLayout()
        self.partition_quota = QSpinBox()
        self.partition_quota.setRange(1, 1024)
        self.partition_quota.setSuffix(" GiB")
        self.partition_quota.setValue(
            max(1, min(1024, (partition_settings["quota_bytes"] + 1024**3 - 1) // 1024**3))
        )
        partition_form.addRow("Storage limit", self.partition_quota)

        self.partition_retention = QComboBox()
        self.partition_retention.addItem("Forever", None)
        self.partition_retention.addItem("30 days", 30)
        self.partition_retention.addItem("90 days", 90)
        self.partition_retention.addItem("Custom…", "custom")
        retention_days = partition_settings["retention_days"]
        index = self.partition_retention.findData(retention_days)
        if index < 0:
            index = self.partition_retention.findData("custom")
        self.partition_retention.setCurrentIndex(index)
        partition_form.addRow("Retention", self.partition_retention)

        self.custom_retention = QSpinBox()
        self.custom_retention.setRange(1, 36500)
        self.custom_retention.setSuffix(" days")
        self.custom_retention.setValue(retention_days or 30)
        partition_form.addRow("Custom retention", self.custom_retention)
        layout.addLayout(partition_form)

        def update_partition_controls() -> None:
            enabled = self.partition_check.isChecked()
            self.partition_quota.setEnabled(enabled)
            self.partition_retention.setEnabled(enabled)
            self.custom_retention.setEnabled(
                enabled and self.partition_retention.currentData() == "custom"
            )

        self.partition_check.toggled.connect(update_partition_controls)
        self.partition_retention.currentIndexChanged.connect(
            update_partition_controls
        )
        update_partition_controls()

        partition_description = QLabel(
            "These limits apply only to this device. Remote file retrieval "
            "is not available yet."
        )
        partition_description.setObjectName("muted")
        partition_description.setWordWrap(True)
        layout.addWidget(partition_description)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def partition_preferences(self) -> dict:
        retention = self.partition_retention.currentData()
        return {
            "enabled": self.partition_check.isChecked(),
            "quota_bytes": self.partition_quota.value() * 1024**3,
            "retention_days": (
                self.custom_retention.value()
                if retention == "custom"
                else retention
            ),
        }
