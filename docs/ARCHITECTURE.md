# Handshake — Architecture

What each component does and where the pieces connect. The wire format
lives in [PROTOCOL.md](PROTOCOL.md); crypto decisions in
[SECURITY.md](SECURITY.md); the roadmap in [PLAN.md](PLAN.md).

## Layers

```mermaid
flowchart TB
    subgraph UI["app/ui — Qt widgets (main thread)"]
        MW[main_window.py<br/>MainWindow + ChatView]
        DIALOGS[settings / onboarding /<br/>lock / add_peer / rotate]
    end

    subgraph CORE["app/core — state & crypto (appcore.py is the Qt bridge)"]
        AC[appcore.py<br/>AppCore]
        V[vault.py<br/>Vault / Peer / Settings]
        ID[identity.py<br/>Identity / PeerIdentity]
        CR[crypto.py<br/>key derivation, AEAD]
        AR[archive.py<br/>SQLite archive]
    end

    subgraph NET["app/net — asyncio networking (loop thread)"]
        L[listener.py]
        D[dialer.py]
        C[connection.py<br/>PeerConnection]
        DISC[discovery.py<br/>LAN beacons]
    end

    subgraph PROTO["app/protocol — bytes on the wire"]
        H[handshake.py<br/>HELLO / HELLO_ACK]
        CH[channel.py<br/>EncryptedChannel]
        F[frames.py<br/>frame codec]
        M[messages.py<br/>Envelope]
    end

    UI -- "Qt signals / method calls" --> AC
    AC -- "run_coroutine_threadsafe" --> NET
    NET --> PROTO
    AC --> V & ID & AR
    V & ID & AR --> CR
```

Rules that keep the layers honest:

- **`app/core` is state + crypto, not networking.** The one exception is
  `appcore.py`, which is the bridge itself (it imports Qt for signals and
  owns the asyncio loop). Everything else in `app/core` is pure and
  unit-testable without a network. (`addresses.py` opens a UDP socket only
  to detect the LAN IP — no packets are sent.)
- **`app/net` never imports Qt.** It talks to the rest of the app through
  plain callbacks (`on_message`, `on_state`, `on_closed`).
- **`app/ui` never touches the wire.** It only calls `AppCore` methods and
  listens to its signals.

## Component map

### app/core

