"""In-memory view of active and completed transfers for one peer."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)


class TransferManagerDialog(QDialog):
    def __init__(
        self,
        core,
        peer_alias: str,
        peer_fingerprint: str,
        history: dict[tuple[str, str], str],
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._peer_fingerprint = peer_fingerprint
        self.setWindowTitle(f"{peer_alias} — Transfers")
        self.setMinimumSize(480, 280)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Active and recent transfers for this chat"))
        self.transfers = QListWidget()
        self._items: dict[str, QListWidgetItem] = {}
        layout.addWidget(self.transfers)
        actions = QHBoxLayout()
        self.cancel_button = QPushButton("Cancel selected transfer")
        self.cancel_button.setEnabled(False)
        close_button = QPushButton("Close")
        actions.addWidget(self.cancel_button)
        actions.addStretch(1)
        actions.addWidget(close_button)
        layout.addLayout(actions)
        self.transfers.currentItemChanged.connect(
            lambda current, _previous: self.cancel_button.setEnabled(
                current is not None
            )
        )
        self.cancel_button.clicked.connect(self._cancel_selected)
        close_button.clicked.connect(self.accept)
        for (fingerprint, transfer_id), status in history.items():
            if fingerprint == peer_fingerprint:
                self._add_status(transfer_id, status)
        core.file_transfer_updated.connect(self._on_transfer_updated)

    def _on_transfer_updated(
        self, fingerprint: str, transfer_id: str, status: str
    ) -> None:
        if fingerprint == self._peer_fingerprint:
            self._add_status(transfer_id, status)

    def _add_status(self, transfer_id: str, status: str) -> None:
        item = self._items.get(transfer_id)
        if item is None:
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, transfer_id)
            self.transfers.addItem(item)
            self._items[transfer_id] = item
        item.setText(f"{transfer_id[:8]} — {status}")

    def _cancel_selected(self) -> None:
        item = self.transfers.currentItem()
        if item is None:
            return
        try:
            self._core.cancel_file_transfer(
                self._peer_fingerprint,
                item.data(Qt.ItemDataRole.UserRole),
            )
        except Exception as exc:
            QMessageBox.information(self, "Transfers", str(exc))
