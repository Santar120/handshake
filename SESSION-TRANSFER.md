# Handshake — Session Transfer

> Read this first if you're a fresh AI session picking up this project.
> Last updated: 2026-11-21. Working tree clean, `main` at `9f446ac`.

## 1. What this project is

**Handshake** — a cross-platform (macOS/Windows/Linux), GUI-only,
**serverless peer-to-peer encrypted chat app** built from a single Python
codebase. Full spec: `handshake-build-prompt.md` in the repo root.

- **Phase 0 (MVP), Phase 1 (SQLite archive), and Phase 2 (second-device
  mirror) are COMPLETE.**
- The user is **NOT a crypto expert**. They want plain-language
  explanations, short answers, and **one item at a time**.
- The user prefers small, incremental steps: "don't overthink it, break it
  up into smaller components."
- Repo: https://github.com/Santar120/handshake (public, branch `main`,
  `gh` CLI logged in as Santar120). License: GPL-3.0.

## 2. Environment (critical)

- **macOS**, workspace: `/Users/santar/Library/CloudStorage/SynologyDrive-KittyCat/Handshake-p2p-chat`
- ⚠️ Workspace is on **Synology Drive sync** — files can flap in/out of the
  git index. **Commit specific files, never `git add -A`.**
- **Python 3.13.18** via Homebrew (`/opt/homebrew/bin/python3.13`). System
  `python3` is 3.9.6 — too old.
- venv at `.venv` in workspace root. **Always use `.venv/bin/python`.**
  `python` is NOT on PATH.
- Deps (installed): PySide6 6.12.0, cryptography 50.0.2, argon2-cffi
  25.1.0, qrcode 8.2, Pillow, pytest 9.2.0, shiboken6 6.12.0.
- Tests: **15 files, 126 tests, ALL GREEN** (last verified). Run:
  `.venv/bin/python -m pytest tests/ -q`

## 3. Crypto stack (LOCKED — do not change)

- X25519 (ephemeral ECDH), Ed25519 (signing/fingerprints), HKDF-SHA256
  (derivation), ChaCha20-Poly1305 (AEAD frames), AES-256-GCM
  (vault/archive), argon2id (PIN).
- No TLS, no home-rolled crypto. cryptography 50.0.2 has **NO**
  XChaCha20Poly1305.
- **Nonce layout (FINAL):** `nonce(12) = prefix(8) || counter(4 BE)`. Two
  8-byte prefixes derived from session key via HKDF (info
  `handshake-v1-nonce-a` / `-nonce-b`). Side whose fingerprint sorts FIRST
  sends with prefix_a / receives with prefix_b.
- **Session key:** HKDF-SHA256 over ephemeral ECDH, info =
  `b"handshake-v1" || fp_min || fp_max (+ psk utf-8)` — fingerprints
  SORTED.
- **Fingerprint:** first 160 bits of SHA-256(x25519_pub || ed25519_pub),
  shown as 8 groups of 4 uppercase base32 chars.

## 4. Architecture

**Start here: `docs/ARCHITECTURE.md`** — component map, key flows, seams,
threading model. Wire format: `docs/PROTOCOL.md`. Crypto decisions:
`docs/SECURITY.md`. Roadmap: `docs/PLAN.md`.

- asyncio networking on a background thread, bridged to PySide6 Qt UI via
  `AppCore(QObject)` with Qt signals.
- Layout:
  - `app/core/` — `vault.py` (Peer/Settings/Vault), `appcore.py` (AppCore
    bridge), `identity.py` (Identity/PeerIdentity, card render/parse),
    `addresses.py` (LAN/public IP detection, `best_address`), `crypto.py`,
    `archive.py` (SQLite), `paths.py`
  - `app/net/` — `listener.py` (inbound), `dialer.py` (outbound),
    `connection.py` (PeerConnection, handshake both roles), `discovery.py`
    (opt-in, time-limited LAN UDP beacons)
  - `app/protocol/` — `frames.py`, `channel.py` (EncryptedChannel),
    `handshake.py`, `messages.py`, `states.py`
  - `app/ui/` — `main_window.py` (MainWindow + ChatView),
    `add_peer_dialog.py`, `settings_dialog.py`, `identity_card_widget.py`,
    `lock_screen.py`, `screen_lock.py` (re-lock on OS screen lock),
    `onboarding.py`, `rotate_dialog.py`, `theme.py`
  - `app/main.py` — entry point

### Key data flow (peer address)

