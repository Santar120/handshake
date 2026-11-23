"""Screen share configuration dialog."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QComboBox,
    QCheckBox,
    QDialogButtonBox,
    QVBoxLayout,
    QGroupBox,
    QLabel,
)


class ScreenShareConfigDialog(QDialog):
    """Dialog for configuring screen share settings."""

    # Frame rate options
    FRAME_RATES = ["15 fps", "30 fps", "60 fps"]

    # Bitrate tier options
    BITRATE_TIERS = [
        "lowest",
        "low",
        "medium",
        "high",
        "highest",
    ]

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Screen Share Configuration")
        self.setMinimumWidth(400)

        # Main layout
        layout = QVBoxLayout(self)

        # Enabled checkbox
        self._enabled_checkbox = QCheckBox("Enable screen sharing")
        self._enabled_checkbox.setChecked(True)
        layout.addWidget(self._enabled_checkbox)

        # Frame rate group
        frame_group = QGroupBox("Frame rate")
        frame_layout = QFormLayout(frame_group)
        self._frame_rate_combo = QComboBox()
        self._frame_rate_combo.addItems(self.FRAME_RATES)
        frame_layout.addRow("Rate:", self._frame_rate_combo)
        layout.addWidget(frame_group)

        # Bitrate tier group
        bitrate_group = QGroupBox("Bitrate tier")
        bitrate_layout = QFormLayout(bitrate_group)
        self._bitrate_combo = QComboBox()
        self._bitrate_combo.addItems(self.BITRATE_TIERS)
        bitrate_layout.addRow("Tier:", self._bitrate_combo)
        layout.addWidget(bitrate_group)

        # Buttons
        button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

    def get_config(self) -> dict[str, str | bool]:
        """Get the configured screen share settings."""
        return {
            "enabled": self._enabled_checkbox.isChecked(),
            "frame_rate": self._frame_rate_combo.currentText(),
            "bitrate_tier": self._bitrate_combo.currentText(),
        }