| File | Role |
| --- | --- |
| `appcore.py` | The bridge. Owns the vault, archive, dialer, listener, discovery. Runs a dedicated asyncio loop on a background thread; the UI talks to it through Qt signals (thread-safe) and coroutine-wrapping helpers (`_run` = `run_coroutine_threadsafe`). All lifecycle (onboard, unlock, connect, send, mirror) goes through here. Archive writes honor the global archive switch and the device-local per-conversation override. |
| `vault.py` | `Vault` = the on-disk identity store (`vault.json`): identity, peers, settings, per-install device ID/signing key, and the trusted-mirror roster. `Settings.chat_archive_enabled` stores device-local per-conversation archive overrides. `create` / `open` / `save`, `export_bundle` / `import_bundle` (full identity + history transfer), `rotate_identity`. A PIN-protected vault derives its key from the PIN (Argon2id → AES-256-GCM); a PIN-less vault stores the key in the file. |
| `identity.py` | `Identity` (long-term X25519 + Ed25519 keypair, alias, fingerprint, signing) and `PeerIdentity` (a peer's public half). Also `parse_card` — turns an Identity Card (text or QR) into a `PeerIdentity`. |
| `crypto.py` | All key material: `derive_vault_key` (PIN → vault key), `derive_session_key` (ECDH + fingerprints + optional PSK → session key), `derive_nonce_prefixes`, `key_check`, plus the raw AEAD primitives (X25519, Ed25519, ChaCha20-Poly1305, AES-256-GCM). |
| `archive.py` | `Archive` — SQLite (`archive/archive.db`), one row per message, each row AES-256-GCM encrypted with the vault key. Every envelope carries a globally unique message id (the "GRID"), so inserts are idempotent (`INSERT OR IGNORE`) — re-deliveries and future syncs can't duplicate. Legacy JSON archives auto-migrate on first open. |
| `paths.py` | Where data lives: `~/.config/handshake/` (or `$HANDSHAKE_HOME` in tests). `vault.json` + `archive/`. |
| `addresses.py` | LAN IP detection and "best address" selection for the Identity Card. |

### app/protocol

| File | Role |
| --- | --- |
| `handshake.py` | The HELLO / HELLO_ACK exchange (PROTOCOL.md §4–5): build/verify signed hellos, reject reasons, and `derive_session` → (session key, key check, two nonce prefixes). Symmetric — works whether A dials B or B dials A. |
| `channel.py` | `EncryptedChannel` — ChaCha20-Poly1305 framing with per-direction monotonic counters (PROTOCOL.md §6). Enforces in-order frames (replay/reorder protection within a session). |
| `frames.py` | Length-prefixed frame codec (`FrameReader`) and the HELLO / HELLO_REJECT wire messages. |
| `messages.py` | `Envelope` — the JSON payload inside an encrypted frame: `type` (text / control / typing), `sender`, `seq`, `ts`, `id` (the GRID), `payload`. Control subtypes: `ping`/`pong`, `connect`/`disconnect`, `keycheck`, `rotate`, `mirror`. |
| `states.py` | The connection state machine: `DISCONNECTED → CONNECTING → HANDSHAKE → CONNECTED → CLOSING → DISCONNECTED`. |

### app/net

| File | Role |
| --- | --- |
| `connection.py` | `PeerConnection` — one TCP connection, full lifecycle. Runs the state machine, the handshake, key confirmation, heartbeats (10 s) and drop detection (30 s). Handles both roles (dialer and listener). This is the only place that reads/writes the socket. |
| `listener.py` | Accepts inbound TCP connections; each becomes a `PeerConnection` in the "listener" role. Resolves the peer's identity via a `peer_lookup` callback during the handshake. |
| `dialer.py` | Outbound connections: `connect(peer)` opens a `PeerConnection` in the "dialer" role. Tracks one connection per peer. |
| `discovery.py` | LAN presence and discovery: UDP beacons carry public identity-card data. Listening can run without announcing; announcements are enabled for manual discovery or opted-in presence. Beacons are not encrypted, and the trusted connection is established separately over TCP with the full handshake. |

### app/ui

| File | Role |
| --- | --- |
| `main_window.py` | `MainWindow` (shell: peer list with live connection/presence indicators, identity page, status bar, sidebar toggle) + `ChatView` (bubbles, date dividers, right-click menu, send box). The only UI file that talks to `AppCore` directly. |
| `settings_dialog.py` | Settings, export/import backup, and separate device-local presence and auto-connect controls; mirror pairing and the trusted-mirror roster are grouped in a dedicated subpage. |
| `onboarding.py` | First-run choice: create an identity with an optional PIN, or mirror a primary using its address and pairing key. |
| `lock_screen.py` / `screen_lock.py` | Unlock dialog at startup; re-lock when the OS screen locks. |
| `add_peer_dialog.py` | Paste/scan an Identity Card, set host/port/PSK. |
| `identity_card_widget.py` | Shows this device's card + QR. |
| `rotate_dialog.py` | Key rotation confirmation. |
| `theme.py` | Styling. |

## Key flows

### Startup (`app/main.py`)

1. `QApplication` + `AppCore.start()` (spawns the asyncio loop thread).
2. No vault → onboarding dialog → `core.onboard(alias, pin)`.
   Vault exists → lock dialog → `core.unlock(pin)`.
3. Creating an identity and unlocking an existing one end in
   `_adopt_vault(vault)`: builds the `Archive`,
   `Dialer`, and `Listener` (bound to the configured port), auto-fills the
   LAN IP, and shows `MainWindow`.
4. On the mirror path, the new device uses a temporary in-memory identity
   to connect; after approval and bundle import, it adopts the imported
   vault and opens the main window without creating a throwaway profile.

### Connecting to a peer

```
UI: core.connect(fp)
  → AppCore._run(dialer.connect(peer))          [loop thread]
    → PeerConnection (dialer role)
      → HELLO (signed, ephemeral X25519) ⇄ HELLO_ACK
      → verify_hello on both sides (PROTOCOL.md §4)
      → derive_session → EncryptedChannel
      → KEYCHECK control message (proves both sides derived the same key)
      → CONNECTED
```

Inbound connections follow the same path through `Listener`; known peers
are resolved by public keys (`AppCore._lookup_peer`). An unknown identity
is accepted for handshake only while a mirror pairing key is configured,
and must prove possession of that key before the primary prompts for
approval. Otherwise it is rejected.

### Sending a message

```
UI: core.send_text(fp, text)
  → Envelope.text(...)
  → AppCore._run(conn.send_envelope(env))       [loop thread]
    → channel.encrypt(json) → frame → socket
  → archive.append(fp, env)                     ← sender archives its own
                                                  message (it never receives
                                                  it back), so resumed chats
                                                  keep the correct sides
```

### Receiving a message

```
socket → frame → channel.decrypt → Envelope
  → PeerConnection._on_message
    → AppCore._on_message(fp, env)              [loop thread]
      → archive.append (if archiving enabled)
      → message_received signal (Qt marshals to UI thread)
        → ChatView.on_message → bubble
```

Control messages are filtered in `PeerConnection` (ping/pong/keycheck are
handled locally); `rotate` and `mirror` are forwarded to `AppCore`
(`mirror` is handled; `rotate` is a stub for future use — key rotation
today is local-only via `AppCore.rotate_keys`).

### First-run mirror pairing

```
Primary: Settings → generate/copy pairing key
  → persist the 160-bit key in vault settings
  → unknown inbound identity can authenticate with this key as the PSK
  → encrypted CTL_MIRROR_REQUEST includes the new installation's device ID
  → UI approval
  → register that device in the trusted-mirror roster
  → send CTL_MIRROR with the full identity bundle
  → clear the one-time pairing key after successful send

New device: first-run onboarding → enter primary address + pairing key
  → create a temporary identity and installation ID in memory
  → dial out and prove the pairing key through the handshake/key check
  → wait for the primary's approval and encrypted bundle
  → prompt for the primary's vault PIN when the bundle is encrypted
  → Vault.import_bundle(..., replace=True)
      (validates/decrypts before changing local data; wrong PIN keeps the
       bundle pending for retry)
  → keep this device's listen port and installation ID, record the
    primary in the trusted-mirror roster, discard the temporary identity,
    and adopt the imported vault
```

The pairing key is not included in the exported/transferred bundle. The
primary must be reachable at the entered address; no relay or NAT traversal
service is implemented. Because both devices share the same identity keys,
they can connect to the same peers. Messages merge as append-only events;
the primary authors versioned snapshots for shared editable state.
Same-identity mirror handshakes require the remote per-install signing key to
match the trusted roster. Event synchronization uses a durable per-device
outbox and acknowledgements; signed primary-authored roster snapshots
propagate revocations. See PLAN.md for the completed conflict rules and
the optional, unscheduled relay expansion.

## Where things connect (the seams)

| Seam | Mechanism |
| --- | --- |
| UI → AppCore | Direct method calls (`send_text`, `connect`, …). Safe: they just submit coroutines to the loop. |
| AppCore → UI | Qt signals (`message_received`, `state_changed`, `error`, `peer_discovered`, `mirror_received`, …). Emitted from the loop thread; Qt marshals them to the UI thread. |
| AppCore → asyncio | `core._run(coro)` = `run_coroutine_threadsafe` + wait. The UI thread blocks briefly; the loop thread does the I/O. |
| net → AppCore | Plain callbacks passed at construction: `on_message`, `on_state`, `on_closed` (wrapped by `Dialer`/`Listener` to add the peer fingerprint). |
| Vault key → everything | The vault key (from the PIN, or stored) is handed to `Archive` (per-message AES-GCM) and used to encrypt/decrypt bundles. It never leaves `app/core`. |
| Session key → channel | Derived per connection in `handshake.derive_session`; lives only in that `EncryptedChannel` instance. |

## Threading model

- **Main thread** — Qt event loop, all widgets.
- **Loop thread** — one asyncio event loop; every socket, the listener,
  the dialer, and discovery run here.
- The two never share mutable state directly: Qt signals cross the
  boundary one way, `run_coroutine_threadsafe` the other.

## Data on disk

```
$HANDSHAKE_HOME/            (default: ~/.config/handshake/)
├── vault.json              identity, peers, settings, primary/device IDs, trusted mirrors
└── archive/
    └── archive.db          SQLite, one encrypted row per message
```

Trusted mirrors receive versioned full snapshots of the primary's peer list
and opted-in shared settings through the encrypted per-device sync outbox.
Listen ports, advertised addresses, and unselected preferences remain local.

When the primary has a mirror pairing key, it is stored with vault settings
and protected by the same vault PIN policy. The one-time key is excluded from
identity bundles.

## Testing notes

- `app/core` tests need no network; `AppCore` tests stub `_connection_for`
  and `_run` (see `tests/test_send_text.py`, `tests/test_mirror.py`).
- `HANDSHAKE_HOME` (set by the `hs_home` fixture) isolates vault/archive
  per test.
- Qt signals need a `QApplication` — the session-scoped `qapp` fixture in
  `tests/conftest.py` provides one; `spin_until` pumps the event loop to
  observe signals emitted from the loop thread.
