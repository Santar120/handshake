"""Tests for the add-a-second-device (mirror) flow at the AppCore level.

Covers the sender side (mirror_to), the receiver side (_on_message storing a
pending mirror + emitting mirror_received), and the accept/reject decisions
(accept_mirror replaces identity, wrong PIN preserves it, reject clears).
"""

from __future__ import annotations

import json
from pathlib import Path

from app.core.appcore import AppCore
from app.core.identity import new_identity
from app.core.paths import vault_path
from app.core.vault import Vault
from app.protocol.messages import CTL_MIRROR, TYPE_CONTROL, Envelope


class _FakeConn:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list = []
        self._fail = fail

    async def send_envelope(self, env) -> None:
        if self._fail:
            raise OSError("boom")
        self.sent.append(env)


def _core_with_conn(qapp, tmp_path: Path, conn) -> AppCore:
    """A real (unstarted) AppCore with a vault and a stubbed _run.

    The vault lives in tmp_path — fine for the *sender* side, which only
    reads self.vault / self.archive and never touches vault_path().
    """
    from app.core.archive import Archive

    core = AppCore()
    core.vault = Vault.create(tmp_path / "vault.json", new_identity("Alice"), None)
    core.archive = Archive(core.vault._key, tmp_path / "archive")
    core.dialer = None
    core.listener = None
    core._connection_for = lambda fp: conn  # type: ignore[method-assign]

    def _run(coro):
        import asyncio

        return asyncio.run(coro)

    core._run = _run  # type: ignore[method-assign]
    return core


def _receiver_core(qapp, conn) -> AppCore:
    """A receiver whose vault sits at the real vault_path() (hs_home).

    accept_mirror imports into vault_path(), so the throwaway identity must
    live there for the replace to be observable. _adopt_vault is stubbed to
    avoid binding a real listener port.
    """
    from app.core.archive import Archive

    core = AppCore()
    core.vault = Vault.create(vault_path(), new_identity("Alice"), None)
    core.archive = Archive(core.vault._key)
    core.dialer = None
    core.listener = None
    core._connection_for = lambda fp: conn  # type: ignore[method-assign]

    def _run(coro):
        import asyncio

        return asyncio.run(coro)

    core._run = _run  # type: ignore[method-assign]

    def _adopt(vault):
        core.vault = vault
        core.archive = Archive(vault._key)

    core._adopt_vault = _adopt  # type: ignore[method-assign]
    return core


def _mirror_envelope(source_fp: str, bundle: str) -> Envelope:
    return Envelope.control(source_fp, 0, CTL_MIRROR, bundle=bundle)


def test_mirror_to_sends_ctl_mirror_envelope(qapp, tmp_path: Path):
    conn = _FakeConn()
    core = _core_with_conn(qapp, tmp_path, conn)
    source_fp = core.identity.fingerprint_display

    core.mirror_to(source_fp)

    assert len(conn.sent) == 1
    env = conn.sent[0]
    assert env.type == TYPE_CONTROL
    assert env.payload["subtype"] == CTL_MIRROR
    # No-PIN source exports a plaintext bundle carrying its own identity.
    doc = json.loads(env.payload["bundle"])
    assert doc["magic"] == "HANDSHAKE-BUNDLE"
    assert doc["plain"]["identity"]["alias"] == "Alice"


def test_mirror_to_emits_error_when_not_connected(qapp, tmp_path: Path):
    core = _core_with_conn(qapp, tmp_path, None)
    errors: list[str] = []
    core.error.connect(errors.append)

    core.mirror_to("AAAA BBBB CCCC DDDD EEEE FFFF GGGG HHHH")

    assert any("not connected" in e for e in errors)


def test_on_message_stores_and_emits_pending_mirror(qapp, tmp_path: Path):
    core = _core_with_conn(qapp, tmp_path, _FakeConn())
    received: list[str] = []
    core.mirror_received.connect(received.append)

    source_fp = "AAAA BBBB CCCC DDDD EEEE FFFF GGGG HHHH"
    core._on_message(source_fp, _mirror_envelope(source_fp, "BUNDLE-TEXT"))

    assert core.pending_mirror() == (source_fp, "BUNDLE-TEXT")
    assert received == [source_fp]


def test_accept_mirror_replaces_identity(qapp, hs_home, tmp_path: Path):
    # Source device with a distinct identity, exporting a plaintext bundle.
    src_identity = new_identity("Source")
    src_vault = Vault.create(tmp_path / "src.json", src_identity, None)
    bundle = src_vault.export_bundle({})

    core = _receiver_core(qapp, _FakeConn())
    states: list[tuple[str, str]] = []
    core.state_changed.connect(lambda fp, state: states.append((fp, state)))

    source_fp = src_identity.fingerprint_display
    core._on_message(source_fp, _mirror_envelope(source_fp, bundle))
    assert core.pending_mirror() is not None

    core.accept_mirror(None)

    # Identity is now the source's; the throwaway "Alice" is gone.
    assert core.vault.identity.alias == "Source"
    assert core.vault.identity.fingerprint_display == source_fp
    assert core.pending_mirror() is None
    assert ("imported", "device mirrored") in states


def test_accept_mirror_wrong_pin_preserves_identity(qapp, hs_home, tmp_path: Path):
    # PIN-protected source bundle; the receiver guesses the wrong PIN.
    src_identity = new_identity("Source")
    src_vault = Vault.create(tmp_path / "src.json", src_identity, "1234")
    bundle = src_vault.export_bundle({})

    core = _receiver_core(qapp, _FakeConn())
    errors: list[str] = []
    core.error.connect(errors.append)

    source_fp = src_identity.fingerprint_display
    core._on_message(source_fp, _mirror_envelope(source_fp, bundle))

    core.accept_mirror("9999")

    # Wrong PIN: identity untouched, pending cleared, error surfaced.
    assert core.vault.identity.alias == "Alice"
    assert core.pending_mirror() is None
    assert any("mirror failed" in e for e in errors)


def test_reject_mirror_clears_pending(qapp, tmp_path: Path):
    core = _core_with_conn(qapp, tmp_path, _FakeConn())
    source_fp = "AAAA BBBB CCCC DDDD EEEE FFFF GGGG HHHH"
    core._on_message(source_fp, _mirror_envelope(source_fp, "BUNDLE-TEXT"))
    assert core.pending_mirror() is not None

    core.reject_mirror()

    assert core.pending_mirror() is None
