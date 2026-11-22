"""First-run mirror pairing over a real local encrypted connection."""

from __future__ import annotations

import socket
from pathlib import Path

import app.core.appcore as appcore_module
from app.core.appcore import AppCore
from app.core.archive import Archive
from app.core.identity import new_identity
from app.core.vault import Settings, TrustedMirror, Vault, generate_mirror_key
from app.net.dialer import Dialer
from app.net.listener import Listener
from app.protocol.messages import Envelope
from app.ui.onboarding import OnboardingDialog, _parse_address
from app.ui.settings_dialog import MirrorSettingsDialog, SettingsDialog
from PySide6.QtWidgets import QMessageBox, QPushButton
from conftest import spin_until


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_mirror_key_format_and_settings_roundtrip():
    key = generate_mirror_key()

    assert len(key) == len("MIRROR-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX-XXXX")
    assert key.startswith("MIRROR-")
    assert all(
        len(group) == 4 and all(char in "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567" for char in group)
        for group in key.removeprefix("MIRROR-").split("-")
    )
    assert Settings.from_dict({"mirror_pairing_key": key}).mirror_pairing_key == key
    assert Settings().mirror_pairing_key is None
    settings = Settings()
    assert Settings.from_dict(settings.to_dict()).device_id == settings.device_id
    assert (
        Settings.from_dict(settings.to_dict()).device_signing_key
        == settings.device_signing_key
    )
    assert Settings.from_dict({}).device_id != settings.device_id


def test_onboarding_offers_mirror_before_identity_creation(qapp):
    dialog = OnboardingDialog()

    assert not dialog._start_page.isHidden()
    assert dialog._pin_page.isHidden()
    assert dialog._mirror_page.isHidden()
    assert dialog.identity() is None
    assert _parse_address("example.test:41337") == ("example.test", 41337)
    assert _parse_address("[::1]:41337") == ("::1", 41337)
    dialog.close()


def test_settings_keeps_backup_controls_and_saves_generated_key(
    qapp, monkeypatch
):
    settings = Settings()
    dialog = SettingsDialog(settings, core=AppCore())
    button_text = {button.text() for button in dialog.findChildren(QPushButton)}

    assert "Export identity bundle…" in button_text
    assert "Import identity bundle…" in button_text
    assert "Mirror devices…" in button_text

    monkeypatch.setattr(QMessageBox, "information", lambda *_args: None)
    trusted = TrustedMirror(
        "a" * 32,
        "Laptop",
        "AAAA BBBB CCCC DDDD EEEE FFFF GGGG HHHH",
    )
    mirror_dialog = MirrorSettingsDialog(None, [trusted], dialog)
    assert mirror_dialog.mirror_list.count() == 1
    mirror_dialog.mirror_list.setCurrentRow(0)
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args: QMessageBox.StandardButton.Yes,
    )
    mirror_dialog._revoke_selected_mirror()
    assert mirror_dialog.trusted_mirrors == []

    mirror_dialog._generate_mirror_key()
    generated = mirror_dialog.key_display.text()
    assert settings.mirror_pairing_key is None

    dialog._mirror_pairing_key = mirror_dialog.pairing_key
    dialog._trusted_mirrors = mirror_dialog.trusted_mirrors
    dialog._save()
    assert dialog._settings.mirror_pairing_key == generated
    assert dialog._settings.trusted_mirrors == []
    assert settings.mirror_pairing_key is None


def test_secondary_mirror_cannot_manage_mirror_trust(qapp):
    trusted = TrustedMirror(
        "a" * 32,
        "Laptop",
        "AAAA BBBB CCCC DDDD EEEE FFFF GGGG HHHH",
    )
    dialog = MirrorSettingsDialog(
        "existing-key",
        [trusted],
        can_manage=False,
        primary_device_id="b" * 32,
    )

    dialog.mirror_list.setCurrentRow(0)
    assert not dialog.revoke_mirror_btn.isEnabled()
    assert not dialog.generate_key_btn.isEnabled()
    assert not dialog.copy_key_btn.isEnabled()
    dialog._revoke_selected_mirror()
    dialog._generate_mirror_key()
    assert dialog.trusted_mirrors == [trusted]
    assert dialog.pairing_key == "existing-key"


