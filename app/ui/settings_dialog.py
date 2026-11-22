"""Settings dialog: listen port, archive, lock timeout, theme, export/import."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.addresses import detect_lan_ip, detect_public_ip
from ..core.appcore import AppCore
from ..core.vault import (
    Settings,
    TrustedMirror,
    VaultError,
    generate_mirror_key,
)


class SettingsDialog(QDialog):
    def __init__(
        self,
        settings: Settings,
        parent=None,
        core: AppCore | None = None,
        on_imported=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.resize(520, 720)
        self._settings = replace(
            settings,
            trusted_mirrors=list(settings.trusted_mirrors),
            shared_settings=list(settings.shared_settings),
            chat_archive_enabled=dict(settings.chat_archive_enabled),
        )
        self._core = core
        self._on_imported = on_imported
        self._imported = False
        self._mirror_pairing_key = settings.mirror_pairing_key
        self._trusted_mirrors = list(self._settings.trusted_mirrors)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        title = QLabel("Settings")
        title.setObjectName("h1")
        layout.addWidget(title)

        form = QFormLayout()

        self.port_edit = QLineEdit(str(settings.listen_port))
        self.port_edit.setPlaceholderText("41337")
        form.addRow("Listen port", self.port_edit)

        self.archive_check = QCheckBox("Encrypt & store chat history locally")
        self.archive_check.setChecked(settings.archive_enabled)
        form.addRow("", self.archive_check)

        self.presence_check = QCheckBox(
            "Advertise that I'm available on the local network"
        )
        self.presence_check.setChecked(settings.presence_enabled)
        form.addRow("", self.presence_check)

        self.auto_connect_check = QCheckBox(
            "Automatically connect to added peers when they appear"
        )
        self.auto_connect_check.setChecked(settings.auto_connect_enabled)
        self.auto_connect_check.setToolTip(
            "Only peers already in your contacts are eligible. Unknown peers "
            "are never added automatically."
        )
        form.addRow("", self.auto_connect_check)

        layout.addLayout(form)

        # -- address --------------------------------------------------------
        addr = QFrame()
        addr.setObjectName("card")
        aform = QFormLayout(addr)
        aform.setContentsMargins(12, 12, 12, 12)
        aform.setSpacing(8)

        addr_title = QLabel("Your address")
        addr_title.setObjectName("h2")
        aform.addRow(addr_title)

        pub_row = QWidget()
        pub_l = QHBoxLayout(pub_row)
        pub_l.setContentsMargins(0, 0, 0, 0)
        pub_l.setSpacing(6)
        self.public_ip_edit = QLineEdit(settings.public_ip)
        self.public_ip_edit.setPlaceholderText("e.g. 203.0.113.5")
        pub_detect = QPushButton("Detect")
        pub_detect.setToolTip("Look up your public IP on the internet")
        pub_detect.clicked.connect(self._detect_public)
        pub_l.addWidget(self.public_ip_edit, 1)
        pub_l.addWidget(pub_detect)
        aform.addRow("Public IP", pub_row)

        lan_row = QWidget()
        lan_l = QHBoxLayout(lan_row)
        lan_l.setContentsMargins(0, 0, 0, 0)
        lan_l.setSpacing(6)
        self.lan_ip_edit = QLineEdit(settings.lan_ip)
        self.lan_ip_edit.setPlaceholderText("e.g. 192.168.1.20")
        lan_detect = QPushButton("Detect")
        lan_detect.setToolTip("Detect your address on the local network")
        lan_detect.clicked.connect(self._detect_lan)
        lan_l.addWidget(self.lan_ip_edit, 1)
        lan_l.addWidget(lan_detect)
        aform.addRow("Local (LAN) IP", lan_row)

        self.custom_url_edit = QLineEdit(settings.custom_url)
        self.custom_url_edit.setPlaceholderText("e.g. chat.example.com")
        aform.addRow("Custom URL", self.custom_url_edit)

        addr_note = QLabel(
            "This is what goes on your Identity Card so others can reach you. "
            "Priority: Custom URL, then Public IP, then Local IP. Leave the "
            "higher-priority ones empty to fall back."
        )
        addr_note.setObjectName("muted")
        addr_note.setWordWrap(True)
        aform.addRow(addr_note)

        layout.addWidget(addr)

        note = QLabel(
            "Changing the listen port means peers must update your address."
        )
        note.setObjectName("muted")
        note.setWordWrap(True)
        layout.addWidget(note)

        # -- backup export / import ---------------------------------------
        if self._core is not None:
            transfer = QFrame()
            transfer.setObjectName("card")
            grid = QGridLayout(transfer)
            grid.setContentsMargins(12, 12, 12, 12)
            grid.setSpacing(8)

            transfer_title = QLabel("Backup or restore")
            transfer_title.setObjectName("h2")
            grid.addWidget(transfer_title, 0, 0, 1, 2)

            export_btn = QPushButton("Export identity bundle…")
            export_btn.setToolTip(
                "Save your identity, peers, settings and chat history to one "
                "file (encrypted with your PIN)."
            )
            export_btn.clicked.connect(self._export_bundle)
            grid.addWidget(export_btn, 1, 0)

            import_btn = QPushButton("Import identity bundle…")
            import_btn.setToolTip(
                "Restore a bundle exported from another computer. Replaces "
                "the current identity."
            )
            import_btn.clicked.connect(self._import_bundle)
            grid.addWidget(import_btn, 1, 1)
            layout.addWidget(transfer)

        # -- Mirror management subpage -----------------------------------
        mirror_frame = QFrame()
        mirror_frame.setObjectName("card")
        mirror_layout = QVBoxLayout(mirror_frame)
        mirror_layout.setSpacing(10)

        self._mirror_summary = QLabel()
        self._mirror_summary.setObjectName("muted")
        self._mirror_summary.setWordWrap(True)
        mirror_layout.addWidget(self._mirror_summary)
        self.share_archive_check = QCheckBox(
            "Share the archive preference with trusted mirrors"
        )
        self.share_archive_check.setChecked(
            "archive_enabled" in settings.shared_settings
        )
        self.share_archive_check.setToolTip(
            "When enabled, the primary device's archive on/off preference "
            "is applied to trusted mirrors. Existing history is not changed."
        )
        is_primary_device = settings.device_id == settings.primary_device_id
        self.share_archive_check.setEnabled(is_primary_device)
        if not is_primary_device:
            self.share_archive_check.setToolTip(
                "Only the primary mirror device can choose shared settings."
            )
        if (
            not is_primary_device
            and "archive_enabled" in settings.shared_settings
        ):
            self.archive_check.setEnabled(False)
            self.archive_check.setToolTip(
                "This preference is shared and controlled by the primary device."
            )
        mirror_layout.addWidget(self.share_archive_check)
        mirror_settings_btn = QPushButton("Mirror devices…")
        mirror_settings_btn.clicked.connect(self._open_mirror_settings)
        mirror_layout.addWidget(mirror_settings_btn)
        self._update_mirror_summary()
        layout.addWidget(mirror_frame)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _save(self) -> None:
        port_text = self.port_edit.text().strip()
        if not (port_text.isdigit() and 1 <= int(port_text) <= 65535):
            QMessageBox.warning(self, "Settings", "Port must be 1–65535.")
            return
        self._settings.listen_port = int(port_text)
        self._settings.archive_enabled = self.archive_check.isChecked()
        self._settings.presence_enabled = self.presence_check.isChecked()
        self._settings.auto_connect_enabled = (
            self.auto_connect_check.isChecked()
        )
        self._settings.public_ip = self.public_ip_edit.text().strip()
        self._settings.lan_ip = self.lan_ip_edit.text().strip()
        self._settings.custom_url = self.custom_url_edit.text().strip()
        self._settings.mirror_pairing_key = self._mirror_pairing_key
        self._settings.trusted_mirrors = list(self._trusted_mirrors)
        self._settings.shared_settings = (
            ["archive_enabled"]
            if self.share_archive_check.isChecked()
            else []
        )
        self.accept()

    def _open_mirror_settings(self) -> None:
        dialog = MirrorSettingsDialog(
            self._mirror_pairing_key,
            self._trusted_mirrors,
            self,
            can_manage=(
                self._settings.device_id == self._settings.primary_device_id
            ),
            primary_device_id=self._settings.primary_device_id,
            core=self._core,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._mirror_pairing_key = dialog.pairing_key
            self._trusted_mirrors = dialog.trusted_mirrors
            self._update_mirror_summary()

    def _update_mirror_summary(self) -> None:
        key_status = (
            "A pairing key is ready."
            if self._mirror_pairing_key
            else "No pairing key is active."
        )
        count = len(self._trusted_mirrors)
        self._mirror_summary.setText(
            f"{count} trusted mirror device(s). {key_status}"
        )

    def _detect_public(self) -> None:
        # Synchronous (a few seconds at most); keeps the code simple and safe.
        self.public_ip_edit.setText("Looking up…")
        self.public_ip_edit.setEnabled(False)
        QApplication.processEvents()
        ip = detect_public_ip()
        self.public_ip_edit.setEnabled(True)
        if ip:
            self.public_ip_edit.setText(ip)
        else:
            self.public_ip_edit.setText("")
            QMessageBox.warning(
                self, "Detect public IP", "Could not detect your public IP."
            )

    def _detect_lan(self) -> None:
        ip = detect_lan_ip()
        if ip:
            self.lan_ip_edit.setText(ip)
        else:
            QMessageBox.warning(
                self, "Detect local IP", "Could not detect your local IP."
            )

    # -- export / import ----------------------------------------------------

    def _export_bundle(self) -> None:
        assert self._core is not None
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Identity Bundle",
            "handshake-identity.json",
            "JSON (*.json)",
        )
        if not path:
            return
        try:
            self._core.export_bundle(path)
        except Exception as exc:
            QMessageBox.critical(self, "Export failed", str(exc))
            return
        QMessageBox.information(
            self,
            "Bundle exported",
            "Your identity, peers, settings and chat history were saved to:\n"
            f"{path}\n\n"
            "Keep this file safe — it contains your private keys."
            + (
                " It is encrypted with your PIN."
                if self._core.vault is not None and self._core.vault.has_pin
                else " Your vault has no PIN, so the file is NOT encrypted."
            ),
        )

    def _import_bundle(self) -> None:
        assert self._core is not None
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Import Identity Bundle",
            "",
            "JSON (*.json)",
        )
        if not path:
            return
        try:
            doc = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception as exc:
            QMessageBox.critical(self, "Import failed", f"Could not read file: {exc}")
            return
        if doc.get("magic") != "HANDSHAKE-BUNDLE":
            QMessageBox.critical(
                self, "Import failed", "That file is not a Handshake bundle."
            )
            return
        pin: str | None = None
        if doc.get("encrypted"):
            pin, ok = QInputDialog.getText(
                self,
                "Bundle PIN",
                "This bundle is PIN-protected. Enter the PIN:",
                QLineEdit.EchoMode.Password,
            )
            if not ok:
                return
        confirm = QMessageBox.question(
            self,
            "Import identity",
            "This replaces your current identity, peers and chat history.\n"
            "Continue?",
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        try:
            self._core.import_bundle(path, pin)
        except VaultError as exc:
            QMessageBox.critical(self, "Import failed", str(exc))
            return
        except Exception as exc:
            QMessageBox.critical(self, "Import failed", str(exc))
            return
        self._imported = True
        if self._on_imported is not None:
            self._on_imported()
        self.accept()

class MirrorSettingsDialog(QDialog):
    def __init__(
        self,
        pairing_key: str | None,
        trusted_mirrors: list[TrustedMirror],
        parent=None,
        *,
        can_manage: bool = True,
        primary_device_id: str = "",
        core: AppCore | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Mirror devices")
        self.resize(500, 560)
        self.pairing_key = pairing_key
        self.trusted_mirrors = list(trusted_mirrors)
        self._can_manage = can_manage
        self._primary_device_id = primary_device_id
        self._core = core
        self._mirror_items: dict[str, QListWidgetItem] = {}

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        title = QLabel("Mirror devices")
        title.setObjectName("h1")
        layout.addWidget(title)
        description = QLabel(
            "Generate a one-time pairing key for a new mirror. Trusted "
            "mirrors will be listed here so you can revoke their trust."
        )
        description.setObjectName("muted")
        description.setWordWrap(True)
        layout.addWidget(description)
        if core is not None:
            sync_note = QLabel(
                "Status refreshes automatically. Pending updates disappear "
                "after the mirror confirms receipt."
            )
            sync_note.setObjectName("muted")
            sync_note.setWordWrap(True)
            layout.addWidget(sync_note)
        if not can_manage:
            read_only_note = QLabel(
                "Only the primary mirror device can pair or revoke devices."
            )
            read_only_note.setObjectName("muted")
            read_only_note.setWordWrap(True)
            layout.addWidget(read_only_note)

        self.mirror_list = QListWidget()
        self.mirror_list.currentItemChanged.connect(
            lambda current, _previous: self.revoke_mirror_btn.setEnabled(
                self._can_manage
                and current is not None
                and current.data(Qt.ItemDataRole.UserRole) is not None
            )
        )
        layout.addWidget(self.mirror_list)
        self.revoke_mirror_btn = QPushButton("Revoke selected mirror")
        self.revoke_mirror_btn.setEnabled(False)
        self.revoke_mirror_btn.clicked.connect(self._revoke_selected_mirror)
        layout.addWidget(self.revoke_mirror_btn)
        self._render_mirrors()

        pairing_title = QLabel("Pair a new mirror")
        pairing_title.setObjectName("h2")
        layout.addWidget(pairing_title)
        self.generate_key_btn = QPushButton("Generate pairing key")
        self.generate_key_btn.setObjectName("primary")
        self.generate_key_btn.clicked.connect(self._generate_mirror_key)
        self.generate_key_btn.setEnabled(can_manage)
        layout.addWidget(self.generate_key_btn)
        self.key_display = QLineEdit(self.pairing_key or "")
        self.key_display.setReadOnly(True)
        self.key_display.setPlaceholderText("No pairing key is active")
        self.key_display.setObjectName("key_display")
        layout.addWidget(self.key_display)

        key_actions = QHBoxLayout()
        self.copy_key_btn = QPushButton("Copy key")
        self.copy_key_btn.clicked.connect(self._copy_key)
        self.copy_key_btn.setEnabled(can_manage)
        key_actions.addWidget(self.copy_key_btn)
        revoke_key_btn = QPushButton("Revoke pairing key")
        revoke_key_btn.clicked.connect(self._revoke_mirror_key)
        revoke_key_btn.setEnabled(can_manage)
        key_actions.addWidget(revoke_key_btn)
        layout.addLayout(key_actions)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._sync_status_timer = QTimer(self)
        self._sync_status_timer.setInterval(1000)
        self._sync_status_timer.timeout.connect(self._refresh_sync_status)
        self.finished.connect(self._sync_status_timer.stop)
        if core is not None:
            self._sync_status_timer.start()

    def _render_mirrors(self) -> None:
        self.mirror_list.clear()
        self._mirror_items.clear()
        if not self.trusted_mirrors:
            item = QListWidgetItem("No trusted mirrors yet")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.mirror_list.addItem(item)
            self._refresh_sync_status()
            return
        for mirror in self.trusted_mirrors:
            address = (
                f"{mirror.host}:{mirror.port}"
                if mirror.host and mirror.port
                else "Address not available"
            )
            item = QListWidgetItem(
                f"{mirror.label}\n{address}\nDevice ID: {mirror.device_id}"
            )
            if mirror.device_id != self._primary_device_id:
                item.setData(Qt.ItemDataRole.UserRole, mirror.device_id)
            self.mirror_list.addItem(item)
            self._mirror_items[mirror.device_id] = item
        self._refresh_sync_status()

    def _refresh_sync_status(self) -> None:
        statuses = (
            self._core.mirror_sync_status()
            if self._core is not None
            else {}
        )
        for mirror in self.trusted_mirrors:
            item = self._mirror_items.get(mirror.device_id)
            if item is None:
                continue
            address = (
                f"{mirror.host}:{mirror.port}"
                if mirror.host and mirror.port
                else "Address not available"
            )
            status = statuses.get(mirror.device_id)
            if status is None:
                status_text = "Sync: unavailable"
            else:
                connected, pending = status
                if connected:
                    state_text = "Connected"
                else:
                    state_text = "Offline"
                if pending:
                    update_word = "update" if pending == 1 else "updates"
                    delivery_text = (
                        f"{pending} {update_word} awaiting acknowledgement"
                        if connected
                        else f"{pending} {update_word} queued"
                    )
                else:
                    delivery_text = (
                        "no pending updates"
                        if connected
                        else "no queued updates"
                    )
                status_text = f"Sync: {state_text}; {delivery_text}"
            item.setText(
                f"{mirror.label}\n{address}\n"
                f"Device ID: {mirror.device_id}\n{status_text}"
            )

    def _revoke_selected_mirror(self) -> None:
        if not self._can_manage:
            return
        item = self.mirror_list.currentItem()
        if item is None:
            return
        device_id = item.data(Qt.ItemDataRole.UserRole)
        if device_id is None:
            return
        answer = QMessageBox.question(
            self,
            "Revoke mirror",
            "This device will no longer be trusted for future mirror sync. "
            "Data already copied to it cannot be erased.\n\nRevoke it?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.trusted_mirrors = [
            mirror
            for mirror in self.trusted_mirrors
            if mirror.device_id != device_id
        ]
        self._render_mirrors()

    def _generate_mirror_key(self) -> None:
        if not self._can_manage:
            return
        self.pairing_key = generate_mirror_key()
        self.key_display.setText(self.pairing_key)
        QMessageBox.information(
            self,
            "Key generated",
            "A new pairing key has been generated. Copy it and enter it on "
            "the new device.",
        )

    def _copy_key(self) -> None:
        if self.key_display.text():
            QApplication.clipboard().setText(self.key_display.text())
            QMessageBox.information(self, "Copied", "Pairing key copied.")

    def _revoke_mirror_key(self) -> None:
        if not self._can_manage:
            return
        self.pairing_key = None
        self.key_display.clear()