`Settings` (public_ip / lan_ip / custom_url) → `best_address(settings)`
(custom_url > public_ip > lan_ip) → `AppCore.advertised_address()` →
identity card `address:` line → add-peer dialog pre-fills `host_edit` from
the card's address → `Peer.host`/`port`.

### Key classes

- **`Peer`** (vault.py): `alias, x25519_pub, ed25519_pub, host, port,
  psk=None`; props `fingerprint`, `fingerprint_display`, `transport`
  (= `f"{host}:{port}"`); `to_dict`/`from_dict` (b64 keys).
- **`Settings`** (vault.py): `listen_port, archive_enabled,
  lock_timeout_minutes, theme, public_ip="", lan_ip="", custom_url=""`.
- **`Vault`**: `add_peer` (updates existing by fingerprint, else appends),
  `remove_peer(fingerprint)`, `find_peer_by_fingerprint`,
  `update_settings(**kwargs)` (ValueError on unknown key),
  `rotate_identity`, `export_bundle(archive)` / `import_bundle(text, path,
  pin, archive_dir, replace=False)` — full identity + history transfer.
  `import_bundle` validates/decrypts the bundle **before** unlinking an
  existing vault (a wrong PIN or corrupt file never destroys the current
  vault).
- **`Archive`** (archive.py): SQLite `archive/archive.db`, one row per
  message, per-message AES-256-GCM with the vault key. Every envelope
  carries a globally unique message id (`id`, 128 random bits, base64url —
  the "GRID"); inserts are idempotent (`INSERT OR IGNORE`). Legacy JSON
  archives auto-migrate on first open.
