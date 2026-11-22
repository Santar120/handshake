"""Tests for identity-card field presentation."""

from __future__ import annotations

from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QWidget

from app.core.identity import new_identity
from app.ui.identity_card_widget import IdentityCardWidget
from app.ui.theme import DARK_QSS


def test_identity_card_fields_have_transparent_backgrounds(qapp):
    card = IdentityCardWidget(new_identity("Alice"))
    card.setStyleSheet(DARK_QSS)
    card.show()
    qapp.processEvents()
    try:
        fields = card.findChildren(QWidget, "identityField")
        labels = card.findChildren(QWidget, "identityFieldLabel")
        assert fields
        assert labels
        assert all(
            widget.palette().color(QPalette.ColorRole.Window).alpha() == 0
            for widget in fields + labels
        )
    finally:
        card.close()
