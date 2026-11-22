"""First-run choice: create an identity or mirror an existing device."""

from __future__ import annotations

import json
import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.appcore import AppCore
from ..core.identity import Identity
from .identity_card_widget import IdentityCardWidget


class OnboardingDialog(QDialog):
    """Three-step onboarding. On accept, .identity() is available."""

    def __init__(self, core: AppCore | None = None, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Welcome to Handshake")
        self.resize(640, 560)
        self._identity: Identity | None = None
        self._core = core
        self._mirrored = False

        self._stack = QVBoxLayout(self)
        self._stack.setSpacing(12)

        # -- Start page ----------------------------------------------------
        self._start_page = QWidget()
        start_layout = QVBoxLayout(self._start_page)
        start_layout.setSpacing(12)
        start_title = QLabel("Welcome to Handshake")
        start_title.setObjectName("h1")
        start_layout.addWidget(start_title)
        start_desc = QLabel(
            "Create a new identity, or make this computer a mirror of a "
            "device you already use."
        )
        start_desc.setObjectName("muted")
        start_desc.setWordWrap(True)
        start_layout.addWidget(start_desc)
        create_btn = QPushButton("Create a new identity")
        create_btn.setObjectName("primary")
        create_btn.clicked.connect(lambda: self._show_page(self._pin_page))
        start_layout.addWidget(create_btn)
        mirror_start_btn = QPushButton("Mirror a primary device…")
        mirror_start_btn.clicked.connect(
            lambda: self._show_page(self._mirror_page)
        )
        start_layout.addWidget(mirror_start_btn)
        start_layout.addStretch(1)

        # -- Step 1: PIN ----------------------------------------------------
        self._pin_page = QWidget()
        pin_layout = QVBoxLayout(self._pin_page)
        pin_layout.setSpacing(10)
        h = QLabel("Set a PIN")
        h.setObjectName("h1")
        pin_layout.addWidget(h)
        desc = QLabel(
            "This PIN encrypts your identity and chat history on this "
            "computer. Choose 6–8 digits.\n\nYou can skip this — but then "
            "your identity is stored unencrypted."
        )
        desc.setObjectName("muted")
        desc.setWordWrap(True)
        pin_layout.addWidget(desc)

        self.pin_edit = QLineEdit()
        self.pin_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pin_edit.setMaxLength(8)
        self.pin_edit.setPlaceholderText("6–8 digit PIN")
        pin_layout.addWidget(self.pin_edit)

        self.pin_confirm = QLineEdit()
        self.pin_confirm.setEchoMode(QLineEdit.EchoMode.Password)
        self.pin_confirm.setMaxLength(8)
        self.pin_confirm.setPlaceholderText("Repeat PIN")
        pin_layout.addWidget(self.pin_confirm)

        self.skip_pin = QCheckBox("Skip PIN (store identity unencrypted)")
        self.skip_pin.toggled.connect(self._pin_toggled)
        pin_layout.addWidget(self.skip_pin)
        self._pin_toggled(self.skip_pin.isChecked())

        next_btn = QPushButton("Next")
        next_btn.setObjectName("primary")
        next_btn.clicked.connect(self._step1_next)
        pin_layout.addWidget(next_btn, alignment=Qt.AlignmentFlag.AlignRight)
        pin_layout.addStretch(1)

        # -- Step 2: alias --------------------------------------------------
        self._alias_page = QWidget()
        alias_layout = QVBoxLayout(self._alias_page)
        alias_layout.setSpacing(10)
        h2 = QLabel("Choose an alias")
        h2.setObjectName("h1")
        alias_layout.addWidget(h2)
        desc2 = QLabel("This name appears on your Identity Card and in chats.")
        desc2.setObjectName("muted")
        alias_layout.addWidget(desc2)
        self.alias_edit = QLineEdit()
        self.alias_edit.setPlaceholderText("e.g. Alice")
        self.alias_edit.setMaxLength(32)
        alias_layout.addWidget(self.alias_edit)
        back2 = QPushButton("Back")
        back2.clicked.connect(lambda: self._show_page(self._pin_page))
        next2 = QPushButton("Create my identity")
        next2.setObjectName("primary")
        next2.clicked.connect(self._step2_next)
        row2 = _hrow(back2, next2)
        alias_layout.addLayout(row2)
        alias_layout.addStretch(1)

        # -- Step 3: identity card ------------------------------------------
        self._card_page = QWidget()
        card_layout = QVBoxLayout(self._card_page)
        card_layout.setSpacing(10)
        h3 = QLabel("Your Identity Card")
        h3.setObjectName("h1")
        card_layout.addWidget(h3)
        desc3 = QLabel(
            "Share this card with the people you want to talk to — paste "
            "the text or show the QR code. They add it to their Handshake."
        )
        desc3.setObjectName("muted")
        desc3.setWordWrap(True)
        card_layout.addWidget(desc3)
        self._card_holder = QVBoxLayout()
        card_layout.addLayout(self._card_holder)
        done = QPushButton("Done")
        done.setObjectName("primary")
        done.clicked.connect(self.accept)
        card_layout.addWidget(done, alignment=Qt.AlignmentFlag.AlignRight)
        card_layout.addStretch(1)

        # -- Step 4: Mirror Primary ------------------------------------------
        self._mirror_page = QWidget()
        mirror_layout = QVBoxLayout(self._mirror_page)
        mirror_layout.setSpacing(10)
        h4 = QLabel("Mirror a Primary Device")
        h4.setObjectName("h2")
        mirror_layout.addWidget(h4)
        desc4 = QLabel(
            "Enter the primary device's address and the pairing key "
            "generated on that device to clone it."
        )
        desc4.setObjectName("muted")
        desc4.setWordWrap(True)
        mirror_layout.addWidget(desc4)

        self.mirror_address_edit = QLineEdit()
        self.mirror_address_edit.setPlaceholderText("e.g. 127.0.0.1:41337")
        mirror_layout.addWidget(QLabel("Primary Address (host:port):"))
        mirror_layout.addWidget(self.mirror_address_edit)

        self.mirror_key_edit = QLineEdit()
        self.mirror_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.mirror_key_edit.setPlaceholderText(
            "MIRROR-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX"
        )
        mirror_layout.addWidget(QLabel("Pairing Key:"))
        mirror_layout.addWidget(self.mirror_key_edit)

        self._mirror_btn = QPushButton("Attempt to Mirror")
        self._mirror_btn.setObjectName("primary")
        self._mirror_btn.clicked.connect(self._attempt_mirror)
        mirror_layout.addWidget(self._mirror_btn)
        self._mirror_status = QLabel("")
        self._mirror_status.setObjectName("muted")
        self._mirror_status.setWordWrap(True)
        mirror_layout.addWidget(self._mirror_status)
        back_mirror = QPushButton("Back")
        back_mirror.clicked.connect(self._back_from_mirror)
        mirror_layout.addWidget(back_mirror, alignment=Qt.AlignmentFlag.AlignRight)
        mirror_layout.addStretch(1)

        self._stack.addWidget(self._start_page)
        self._stack.addWidget(self._pin_page)
        self._stack.addWidget(self._alias_page)
        self._stack.addWidget(self._card_page)
        self._stack.addWidget(self._mirror_page)
        self._show_page(self._start_page)

        if self._core is not None:
            self._core.mirror_received.connect(self._on_mirror_received)
            self._core.error.connect(self._on_core_error)
            self._core.connection_lost.connect(self._on_connection_lost)

    # -- helpers -----------------------------------------------------------

    def _show_page(self, page: QWidget) -> None:
        for w in (
            self._start_page,
            self._pin_page,
            self._alias_page,
            self._card_page,
            self._mirror_page,
        ):
            w.setVisible(w is page)

    def _back_from_mirror(self) -> None:
        if self._core is not None:
            self._core.cancel_mirror_setup()
        self._mirror_btn.setEnabled(True)
        self._mirror_status.clear()
        self._show_page(self._start_page)

    def _pin_toggled(self, skipped: bool) -> None:
        self.pin_edit.setEnabled(not skipped)
        self.pin_confirm.setEnabled(not skipped)

    def _step1_next(self) -> None:
        if self.skip_pin.isChecked():
            self._pin = None
        else:
            pin = self.pin_edit.text().strip()
            if not (pin.isdigit() and 6 <= len(pin) <= 8):
                QMessageBox.warning(self, "PIN", "PIN must be 6–8 digits.")
                return
            if pin != self.pin_confirm.text().strip():
                QMessageBox.warning(self, "PIN", "PINs do not match.")
                return
            self._pin = pin
        self._show_page(self._alias_page)
        self.alias_edit.setFocus()

    def _step2_next(self) -> None:
        alias = self.alias_edit.text().strip()
        if not alias:
            QMessageBox.warning(self, "Alias", "Please choose an alias.")
            return
        from ..core.identity import new_identity

        self._identity = new_identity(alias)
        card = IdentityCardWidget(self._identity)
        self._card_holder.addWidget(card)
        self._show_page(self._card_page)

    def _attempt_mirror(self) -> None:
        if self._core is None:
            QMessageBox.warning(
                self, "Mirror device", "Mirror setup is unavailable right now."
            )
            return
        address = self.mirror_address_edit.text().strip()
        pairing_key = self.mirror_key_edit.text().strip().upper()
        try:
            host, port = _parse_address(address)
        except ValueError as exc:
            QMessageBox.warning(self, "Primary address", str(exc))
            return
        if not re.fullmatch(
            r"MIRROR-(?:[A-Z2-7]{4}-){7}[A-Z2-7]{4}", pairing_key
        ):
            QMessageBox.warning(
                self,
                "Pairing key",
                "Enter the complete key in the format "
                "MIRROR-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX.",
            )
            return

        self._mirror_status.setText("Connecting to the primary device…")
        try:
            self._core.start_mirror_setup()
            self._core.connect_mirror(host, port, pairing_key)
        except Exception as exc:
            self._mirror_status.setText(f"Could not connect: {exc}")
            return
        self._mirror_btn.setEnabled(False)
        self._mirror_status.setText(
            "Connected securely. Waiting for approval on the primary device…"
        )

    def _on_mirror_received(self, source_fp: str) -> None:
        if self._core is None:
            return
        pending = self._core.pending_mirror()
        if pending is None:
            return
        _, bundle = pending
        try:
            document = json.loads(bundle)
            if not isinstance(document, dict):
                raise ValueError("the bundle root is not an object")
        except (json.JSONDecodeError, TypeError, ValueError):
            self._core.reject_mirror()
            self._mirror_status.setText("The primary sent an invalid bundle.")
            self._mirror_btn.setEnabled(True)
            return

        if document.get("encrypted"):
            while self._core.pending_mirror() is not None:
                pin, accepted = QInputDialog.getText(
                    self,
                    "Primary device PIN",
                    "Enter the PIN used by the primary device:",
                    QLineEdit.EchoMode.Password,
                )
                if not accepted:
                    self._core.reject_mirror()
                    self._mirror_status.setText("Mirror setup cancelled.")
                    self._mirror_btn.setEnabled(True)
                    return
                if self._core.accept_mirror(pin):
                    break
                QMessageBox.warning(
                    self,
                    "Mirror failed",
                    "Could not open the primary's bundle. Check the PIN and "
                    "try again, or cancel to stop mirroring.",
                )
            else:
                return
        elif not self._core.accept_mirror(None):
            self._mirror_status.setText(
                "Could not import the primary's bundle."
            )
            self._mirror_btn.setEnabled(True)
            return
        self._mirrored = True
        self.accept()

    def _on_core_error(self, message: str) -> None:
        if self._mirror_page.isVisible():
            self._mirror_status.setText(message)

    def _on_connection_lost(self, _fp: str, reason: str) -> None:
        if self._mirror_page.isVisible():
            self._mirror_status.setText(f"Connection closed: {reason}")
            self._mirror_btn.setEnabled(True)

    # -- results -----------------------------------------------------------

    def pin(self) -> str | None:
        return getattr(self, "_pin", None)

    def identity(self) -> Identity | None:
        return self._identity

    def mirrored(self) -> bool:
        return self._mirrored


def _hrow(*widgets: QWidget) -> "QHBoxLayout":
    from PySide6.QtWidgets import QHBoxLayout

    row = QHBoxLayout()
    row.addStretch(1)
    for w in widgets:
        row.addWidget(w)
    return row


def _parse_address(value: str) -> tuple[str, int]:
    """Parse a primary address in host:port or [IPv6]:port form."""
    host = ""
    port_text = ""
    if value.startswith("["):
        closing = value.find("]")
        if closing < 0 or value[closing + 1 : closing + 2] != ":":
            raise ValueError("Use [IPv6 address]:port.")
        host = value[1:closing]
        port_text = value[closing + 2 :]
    else:
        host, separator, port_text = value.rpartition(":")
        if not separator:
            raise ValueError("Enter the primary address as host:port.")
    if not host or not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
        raise ValueError("Enter a host and a port from 1 to 65535.")
    return host, int(port_text)
