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
        AR[archive.py<br/>SQLite archive + sync outbox]
        PT[partition.py<br/>PartitionStore]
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
    AC --> V & ID & AR & PT
    V & ID & AR & PT --> CR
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
| `vault.py` | `Vault` = the on-disk identity store (`vault.json`): identity, peers, settings, per-install device ID/signing key, and the trusted-mirror roster. `Settings` also carries the mirror pairing key, the primary device id, shared-state revision, revoked-mirror tombstones, presence/auto-connect switches, per-conversation archive overrides, and per-conversation Partition settings (enabled, quota, retention). `create` / `open` / `save`, `export_bundle` / `import_bundle` (full identity + history transfer), `rotate_identity`. A PIN-protected vault derives its key from the PIN (Argon2id → AES-256-GCM); a PIN-less vault stores the key in the file. |
| `identity.py` | `Identity` (long-term X25519 + Ed25519 keypair, alias, fingerprint, signing) and `PeerIdentity` (a peer's public half). Also `parse_card` — turns an Identity Card (text or QR) into a `PeerIdentity`. |
| `crypto.py` | All key material: `derive_vault_key` (PIN → vault key), `derive_session_key` (ECDH + fingerprints + optional PSK → session key), `derive_nonce_prefixes`, `key_check`, plus the raw AEAD primitives (X25519, Ed25519, ChaCha20-Poly1305, AES-256-GCM). |
| `archive.py` | `Archive` — SQLite (`archive/archive.db`). Message table: one row per message, each row AES-256-GCM encrypted with the vault key. Every envelope carries a globally unique message id (the "GRID"), so inserts are idempotent (`INSERT OR IGNORE`) — re-deliveries and syncs can't duplicate. Also holds the mirror-sync outbox: `sync_events` (encrypted queued messages), `sync_deliveries` (per-device pending/acknowledged), and `sync_seen` (dedup). Legacy JSON archives auto-migrate on first open. |
| `partition.py` | `PartitionStore` — optional per-conversation file storage under `partitions/`. One directory per peer; each file is written with a small JSON header + an AES-256-GCM-encrypted blob (vault key when a PIN is set). Enforces a per-conversation byte quota and optional age-based retention (expired files are dropped on the next listing). Quota eviction candidates are surfaced to the caller, never silently deleted. |
| `paths.py` | Where data lives: `~/.config/handshake/` (or `$HANDSHAKE_HOME` in tests). `vault.json` + `archive/`. |
| `addresses.py` | LAN IP detection and "best address" selection for the Identity Card. |
| `audio.py` | (Phase 7) `OpusCodec` — encode/decode 20 ms Opus frames (48 kHz mono s16) via PyAV's `av.codec` API, plus a streaming `Resampler` (device rate → 48 kHz and back). No WebRTC; this is the whole codec path. |
| `audio_io.py` | (Phase 7) `Microphone` (capture thread: native-rate input → resample to 48 kHz → 20 ms frames to a callback) and `Speaker` (bounded-queue worker: 48 kHz → device rate → output, drops oldest on overrun). Wraps the **optional** PyAudio backend; `is_available()` is False and everything degrades gracefully without it (`pip install .[calls]`). |
| `video.py` | (Phase 7, video) `Vp8Codec` — encode/decode 320×180 @ 10 fps RGB frames to/from single VP8 packets via PyAV's `av.codec` API (~512 kbps). VP8/libvpx is used because PyAV's binary wheels ship it on every platform (unlike an H.264 decoder); the first packet is a keyframe, so a cold decoder renders immediately. |
| `video_io.py` | (Phase 7, video) `Camera` (capture thread: OpenCV `VideoCapture` at a small fixed size, fps-paced, BGR→RGB, reports "no camera"/read failures to `on_error` instead of crashing) and `VideoSink` (latest remote frame + monotonic seq + frozen flag, for the UI to poll on a timer). Wraps the **optional** OpenCV backend; `is_available()` is False and video degrades gracefully without it (`pip install .[video]`). |
| `screen.py` | (Phase 7, screen share) `ScreenCapture` (capture thread: grabs the local screen via the **optional** `mss` backend — the native screen API — at an fps pace, fits the grab into a bounded streaming size ≤1280×720 aspect-preserving and never upscaling, converts to RGB via Pillow, and feeds raw bytes to `on_frame`). `start()` probes one grab to surface the OS screen-recording prompt on the worker thread and exposes the negotiated `width`/`height` so the VP8 codec can be built to match; a raised grab (display dropped, screen locked) degrades cleanly via `on_error`. Reuses the same `Vp8Codec`/`VideoSink` transport as video. `is_available()` is False and screen sharing degrades gracefully without `mss` (`pip install .[screen]`). |

### app/protocol

| File | Role |
| --- | --- |
| `handshake.py` | The HELLO / HELLO_ACK exchange (PROTOCOL.md §4–5): build/verify signed hellos, reject reasons, and `derive_session` → (session key, key check, two nonce prefixes). Symmetric — works whether A dials B or B dials A. |
| `channel.py` | `EncryptedChannel` — ChaCha20-Poly1305 framing with per-direction monotonic counters (PROTOCOL.md §6). Enforces in-order frames (replay/reorder protection within a session). |
| `frames.py` | Length-prefixed frame codec (`FrameReader`) and the HELLO / HELLO_REJECT wire messages. |
| `messages.py` | `Envelope` — the JSON payload inside an encrypted frame: `type` (`text` / `typing` / `control` / `media` / `sync_state`), `sender`, `seq`, `ts`, `id` (the GRID), `payload`. Control subtypes cover liveness (`ping`/`pong`), lifecycle (`connect`/`disconnect`/`rotate`), mirroring (`mirror`, `mirror_request`, `sync_request`/`sync_event`/`sync_ack`/`sync_done`), direct file transfers (`file_offer`/`accept`/`reject`/`chunk`/`complete`/`error`/`resume`), and Partition listing/retrieval (`partition_*`). Media subtypes carry calls (Phase 7, active): `offer`/`answer` (versioned `profile` + a `types`/`profiles` list/map, not SDP) / `reject` (reason) / `hangup` / `data` (base64 Opus + mute + seq_offset) / `video` (base64 VP8 + seq_offset) plus `screen_share_*` (scaffolded). `media_env_types`/`media_env_profiles` normalise the legacy single-`type` form. |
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
| `main_window.py` | `MainWindow` (shell: peer list with live connection/presence indicators, identity page, status bar, sidebar toggle) + `ChatView` (bubbles, date dividers, right-click menu, send box, transfer button, and the voice/video/screen-share call controls). The **Voice** and **Video** call buttons are live (Phase 7): each is enabled while connected when its backend is present. The call panel (driven by `call_state_changed`) shows Calling…/Cancel, incoming Answer/Reject, and Mute/Hang up; when the call carries video (driven by `call_video_changed`), the panel also shows two preview panes — the peer's video and a local self-view — fed by a 100 ms timer polling the call's sinks. The screen-share button stays visible-while-connected but disabled with a "not available yet" tooltip until it lands. |
| `settings_dialog.py` | General settings (port, address, theme), export/import backup, separate device-local presence and auto-connect controls, and a Mirrors subpage: generate/revoke the pairing key, list trusted mirrors with per-mirror connection and queued-delivery status, and revoke a mirror. |
| `onboarding.py` | First-run choice: create an identity with an optional PIN, or mirror a primary using its address and pairing key. |
| `lock_screen.py` / `screen_lock.py` | Unlock dialog at startup; re-lock when the OS screen locks. |
| `add_peer_dialog.py` | Paste/scan an Identity Card, set host/port/PSK. |
| `identity_card_widget.py` | Shows this device's card + QR. |
| `rotate_dialog.py` | Key rotation confirmation. |
| `chat_settings_dialog.py` | Per-conversation preferences: local archive override and Partition settings (enable, storage limit, retention). Device-local only. |
| `partition_dialog.py` | Per-conversation Partition browser: add/save/delete local files, browse the peer's listed files, retrieve files as recipient-approved transfers. Prompts before quota-driven removals. |
| `transfer_manager_dialog.py` | In-session list of active, paused, and completed direct file transfers. |
| `screen_share_config_dialog.py` | Frame-rate and bitrate-tier choice for the (future) screen-share session. |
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

Control messages are filtered in `PeerConnection`: `ping`/`pong`/`keycheck`
are handled locally; `sync_request`/`sync_event`/`sync_ack`/`sync_done` are
validated against the connection's authenticated device id before
forwarding; and `rotate`, `mirror`, `mirror_request`, the `file_*`
transfer subtypes, and the `partition_*` subtypes are forwarded to
`AppCore` for processing (mirror approval, transfers, Partition listing).
`rotate` is a notification stub for now — key rotation today is local-only
via `AppCore.rotate_keys`. Non-control message types (text, typing,
media) pass through to `AppCore._on_message`, which archives text, routes
control, and surfaces everything to the UI via the `message_received`
signal (the chat view renders only text bubbles today).

### First-run mirror pairing

```
Primary: Settings → generate/copy pairing key
  → persist the 160-bit key in vault settings
  → unknown inbound identity can authenticate with this key as the PSK
  → encrypted CTL_MIRROR_REQUEST carries the new installation's device_id,
    device_public_key, and listen_port (the public key is derived from the
    per-install signing key, not sent raw)
  → AppCore validates the credentials, emits mirror_requested → UI approval
  → register that device in the trusted-mirror roster
  → send CTL_MIRROR with the full identity bundle + device/host/port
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

### Direct file transfer

```
Sender: send_file(fp, path) → file_offer(name, size) → wait
Receiver: approve + choose destination → file_accept
Sender: file_chunk(index, data) … in order (64 KiB chunks, 100 MiB max)
Sender: file_complete(size, sha256)
Receiver: verify digest → atomic move → ack: true
On disconnect: both sides pause; on reconnect the sender re-offers and the
receiver replies file_resume(next_index) so delivery continues from the last
received chunk. Transfers are not archived.
```

### Per-chat Partition

```
Both peers must opt in (chat settings) before any listing crosses the wire.
partition_list_request ⇄ partition_list(enabled, ≤200 metadata entries)
partition_fetch(file_id) → the peer offers that file as a normal
recipient-approved direct transfer; the receiver chooses the destination
and the sender's local copy is unchanged. Local add/save/delete happen
through the Partition browser; quota overruns list the oldest files that
must go and ask for explicit confirmation (default: keep).
```

### Presence & auto-connect

```
Opt-in (device-local): Discovery emits LAN UDP beacons carrying the public
identity card. Receiving an opt-in beacon updates the peer's presence
(presence_changed) without adding anyone. A separate auto-connect option
re-dials recently-seen, already-added peers only.
```

### Voice call (Phase 7)

```
Caller: send_call_offer (non-blocking: schedules _offer_call on the loop)
        -> mic/speaker start on a worker thread (OS permission prompt never
           blocks UI or loop) -> send media "offer", state "calling"
        -> peer "answer" -> "in_call"; 20 ms Opus frames stream both ways
           as media "data" (mic thread encodes; loop thread decodes to the
           speaker queue).
Callee: media "offer" -> _incoming_call (worker-thread setup) -> "offered"
        -> user accepts (send_call_answer -> "in_call") or rejects
        (media "reject" -> "ended").
Either: "hangup" or a dropped connection (drop_call via _on_closed) ->
        "ended"; mic/speaker stop. call_state_changed drives the ChatView
        call panel (Cancel / Answer+Reject / Mute+Hang up).
```

All public `send_call_*` methods are non-blocking: they validate on the
caller thread and schedule via `_submit` (never wait from the loop thread,
so nothing deadlocks). The microphone callback sends via the blocking
`_run` — safe because it runs on the capture thread, never the loop.

### Video call (Phase 7 — signaling + UI done, screen share next)

The video path mirrors the voice path: `Vp8Codec` + `Camera`/`VideoSink`
are the media layer, and signaling rides the same `media` envelopes.
`offer`/`answer` now carry a `types` list + `profiles` map (the legacy
single `type`/`profile` stays as the primary field, so voice-only peers
keep working). The caller offers every media it has backends for; the
callee accepts all offered types and starts each **independently** on a
worker thread — a dead camera drops the video leg but keeps voice, a
missing mic drops voice but keeps video, and only when *nothing* starts
does the callee reject (`no-audio` / `no-video` / `no-media`). The caller
trims to the media the answer lists, stopping the dropped leg on a worker
thread and emitting `call_video_changed` so the UI can hide its preview.
Video packets travel as a `media` `video` action (base64 VP8 +
`seq_offset`); the loop thread decodes into the per-call remote sink and
drops stale frames (`seq_offset` ≤ last delivered). Each call also owns a
**local preview sink** (`lsink`) that the camera callback feeds with raw
frames, so the UI can show a self-view without re-reading the device.
Camera and sink setup/teardown run on worker threads like the mic/speaker
(a `stop()` joins the capture thread), and `Camera.start()` opens the
device synchronously on that worker so the OS permission prompt can't
stall the UI.

**Video UI.** `ChatView` owns two `_VideoPane` widgets (the peer's video,
and a "you" self-view) above the call-panel controls row. A 100 ms
`QTimer` polls `call_video_sink(fp)` / `call_local_video_sink(fp)` and
hands each sink to its pane; the pane repaints only when the sink's seq
(or frozen flag) changes, converts the 320×180 RGB bytes to a scaled
`QPixmap`, and shows a "waiting for video…" placeholder until the first
frame (or "video paused" when frozen). Panes appear when the call carries
video — the self-view from `calling`/`offered` (our camera is already
running), the remote pane from `in_call` — and both hide (timer stops,
panes reset) when `call_video_changed(fp, False)` arrives (call trimmed
to voice, or ended). The **Video call** button is enabled when the OpenCV
backend is present (tooltip explains the missing extra otherwise) and
starts the same offer/answer flow as voice, offering every media this
machine can do.

## Where things connect (the seams)

| Seam | Mechanism |
| --- | --- |
| UI → AppCore | Direct method calls (`send_text`, `connect`, …). Safe: they just submit coroutines to the loop. |
| AppCore → UI | Qt signals: `state_changed`, `message_received`, `connection_lost`, `error`, `peers_changed`, `presence_changed`, `settings_changed`, `peer_discovered`, `discovery_stopped`, `mirror_received`, `mirror_requested`, `file_offer_received`, `file_transfer_updated`, `partition_listing_received`, `call_state_changed`, `call_video_changed`. Emitted from the loop thread; Qt marshals them to the UI thread. |
| AppCore → asyncio | `core._run(coro)` = `run_coroutine_threadsafe` + wait. The UI thread blocks briefly; the loop thread does the I/O. `core._submit(coro)` is the fire-and-forget sibling (never waits) — used by voice calls so the UI/loop never block on call setup; mic/speaker setup additionally runs via `asyncio.to_thread` so the OS permission prompt can't stall anything. |
| net → AppCore | Plain callbacks passed at construction: `on_message`, `on_state`, `on_closed` (wrapped by `Dialer`/`Listener` to add the peer fingerprint). |
| Vault key → everything | The vault key (from the PIN, or stored) is handed to `Archive` (per-message + sync-outbox AES-GCM), to `PartitionStore` (per-file AES-GCM), and used to encrypt/decrypt identity bundles. It never leaves `app/core`. |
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
├── vault.json              identity, peers, ALL settings, primary/device IDs,
│                           pairing key, trusted mirrors
├── archive/
│   └── archive.db          SQLite: messages (one encrypted row each) +
│                           mirror-sync outbox (sync_events, sync_deliveries,
│                           sync_seen)
└── partitions/             optional per-conversation file storage,
                            one directory per peer, encrypted blobs
```

Everything lives in `vault.json` — there is no separate `settings.json`.
When a PIN is set, `vault.json`, every `archive.db` row, and every
partition blob are all AES-256-GCM encrypted with the derived vault key;
without a PIN they are stored in plaintext.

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
