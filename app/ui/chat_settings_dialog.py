"""Local settings for one conversation."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QVBoxLayout,
)


class ChatSettingsDialog(QDialog):
    def __init__(
        self,
        peer_alias: str,
        archive_enabled: bool,
        global_archive_enabled: bool,
        parent=None,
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

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
