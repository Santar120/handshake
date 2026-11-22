"""Tests for the sidebar navigation controls."""

from __future__ import annotations

from PySide6.QtWidgets import QBoxLayout

from app.core.appcore import AppCore
from app.core.identity import new_identity
from app.core.vault import Vault
from app.ui.main_window import MainWindow


def test_identity_action_sits_by_hamburger_and_compacts_when_collapsed(
    qapp, tmp_path
):
    core = AppCore()
    core.vault = Vault.create(
        tmp_path / "vault.json", new_identity("Alice"), None
    )
    core.dialer = None
    core.listener = None
    window = MainWindow(core)
    try:
        assert (
            window._identity_button.parentWidget()
            is window._sidebar_toggle.parentWidget()
        )
        assert window._identity_button.text() == "My Identity"
        assert not window._sidebar_toggle.icon().isNull()
        assert (
            window._identity_button.iconSize()
            == window._sidebar_toggle.iconSize()
        )
        assert window._identity_button.height() == window._sidebar_toggle.height()
        assert (
            window._sidebar_nav_layout.direction()
            == QBoxLayout.Direction.LeftToRight
        )

        window._stack.setCurrentWidget(window._chat_view)
        window._identity_button.click()
        assert window._stack.currentWidget() is window._identity_page

        window._toggle_sidebar()
        assert window._sidebar_collapsed
        assert window._sidebar.width() == 48
        assert (
            window._sidebar_nav_layout.direction()
            == QBoxLayout.Direction.TopToBottom
        )
        assert window._sidebar_nav_layout.stretch(1) == 0
        assert window._sidebar_nav_layout.spacing() == 10
        assert window._identity_button.text() == ""
        assert (
            window._identity_button.size() == window._sidebar_toggle.size()
        )
        assert (
            window._identity_button.iconSize()
            == window._sidebar_toggle.iconSize()
        )
        assert not window._identity_button.icon().isNull()
        assert window._identity_button.toolTip() == "My Identity"
        assert window._sidebar_toggle.accessibleName() == "Expand sidebar"

        window._toggle_sidebar()
        assert not window._sidebar_collapsed
        assert window._identity_button.text() == "My Identity"
        assert window._identity_button.height() == window._sidebar_toggle.height()
        assert (
            window._sidebar_nav_layout.direction()
            == QBoxLayout.Direction.LeftToRight
        )
        assert window._sidebar_nav_layout.stretch(1) == 1
    finally:
        window.close()
