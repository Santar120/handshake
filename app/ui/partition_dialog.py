"""Local file browser for one conversation's Partition."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from ..core.partition import PartitionQuotaExceeded


class PartitionDialog(QDialog):
    def __init__(self, core, peer, parent=None) -> None:
        super().__init__(parent)
        self._core = core
        self._peer = peer
        self.setWindowTitle(f"{peer.alias} — Partition")
        self.setMinimumSize(520, 360)

        layout = QVBoxLayout(self)
        self.description = QLabel(
            "Files stored here remain on this device. Retention and storage "
            "limits are configured in Chat settings."
        )
        self.description.setWordWrap(True)
        layout.addWidget(self.description)

        self.files = QListWidget()
        layout.addWidget(self.files)

        layout.addWidget(QLabel("Files in the other person's Partition"))
        self.remote_status = QLabel("Connect and browse to check availability.")
        self.remote_status.setObjectName("muted")
        layout.addWidget(self.remote_status)
        self.remote_files = QListWidget()
        layout.addWidget(self.remote_files)
        self.remote_download_button = QPushButton("Retrieve selected file…")
        self.remote_download_button.setEnabled(False)
        layout.addWidget(self.remote_download_button)

        buttons = QHBoxLayout()
        self.add_button = QPushButton("Add files…")
        self.save_button = QPushButton("Save selected…")
        self.remove_button = QPushButton("Delete selected")
        self.browse_remote_button = QPushButton("Browse peer's Partition")
        close_button = QPushButton("Close")
        for button in (
            self.add_button,
            self.save_button,
            self.remove_button,
            self.browse_remote_button,
            close_button,
        ):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.add_button.clicked.connect(self._add_files)
        self.save_button.clicked.connect(self._save_selected)
        self.remove_button.clicked.connect(self._remove_selected)
        self.browse_remote_button.clicked.connect(self._browse_remote)
        self.remote_download_button.clicked.connect(self._retrieve_remote)
        self.remote_files.currentRowChanged.connect(
            lambda row: self.remote_download_button.setEnabled(row >= 0)
        )
        self._core.partition_listing_received.connect(
            self._show_remote_listing
        )
        close_button.clicked.connect(self.accept)
        self.files.currentRowChanged.connect(self._update_selection_buttons)
        self._reload()

    def _reload(self) -> None:
        self.files.clear()
        if not self._core.chat_partition_settings(
            self._peer.fingerprint_display
        )["enabled"]:
            self.description.setText(
                "Partition storage is disabled for this chat. Enable it in "
                "Chat settings before storing files."
            )
            self._set_controls_enabled(False)
            return
        try:
            entries = self._core.partition_files(
                self._peer.fingerprint_display
            )
        except Exception as exc:
            QMessageBox.critical(self, "Partition", str(exc))
            self._set_controls_enabled(False)
            return
        self._set_controls_enabled(True)
        for entry in entries:
            item = f"{entry.name}  ·  {entry.size:,} bytes"
            self.files.addItem(item)
            self.files.item(self.files.count() - 1).setData(
                Qt.ItemDataRole.UserRole, entry.file_id
            )
        self._update_selection_buttons()

    def _set_controls_enabled(self, enabled: bool) -> None:
        self.add_button.setEnabled(enabled)
        self.browse_remote_button.setEnabled(enabled)
        self.save_button.setEnabled(enabled)
        self.remove_button.setEnabled(enabled)

    def _update_selection_buttons(self, *_args) -> None:
        selected = self.files.currentItem() is not None
        self.save_button.setEnabled(selected)
        self.remove_button.setEnabled(selected)

    def _add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "Add files to Partition")
        for path in paths:
            try:
                self._core.add_partition_file(
                    self._peer.fingerprint_display, path
                )
            except PartitionQuotaExceeded as exc:
                candidates = exc.candidates
                candidates_size = sum(entry.size for entry in candidates)
                if candidates_size < exc.required_bytes:
                    QMessageBox.warning(
                        self,
                        "Partition limit",
                        "This file cannot fit within the configured limit, "
                        "even if every stored file is removed.",
                    )
                    continue
                names = "\n".join(
                    f"• {entry.name} ({entry.size:,} bytes)"
                    for entry in candidates
                )
                answer = QMessageBox.question(
                    self,
                    "Partition limit",
                    f"Adding this file requires removing these older files:\n\n"
                    f"{names}\n\nRemove them and continue?",
                    QMessageBox.StandardButton.Yes
                    | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    continue
                try:
                    self._core.add_partition_file(
                        self._peer.fingerprint_display,
                        path,
                        {entry.file_id for entry in candidates},
                    )
                except Exception as retry_error:
                    QMessageBox.critical(self, "Partition", str(retry_error))
            except Exception as exc:
                QMessageBox.critical(self, "Partition", str(exc))
        self._reload()

    def _save_selected(self) -> None:
        item = self.files.currentItem()
        if item is None:
            return
        file_id = item.data(Qt.ItemDataRole.UserRole)
        name = item.text().rsplit("  ·  ", 1)[0]
        path, _ = QFileDialog.getSaveFileName(
            self, "Save partition file", name
        )
        if not path:
            return
        try:
            data = self._core.read_partition_file(
                self._peer.fingerprint_display, file_id
            )
            Path(path).write_bytes(data)
        except Exception as exc:
            QMessageBox.critical(self, "Partition", str(exc))

    def _remove_selected(self) -> None:
        item = self.files.currentItem()
        if item is None:
            return
        answer = QMessageBox.question(
            self,
            "Delete partition file",
            f"Delete {item.text().rsplit('  ·  ', 1)[0]} from this device?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self._core.remove_partition_file(
                self._peer.fingerprint_display,
                item.data(Qt.ItemDataRole.UserRole),
            )
        except Exception as exc:
            QMessageBox.critical(self, "Partition", str(exc))
        self._reload()

    def _browse_remote(self) -> None:
        try:
            self._core.request_partition_listing(
                self._peer.fingerprint_display
            )
            self.remote_status.setText("Waiting for the peer's response…")
            self.remote_files.clear()
        except Exception as exc:
            QMessageBox.warning(self, "Partition", str(exc))

    def _show_remote_listing(self, fingerprint_display: str, listing: object):
        if fingerprint_display != self._peer.fingerprint_display:
            return
        if not isinstance(listing, dict) or type(listing.get("enabled")) is not bool:
            return
        self.remote_files.clear()
        if not listing["enabled"]:
            self.remote_status.setText(
                "The peer has not enabled Partition storage for this chat."
            )
            self.remote_download_button.setEnabled(False)
            return
        files = listing.get("files")
        if not isinstance(files, list):
            return
        self.remote_status.setText(
            f"{len(files)} file(s) listed."
        )
        for entry in files:
            if not isinstance(entry, dict):
                continue
            self.remote_files.addItem(
                f"{entry['name']}  ·  {entry['size']:,} bytes"
            )
            self.remote_files.item(self.remote_files.count() - 1).setData(
                Qt.ItemDataRole.UserRole, entry["file_id"]
            )
        self.remote_download_button.setEnabled(
            self.remote_files.currentItem() is not None
        )

    def _retrieve_remote(self) -> None:
        item = self.remote_files.currentItem()
        if item is None:
            return
        try:
            self._core.request_partition_file(
                self._peer.fingerprint_display,
                item.data(Qt.ItemDataRole.UserRole),
            )
            self.remote_status.setText(
                "Retrieval requested. Accept the incoming file offer to save it."
            )
        except Exception as exc:
            QMessageBox.warning(self, "Partition", str(exc))