- **`AppCore`** signals: `state_changed(str,str)`,
  `message_received(str,object)`, `connection_lost(str,str)`, `error(str)`,
  `peer_discovered(str,str,str,int,str)`, `discovery_stopped()`,
  `mirror_received(str)`. Methods: `start/stop`, `onboard/unlock/verify_pin`,
  `add_peer(card_text, host, port, psk)`, `remove_peer(fp_display)`,
  `connect/disconnect/is_connected(fp_display)`, `send_text` (returns the
  envelope for local echo; archives the sender's own message),
  `load_history`, `settings/update_settings` (restarts listener if port
  changed), `advertised_address()`, `identity_card()/identity_qr_png()/
  export_card_json()`, `export_bundle(path)/import_bundle(path, pin)`,
  `start_discovery(duration)/stop_discovery()`, `rotate_keys()`, and the
  mirror flow: `mirror_to(fp)`, `pending_mirror()`, `accept_mirror(pin)`,
  `reject_mirror()`.
- **`Listener`**: inbound; unknown peers → `REJ_UNKNOWN_PEER` via
  `peer_lookup(x25519_pub, ed25519_pub)`.
- **`PeerConnection`**: `run()` = recv_loop → handshake (dialer or listener
  role) → CONNECTED → `CTL_CONNECT` → read_loop + heartbeat_loop.
  Constants: `HEARTBEAT_INTERVAL=10.0, KEEPALIVE_TIMEOUT=30.0,
  DIAL_TIMEOUT=10.0`. Control dispatch: ping/pong/keycheck handled locally;
  `rotate` and `mirror` forwarded to AppCore (`mirror` handled; `rotate`
  is a stub — rotation is local-only today).
- **`MainWindow`**: sidebar (My identity card, Peers `QListWidget` with
  `UserRole`=fingerprint_display, Add peer / Rotate keys / Settings
  buttons, minimize/expand toggle), `QStackedWidget` (identity page +
  ChatView), status bar. Right-click peer → Properties (fingerprint) /
  Remove peer. Right-click message → Details / Copy.
- **`ChatView`**: iPhone-style bubbles — mine right, theirs left, text
  only (no in-bubble name/time), date dividers, correct sides restored on
  resume (sender archives its own messages). Chat header shows the peer's
  name only (no fingerprint), a connected/disconnected pill, and a single
  Connect or Disconnect button (whichever applies). Right-click a bubble →
  Copy message / Copy time / Details… (sender, full time, type, sequence,
  message ID, sender fingerprint).
- **`AddPeerDialog`**: `card_edit`, `host_edit`, `port_edit`, `psk_edit`;
  `_validate_card()` pre-fills host/port from the parsed card (user can
  override); `peer_fields()` → `(card_text, host, port, psk)`.
- **`SettingsDialog`**: settings, peers, export/import bundle, and
  "Add a second device…" (`_mirror_device` — lists connected peers, sends
  the mirror to the first one).

## 5. Git history (newest first)

```
9f446ac Document architecture: component map, key flows, and seams
15f229d Add second-device mirror over the encrypted channel
8555d35 Polish chat UI: clean bubbles, name-only header, single button, sidebar toggle
45b8243 Migrate chat archive to SQLite with per-message IDs
90de414 Add date dividers and right-click menu to chat bubbles
f9b7cce Align chat bubbles: mine on the right, theirs on the left
1a66a4d Put bubble time on the same line as the sender name
0077200 Fix resumed chats losing message sides; improve bubble distinction
245f096 Lock app when the screen locks instead of on inactivity
7b09376 Echo sent messages in the sender's own chat view
a56c409 Allow multiple discovery instances on one machine via port range
a4017cf Add LAN peer discovery and auto-detect LAN IP on first launch
76ea721 Add right-click Remove peer menu; fix public-IP detect crash
056beda Fix settings dialog crash and clean up shutdown
5643b32 Add address feature (public/LAN/custom URL) and fix nav, connect, and exit bugs
9fb9ef9 Upgrade to Python 3.13
6f68c5a Add port to identity card; make own identity clickable to reshare
10b62bc Allow HANDSHAKE_PORT override for the default listen port
e40a677 Add GPL-3.0 license and contributing guide
ca18db2 Initial commit: Handshake P2P encrypted chat (Phase 0 MVP)
```

## 6. PENDING WORK — next up (see docs/PLAN.md for the full roadmap)

**Phase 2 (second-device mirror) is DONE** (commit 15f229d): Settings →
"Add a second device…" sends the full identity bundle (keys, peers,
settings, history) over the already-encrypted channel as a `CTL_MIRROR`
control message; the receiver confirms (entering the source PIN if the
bundle is encrypted) and becomes a full copy.

Next, in priority order:

1. **Phase 3 — Continuous mirroring.** After the initial mirror, keep both
   devices in sync: new messages, new peers, settings changes. Sync uses
   message ids (the GRID) for dedup and last-write-wins for editable data.
   Primary device is the source of truth when both are online.
2. **Phase 4 — Conflict rules.** Document and enforce: append-only
   messages merge cleanly; editable fields use last-write-wins; primary
   device wins ties.
3. **Back burner** (recorded in PLAN.md, not scheduled): relay system
   (user-run relays that only advertise availability — solves the
   coffee-shop outgoing-only case), passive check/listen (auto-reconnect
   without manual dialing), per-chat settings.

## 7. Gotchas (learned the hard way)

- **PySide6/Qt6 enums are strongly typed**: `Qt.TextInteractionFlag.TextSelectableByMouse`,
  `Qt.CursorShape.PointingHandCursor`, `Qt.MouseButton.LeftButton`,
  `Qt.ItemDataRole.UserRole`, `Qt.ContextMenuPolicy.CustomContextMenu`.
- `processEvents()` is a `QApplication` method, NOT a widget method — use
  `QApplication.processEvents()`. (Caused a real crash in `_detect_public`.)
- `QListWidget.clearSelection()` does NOT clear the current item — use
  `setCurrentItem(None)`.
- Qt signals must be declared at class level.
- **AppCore emits Qt signals from the background loop thread.** In tests,
  observe them with `spin_until(qapp, cond)` (pumps the event loop until
  the condition holds) — see `tests/conftest.py`.
- **Test isolation:** the `hs_home` fixture points `HANDSHAKE_HOME` at a
  fresh temp dir (isolates vault/archive). AppCore tests stub
  `_connection_for` and `_run` (see `tests/test_send_text.py`,
  `tests/test_mirror.py`); the receiver-side mirror tests stub
  `_adopt_vault` to avoid binding a real listener port.
- **Headless UI smoke test recipe:** `QT_QPA_PLATFORM=offscreen` +
  `QApplication([])`, construct widget, `QApplication.processEvents()`.
  Filter noise: `grep -vE "qt.qpa|propagateSizeHints|font family"`.
- `DEFAULT_LISTEN_PORT = int(os.environ.get("HANDSHAKE_PORT", "41337"))` —
  use `HANDSHAKE_PORT=41338` for a second test instance.
- Launch test instances: `HANDSHAKE_PORT=41337 .venv/bin/python -m app.main`
  (and 41338 for the second).

## 8. Memory

- Repo memory: `/memories/repo/handshake.md`. Update it when work
  completes.
