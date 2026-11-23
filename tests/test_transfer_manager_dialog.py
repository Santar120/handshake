from __future__ import annotations

from app.core.appcore import AppCore
from app.ui.transfer_manager_dialog import TransferManagerDialog


def test_transfer_manager_shows_history_and_updates_active_item(qapp):
    core = AppCore()
    fingerprint = "AAAA BBBB CCCC DDDD EEEE FFFF GGGG HHHH"
    dialog = TransferManagerDialog(
        core,
        "Bob",
        fingerprint,
        {(fingerprint, "transfer-1"): "Offer sent"},
    )
    assert dialog.transfers.count() == 1
    assert "Offer sent" in dialog.transfers.item(0).text()

    core.file_transfer_updated.emit(fingerprint, "transfer-1", "Delivered")
    core.file_transfer_updated.emit(fingerprint, "transfer-2", "In progress")

    assert dialog.transfers.count() == 2
    assert "Delivered" in dialog.transfers.item(0).text()
    assert "In progress" in dialog.transfers.item(1).text()