def test_mirror_settings_show_pending_delivery_status(qapp, tmp_path: Path):
    identity = new_identity("Alice")
    primary = Vault.create(tmp_path / "primary.json", identity, None)
    remote = Vault.create(tmp_path / "remote.json", identity, None)
    trusted = TrustedMirror(
        remote.settings.device_id,
        "Laptop",
        identity.fingerprint_display,
        device_public_key=remote.settings.device_public_key,
    )
    primary.settings.trusted_mirrors = [trusted]
    core = AppCore()
    core.vault = primary
    core.archive = Archive(primary._key, tmp_path / "archive")
    queued = Envelope.text(identity.fingerprint_display, 1, "pending")
    core.archive.queue_sync_event(
        identity.fingerprint_display,
        queued.__dict__,
        [remote.settings.device_id],
    )
    dialog = MirrorSettingsDialog(None, [trusted], core=core)
    item = dialog.mirror_list.item(0)

    assert "Sync: Offline; 1 update queued" in item.text()
    core.archive.acknowledge_sync_event(
        remote.settings.device_id, queued.id
    )
    dialog._refresh_sync_status()
    assert "Sync: Offline; no queued updates" in item.text()

    dialog.reject()
    assert not dialog._sync_status_timer.isActive()
    core.archive.close()


def test_first_run_mirror_authenticates_and_imports_bundle(
    qapp, hs_home, tmp_path: Path, monkeypatch
):
    pairing_key = generate_mirror_key()
    primary_identity = new_identity("Primary")
    primary_vault = Vault.create(
        tmp_path / "primary-vault.json", primary_identity, None
    )
    primary_vault.settings.mirror_pairing_key = pairing_key
    primary_vault.update_settings(
        presence_enabled=True,
        auto_connect_enabled=True,
    )
    primary_device_id = primary_vault.settings.device_id
    primary = AppCore()
    primary.start()
    primary.vault = primary_vault
    primary.archive = Archive(None, tmp_path / "primary-archive")
    history_peer = "AAAA BBBB CCCC DDDD EEEE FFFF GGGG HHHH"
    primary.archive.append(
        history_peer,
        Envelope.text(primary_identity.fingerprint_display, 1, "before mirror").__dict__,
    )
    primary.dialer = Dialer(
        primary_identity,
        on_message=primary._on_message,
        on_state=primary._on_state,
        on_closed=primary._on_closed,
    )
    primary.listener = Listener(
        primary_identity,
        primary._lookup_peer,
        on_message=primary._on_message,
        on_state=primary._on_state,
        on_closed=primary._on_closed,
    )

    primary_port = _free_port()
    target_port = _free_port()
    while target_port == primary_port:
        target_port = _free_port()
    primary._run(primary.listener.start("127.0.0.1", primary_port))

    receiver = AppCore()
    receiver.start()
    monkeypatch.setattr(appcore_module, "DEFAULT_LISTEN_PORT", target_port)
    receiver.start_mirror_setup()

    requests: list[str] = []
    received: list[str] = []
    lost: list[str] = []
    primary.mirror_requested.connect(requests.append)
    receiver.mirror_received.connect(received.append)
    receiver.connection_lost.connect(lambda _fp, reason: lost.append(reason))

    try:
        wrong_key = "MIRROR-" + "-".join(["AAAA"] * 8)
        receiver.connect_mirror("127.0.0.1", primary_port, wrong_key)
        assert spin_until(qapp, lambda: bool(lost))
        assert not requests

        receiver.start_mirror_setup()
        receiver_device_id = receiver._mirror_setup_device_id
        assert receiver_device_id is not None
        receiver.connect_mirror("127.0.0.1", primary_port, pairing_key)
        assert spin_until(qapp, lambda: bool(requests))
        assert primary.approve_mirror(requests[0])
        assert spin_until(qapp, lambda: bool(received))
        assert receiver.pending_mirror() is not None

        def adopt_without_listener(vault):
            receiver.vault = vault
            receiver.archive = Archive(vault._key)

        receiver._adopt_vault = adopt_without_listener
        assert receiver.accept_mirror(None)
        assert receiver.identity.alias == "Primary"
        assert receiver.vault.settings.listen_port == target_port
        assert receiver.vault.settings.mirror_pairing_key is None
        assert receiver.vault.settings.presence_enabled is False
        assert receiver.vault.settings.auto_connect_enabled is False
        assert receiver.vault.settings.device_id == receiver_device_id
        assert any(
            mirror.device_id == primary_device_id
            and mirror.device_public_key == primary_vault.settings.device_public_key
            and mirror.host == "127.0.0.1"
            and mirror.port == primary_port
            for mirror in receiver.vault.settings.trusted_mirrors
        )
        assert any(
            mirror.device_id == receiver_device_id
            and mirror.fingerprint_display
            == primary_identity.fingerprint_display
            and mirror.device_public_key == receiver.vault.settings.device_public_key
            and mirror.host == "127.0.0.1"
            and mirror.port == target_port
            for mirror in primary.vault.settings.trusted_mirrors
        )
        assert receiver.load_history(history_peer)[0]["payload"]["text"] == "before mirror"
        assert primary.vault.settings.mirror_pairing_key is None
    finally:
        receiver.stop()
        primary.stop()
        primary.archive.close()
