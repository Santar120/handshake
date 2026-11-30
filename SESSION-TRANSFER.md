# Handshake — Session Transfer

> Read this first if you're a fresh AI session picking up this project.
> Last updated: 2026-11-30 (tip `9ec3d53`, pushed; working tree clean,
> local and GitHub in sync). **Phase 7 voice and video calls are both
> complete through the UI** — voice (steps 1–4) and video (steps 5–8: VP8
> codec + camera/display + multi-media negotiation with graceful
> degradation + VP8 frame transport + in-call preview panes with a
> self-view) are all committed and working over the same encrypted
> channel. **Screen share is in progress and PAUSED at its 2nd sub-step:**
> sub-step 1 (the `mss`-based capture layer, `app/core/screen.py`) is
> committed (`34e36af`); sub-steps 2–4 (signaling / frame transport / UI)
> are on hold while the user-selectable media-quality design (1:1
> "meet-in-the-middle" negotiation, group per-leg quality) is being
> refined in `docs/PLAN.md` §Refinements — the quality design changes
> what the signaling must negotiate, so it's being settled first.

## 1. What this project is

**Handshake** — a cross-platform (macOS/Windows/Linux), GUI-only,
**serverless peer-to-peer encrypted chat app** built from a single Python
codebase. Full spec: `handshake-build-prompt.md` in the repo root.

- **Phases 0–6 are COMPLETE**: MVP, SQLite archive, second-device mirror
  (one-time + first-run pairing), continuous mirroring (roster, event sync,
  signed snapshots, revocation), conflict rules, direct file transfers
  (with resume), and per-chat Partitions (quota + retention).
- **Phase 7 (voice/video calls) is IN PROGRESS — voice and video are both
  complete; screen share is paused at sub-step 2.** Media rides the
  existing encrypted channel (Opus audio + VP8 video in `media`
  envelopes). **Voice calls are fully working** — codec, mic/speaker,
  signaling, and the in-call UI are all committed (steps 1–4). **Video
  calls are fully working** (steps 5–8: VP8 codec + camera capture/display
  + multi-media negotiation with graceful degradation + VP8 frame
  transport + in-call preview panes with a local self-view, all
  headless-tested) — a call carries voice, video, or both, and the UI
  shows both video feeds. **Screen share** (the last Phase 7 feature):
  sub-step 1 (capture layer) is committed; sub-steps 2–4 (signaling /
  frame transport / UI) are **on hold** while the user-selectable
  media-quality design is being refined — see §6, `docs/PLAN.md`
  §Refinements, and the commit list below.
- The user is **NOT a crypto expert**. They want plain-language
  explanations, short answers, and **one item at a time**.
- The user prefers small, incremental steps: "don't overthink it, break it
  up into smaller components."
- The user wants the **repo pushed to GitHub** so the public history
  doesn't sit stale — push after committing.
- Repo: https://github.com/Santar120/handshake (public, branch `main`,
  `gh` CLI logged in as Santar120). License: GPL-3.0.

## 2. Environment (critical)

- **macOS**, workspace:
  `/Users/santar/Library/CloudStorage/SynologyDrive-Home/Projects/Handshake-p2p-chat`
  (the folder moved from the old `SynologyDrive-KittyCat` location — update
  any saved paths).
- ⚠️ Workspace is on **Synology Drive sync** — files can flap in/out of the
  git index. **Commit specific files, never `git add -A`.**
- **Python 3.13.18** via Homebrew (`/opt/homebrew/bin/python3.13`). System
  `python3` is 3.9.6 — too old.
- venv at `.venv` in workspace root. **Always use `.venv/bin/python`.**
  `python` is NOT on PATH.
- Declared deps (`pyproject.toml`): PySide6, cryptography, argon2-cffi,
  qrcode, Pillow, and for Phase 7 media **`av>=19` + `numpy>=1.26`**
  (Opus audio *and* VP8 video encode/decode; both ship binary wheels for
  macOS/Windows/Linux — libvpx is present on every platform, which is why
  we use VP8, not H.264). Three **optional extras**: `pip install .[calls]`
  (PyAudio — needs the PortAudio C library on macOS/Linux; Windows wheels
  bundle it), `pip install .[video]` (opencv-python — binary wheels, no
  C library), and `pip install .[screen]` (mss — pure-Python wrapper over
  the native screen-capture API, no C library). Installed in the venv:
  PySide6 6.12.0, cryptography 50.0.2, argon2-cffi 25.1.0, qrcode 8.2,
  Pillow 13.0.0, pytest 9.2.0, shiboken6 6.12.0, av 19.0.2, numpy 2.5.5,
  pyaudio 0.2.14, opencv-python 5.1.0.95, mss 10.2.0.
- **Also installed but NOT declared** (left over from the abandoned WebRTC
  attempt, deliberately unused): aiortc 1.17.0, pylibsrtp 1.1.0. We decided
  NOT to use aiortc — the audio path is ours, not a media stack.
- Tests: **32 files, 256 tests, ALL GREEN** (verified 2026-11-30). Run:
  `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ -q`

### Audio library gotchas (learned 2026-11-29, for Phase 7)

- **pyaudio 0.2.14 imports as lowercase `pyaudio`** (not `PyAudio`), and
  the helpers are module-level: `pyaudio.get_portaudio_version_text()`,
  `pa = pyaudio.PyAudio()`; `pa.open(...)` returns a `Stream`. The classic
  `import PyAudio` fails. This venv's copy lives in a lowercase
  `site-packages/pyaudio/` dir.
- **av 19 has a NEW codec API.** The old
  `av.CodecContext("opus", "w")` raises `RuntimeError`. Use:
  ```python
  enc = av.codec.Codec("opus", "w").create("audio")
  enc.sample_rate = 48000; enc.layout = "mono"; enc.format = "s16"
  enc.open()
  packets = list(enc.encode(frame))        # flush: enc.encode(None)
  raw = bytes(memoryview(p))               # Packet has NO to_bytes()
  dec = av.codec.Codec("opus", "r").create("audio")  # + open()
  for f in dec.decode(av.packet.Packet(raw)): ...
  ```
  Decoder output is **`fltp` (float32)** — scale by 32767 to get s16.
  Opus frames are 960 samples (20 ms @ 48 kHz); a single isolated frame
  decodes with visible startup error (codec warm-up), a continuous stream
  decodes faithfully. `av.time_base` is an int in v19, not a class.

### Video library gotchas (learned 2026-11-29, for Phase 7 video)

- **VP8 (`libvpx`) is present on every PyAV wheel** (macOS/Windows/Linux),
  but an **H.264 *decoder* is not** on this machine (encoder only) — so we
  encode/decode video in VP8, not H.264. libvpx is low-latency, which suits
  a live 1:1 call.
- **av 19 video encode/decode:**
  ```python
  enc = av.codec.Codec("libvpx", "w").create("video")
  enc.width=320; enc.height=180; enc.pix_fmt="yuv420p"; enc.bit_rate=512_000
  enc.open()
  f = av.VideoFrame.from_ndarray(rgb, format="rgb24").reformat("yuv420p")
  f.pts = n
  pkts = list(enc.encode(f))            # VP8: exactly ONE packet per frame
  raw = bytes(pkts[0])
  dec = av.codec.Codec("libvpx", "r").create("video"); dec.open()
  for fr in dec.decode(av.packet.Packet(raw)):
      fr = fr.reformat("rgb24"); rgb = fr.to_ndarray("rgb24")
  ```
- **`VideoFrame.update_from_ndarray` is GONE in av 19** — build frames with
  `from_ndarray(...)` + `.reformat(...)`, read them back with `.to_ndarray`.
- **libvpx encoder: never `encode(None)` more than once.** The first
  `encode(None)` flushes and *permanently ends* the encoder; a second call
  (or any later frame) raises `EOFError`. So `Vp8Codec.flush()` is
  idempotent (guarded by a flag), and `encode_frame` never falls back to
  `encode(None)` (VP8 yields one packet per frame anyway).
- **The first encoded frame is a keyframe** and a *fresh/cold* decoder
  renders it immediately — no warm-up frames needed at call start.
- VP8 has a **small, bounded decode delay** (0–2 frames); the receiver
  renders whatever the sink last held, so the delay is imperceptible at
  10 fps.

### Call-signaling + video-UI gotchas (learned 2026-11-30, for Phase 7 video)

- **`_submit` (fire-and-forget) used to swallow coroutine exceptions
  silently** — a `NameError`/`AttributeError` inside `_start_call`
  vanished and calls just "didn't start". `_submit` now attaches a
  done-callback that logs any exception. When *debugging* signaling,
  prefer `fut = asyncio.run_coroutine_threadsafe(b._incoming_call(fp, env),
  b._loop); fut.result(timeout=15)` to surface it immediately.
- **Negotiation degrades per media type, not all-or-nothing.** The callee
  accepts every offered type and starts each independently (camera death
  must not kill a working voice leg); only a fully failed start rejects,
  with a reason derived from what's missing (`no-audio`/`no-video`/
  `no-media`; `busy` if a call is already active). The caller then trims
  to the answer's `types` and tears down dropped legs **on worker
  threads** (mic/camera `stop()` joins a thread — never on the loop/UI
  thread).
- **`Camera.start()` is synchronous** (opens the device on the calling/
  worker thread and returns `bool`) — the OS camera-permission prompt can
  block, so it's always called from a worker thread. `_run` must keep the
  `self._cap` claim; release happens only via the atomic `_release()`.
- **Wire format is dual-form for backward compat:** offer/answer carry the
  legacy single `type`/`profile` (primary = voice if present, else first)
  **plus** `types`/`profiles`; `media_env_types()` normalizes a legacy
  envelope (no `types` key) to `[type]`. A hand-crafted legacy envelope in
  tests must carry the *correct* `sender` or the receiver's mismatch
  guard drops it.
- **Testing transient call states races**: with fast fakes the whole
  offer→reject cycle completes in ms, so `_wait(state == "calling")` can
  miss the state. Gate on monotonic signals instead (e.g. the reject
  envelope appearing in the fake conn's `sent` list), then assert.

Video-UI specific (step 8):

- **PySide6 type quirks:** `QImage.scaled()` returns a `QImage`, but
  `QLabel.setPixmap()` needs a `QPixmap` — wrap with
  `QPixmap.fromImage(...)`. And a `QLabel` with no pixmap returns a *null*
  `QPixmap` object, **not** `None` — assert `.isNull()`, not `is None`.
  `img.scaled(w, h, int, int)` with raw ints also fails; pass the
  `Qt.AspectRatioMode`/`Qt.TransformationMode` enum values (or a `QSize`).
- **Don't name a widget method `update()`** — it shadows `QWidget.update`
  (the repaint primitive) and breaks rendering. The pane's sink-poll
  method is `refresh(sink)`.
- **The video pane reads the codec's fixed frame size**
  (`VIDEO_WIDTH`×`VIDEO_HEIGHT` from `app.core.video`) to validate the
  byte length before building a `QImage`; `av`/`numpy` are hard deps so
  that import is safe in the UI.
- **`call_video_changed` is emitted for both on and off** — `True` when the
  video leg starts (caller in `_offer_call`, callee in `_incoming_call`)
  and `False` on trim/end. The UI's pane visibility keys off `_video_on`
  plus the call state, so a missing `True` emit leaves the panes hidden
  even in a live video call.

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
  - `app/core/` — `vault.py` (Peer/Settings/Vault/TrustedMirror),
    `appcore.py` (AppCore bridge), `identity.py` (Identity/PeerIdentity,
    card render/parse), `addresses.py` (LAN/public IP detection,
    `best_address`), `crypto.py`, `archive.py` (SQLite archive + mirror
    sync outbox tables), `partition.py` (PartitionStore: per-conversation
    encrypted file storage with quota + retention), `paths.py`
  - `app/net/` — `listener.py` (inbound), `dialer.py` (outbound,
    `connect_mirror` for first-run pairing), `connection.py`
    (PeerConnection, handshake both roles), `discovery.py` (opt-in,
    time-limited LAN UDP beacons)
  - `app/protocol/` — `frames.py`, `channel.py` (EncryptedChannel),
    `handshake.py`, `messages.py` (all subtypes incl. media scaffold),
    `states.py`
  - `app/ui/` — `main_window.py` (MainWindow + ChatView),
    `add_peer_dialog.py`, `settings_dialog.py` (incl. Mirrors subpage),
    `identity_card_widget.py`, `lock_screen.py`, `screen_lock.py`
    (re-lock on OS screen lock), `onboarding.py` (create identity OR mirror
    a primary), `rotate_dialog.py`, `chat_settings_dialog.py` (per-chat
    archive + partition settings), `partition_dialog.py` (file browser),
    `transfer_manager_dialog.py`, `screen_share_config_dialog.py`,
    `theme.py`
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
- **`Settings`** (vault.py): `listen_port, archive_enabled, theme,
  public_ip, lan_ip, custom_url, mirror_pairing_key, device_id,
  device_signing_key, trusted_mirrors, primary_device_id, shared_settings,
  shared_state_version, revoked_mirror_ids, presence_enabled,
  auto_connect_enabled, chat_archive_enabled (per-chat overrides),
  chat_partition_settings (per-chat enabled/quota/retention)`.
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
  `peers_changed()`, `presence_changed(str)`, `settings_changed()`,
  `peer_discovered(str,str,str,int,str)`, `discovery_stopped()`,
  `mirror_received(str)`, `mirror_requested(str)`,
  `file_offer_received(str,object)`, `file_transfer_updated(str,str,str)`,
  `partition_listing_received(str,object)`, `call_state_changed(str,str)`
  (Phase 7: peer fp + one of calling/offered/in_call/ended), and
  `call_video_changed(str,bool)` (peer fp + whether that call's video leg
  is currently on — emitted on start/trim/end so the UI can show/hide the
  preview panes). Call methods (all **non-blocking** — they schedule on the
  loop via `_submit`, never wait, so the UI/loop never deadlock; mic/speaker/
  camera setup runs on worker threads via `asyncio.to_thread` so the OS
  permission prompt can't freeze anything): `send_call_offer/answer/reject/
  hangup` (return bool "accepted"), `set_call_mute`, `drop_call` (auto-called
  on `_on_closed`), plus read-only `voice_available()`, `video_available()`,
  `call_state(fp)`, `call_muted(fp)`, `call_media(fp)` (the list of media
  types the call is carrying), `call_video_on(fp)`, `call_video_sink(fp)`
  (the remote `VideoSink` for the UI to poll on a timer), and
  `call_local_video_sink(fp)` (the local self-view `VideoSink` the camera
  callback feeds directly with raw frames).
  Incoming `media` envelopes are routed by `_handle_media` and **not**
  re-emitted on `message_received`. Methods: `start/stop`,
  `onboard/unlock/verify_pin`, `add_peer(card_text, host, port, psk)`,
  `remove_peer(fp_display)`, `connect/disconnect/is_connected(fp_display)`,
  `send_text` (returns the envelope for local echo; archives the sender's
  own message), `load_history`, `settings/update_settings` (restarts
  listener if port changed), `advertised_address()`,
  `identity_card()/identity_qr_png()/export_card_json()`,
  `export_bundle(path)/import_bundle(path, pin)`,
  `start_discovery(duration)/stop_discovery()`, `rotate_keys()`, the
  mirror flow (`mirror_to(fp)`, `pending_mirror()`, `accept_mirror(pin)`,
  `reject_mirror()`, `approve_mirror(fp)`, `reject_mirror_request(fp)`,
  `mirror_sync_status()`, first-run `start_mirror_setup/connect_mirror/
  cancel_mirror_setup`, and `connect_mirror(host, port, pairing_key)` for
  the new device), file transfers (`send_file`, `accept_file`,
  `reject_file`, `cancel_file_transfer` — resume is handled inside
  `_handle_file_control` via `file_resume`/`next_index`), and Partitions
  (`add/read/remove_partition_file`, `request_partition_listing`,
  `request_partition_file`, `set_chat_partition_settings`).
- **Mirror management in Settings**: the pairing key is
  `generate_mirror_key()` (a module-level function in vault.py —
  `MIRROR-` + 8 base32 groups) written through
  `update_settings(mirror_pairing_key=…)`; the trusted-mirror roster and
  revocation are edited by mutating `settings.trusted_mirrors` /
  `revoked_mirror_ids` in the Mirrors subpage (only the primary may manage
  them) — revocation records a tombstone and the primary propagates a
  signed roster snapshot. First-run mirror onboarding uses the temporary
  identity path in `onboarding.py` + `AppCore.connect_mirror`.
- **`Listener`**: inbound; unknown peers → `REJ_UNKNOWN_PEER` via
  `peer_lookup(x25519_pub, ed25519_pub)`.
- **`PeerConnection`**: `run()` = recv_loop → handshake (dialer or listener
  role) → CONNECTED → `CTL_CONNECT` (+ `CTL_MIRROR_REQUEST` if this is a
  first-run mirror dial; + `CTL_SYNC_REQUEST` if the remote device id is
  known, i.e. a trusted mirror) → read_loop + heartbeat_loop.
  Constants: `HEARTBEAT_INTERVAL=10.0, KEEPALIVE_TIMEOUT=30.0,
  DIAL_TIMEOUT=10.0, HANDSHAKE_TIMEOUT=15.0`. `_send_control`
  auto-enriches `mirror_request` with `device_id`, `device_public_key`
  (derived from the per-install signing key) and `listen_port`.
  Control dispatch: ping/pong/keycheck handled locally; `sync_*` validated
  against the authenticated device id; `rotate`, `mirror`,
  `mirror_request`, `file_*`, `partition_*` forwarded to AppCore
  (`rotate` is a stub — rotation is local-only today).
- **`MainWindow`**: sidebar (My identity card, Peers `QListWidget` with
  `UserRole`=fingerprint_display, Add peer / Rotate keys / Settings
  buttons, minimize/expand toggle), `QStackedWidget` (identity page +
  ChatView), status bar. Right-click peer → Properties (fingerprint) /
  Remove peer. Right-click message → Details / Copy.
- **`ChatView`**: iPhone-style bubbles — mine right, theirs left, text
  only (no in-bubble name/time), date dividers, correct sides restored on
  resume (sender archives its own messages). Chat header shows the peer's
  name only (no fingerprint), a connected/disconnected pill, a single
  Connect or Disconnect button (whichever applies), and the Voice /
  Video / Screen-share call buttons (visible only while connected).
  **Voice is live**: the button starts a call (disabled with an explanatory
  tooltip when the PyAudio backend is absent) and, during a call, a call
  panel takes over showing Calling…/Cancel, incoming Answer/Reject, or
  Mute/Hang up — all driven by `AppCore`'s `call_state_changed`. The
  video/screen-share buttons are still disabled with a "not available yet"
  tooltip until their transports land. A file button opens the transfer
  picker; sent file offers and transfer status surface via the transfer
  manager. Right-click a bubble → Copy message / Copy time / Details…
  (sender, full time, type, sequence, message ID, sender fingerprint).
- **`AddPeerDialog`**: `card_edit`, `host_edit`, `port_edit`, `psk_edit`;
  `_validate_card()` pre-fills host/port from the parsed card (user can
  override); `peer_fields()` → `(card_text, host, port, psk)`.
- **`SettingsDialog`**: general settings (port, address, theme, global
  archive switch), separate presence + auto-connect toggles, export/import
  backup bundle, and a **Mirrors** subpage (generate/revoke the pairing
  key, trusted-mirror list with per-mirror connection + queued-delivery
  status, revoke a mirror).

## 5. Git history (newest first — top ~16; full log in git)

```
9ec3d53 Record media-quality design discussion; pause screen-share signaling
70875d6 Plan: record user-selectable media quality refinement (simple/advanced)
34e36af Add the screen capture layer for screen sharing (Phase 7, screen step 1)
3f1f0f0 Plan friend-group relays: shared presence + auto relay discovery
83eaf7f Plan group calls (multi-party voice/video) on the back burner
b158a64 Add the video call UI: preview panes, self-view, and Video button (Phase 7, step 8)
2fac631 Add video call signaling: multi-media negotiation, degradation, frame transport (Phase 7, step 7)
8c826de Add VP8 video codec + camera capture layer for video calls (Phase 7, steps 5-6)
173b68f Wire the in-call UI and make call signaling thread-safe (Phase 7, step 4)
26ab847 Refresh docs for Phase 7 voice progress (codec, I/O, signaling done)
a015b49 Add voice-call signaling over the encrypted channel (Phase 7, step 3)
5cbb6f4 Add microphone capture and speaker playback for voice calls (Phase 7, step 2)
7f273d3 Add Opus audio codec for voice calls (Phase 7, step 1)
6f60337 Refresh documentation to match completed Phases 0-6
b1ead91 Add screen share configuration with frame rate and bitrate controls
95b4d42 Add video call message infrastructure
... (older: partition, file transfers, settings polish, identity/UI polish,
     LAN presence, mirror sync, second-device mirror, SQLite archive, MVP)
```

`main` is pushed to `origin` and local/remote are in sync (as of
2026-11-30). **Push after committing** so the public repo doesn't sit
stale.

## 6. PENDING WORK — next up (see docs/PLAN.md for the full roadmap)

**Phases 0–6 are DONE.** The remaining top item is:

1. **Phase 7 — Voice and video calls.** Decided approach: media rides the
   **existing encrypted channel** — Opus audio (20 ms frames @ 48 kHz
   mono) sent as `media` envelopes. **No WebRTC/DTLS/ICE, no extra ports** —
   the session key from the normal handshake stays the only key, so all
   media is end-to-end encrypted like text. An earlier attempt to wire in
   WebRTC/aiortc was **abandoned** (broke the build; a broken copy is
   preserved in a local `git stash`, not in history) because it would have
   introduced a second, non-locked crypto path.

   **Done (committed) — voice is fully working:** (a) `app/core/audio.py`
   — Opus codec + streaming resampler; (b) `app/core/audio_io.py` —
   microphone capture + speaker playback (PyAudio, an optional `.[calls]`
   extra); (c) **call signaling** in `AppCore` — `media_offer`/
   `media_answer`/`media_reject`/`hangup`/`data` ride the channel through a
   4-state machine (calling/offered/in_call/ended) with a
   `call_state_changed` signal, verified headless (a 440 Hz tone round-
   trips caller→callee at ~0.99 correlation); (d) **in-call UI** — the
   Voice call button + a call panel (Calling…/Cancel, Answer/Reject,
   Mute/Hang up) driven by `call_state_changed`. Threading note: all
   `send_call_*` are non-blocking (`_submit`, never wait from the loop — a
   blocking `.result()` from the loop thread deadlocks it, which an earlier
   draft had), and mic/speaker setup runs via `asyncio.to_thread` so the OS
   microphone-permission prompt (the "explicit permission"; macOS has no
   pre-check API) never freezes the window or the loop. The `media_offer`/
   `answer` `sdp` field was replaced by `action`+`profile`. See
   `app/protocol/messages.py`, `app/core/appcore.py`, `app/ui/main_window.py`,
   and PROTOCOL.md §"Media messages".

   **Done (committed) — video foundations:** (e) `app/core/video.py` —
   `Vp8Codec` (VP8 at 320×180 @ 10 fps, ~512 kbps, one packet per frame,
   first packet a keyframe; encode/decode + base64 wire helpers) and
   (f) `app/core/video_io.py` — `Camera` (OpenCV `VideoCapture` capture
   thread, fps-paced, BGR→RGB, reports "no camera"/read failure instead of
   crashing) + `VideoSink` (latest remote frame, monotonic seq, frozen
   flag). Both are headless-tested against fakes; OpenCV is an optional
   `.[video]` extra (binary wheels, no C library) and degrades to "video
   unavailable" when absent.

   **Done (committed) — video signaling + frame transport (step 7):**
   offer/answer carry a `types` list + `profiles` map alongside the legacy
   single `type`/`profile` (primary field — so voice-only peers keep
   working; `media_env_types`/`media_env_profiles` normalize both forms).
   The caller offers every media it has backends for; the callee starts
   each offered type **independently** and degrades gracefully (dead
   camera → voice-only call, missing mic → video-only call; only a fully
   failed start rejects, with reason `no-audio`/`no-video`/`no-media`).
   The caller trims to the answer's `types` (stopping dropped legs on
   worker threads, emitting `call_video_changed`). Video packets ride a
   new `media` `video` action (base64 VP8 + per-call `seq_offset`; stale
   frames dropped). New accessors: `video_available()`, `call_media(fp)`,
   `call_video_on(fp)`, `call_video_sink(fp)`. `Camera.start()` became
   synchronous (opens on the calling worker thread, returns bool).
   Verified headless: voice+video both ways, every degradation path,
   legacy voice-only peer, stale-frame drops (7 tests in
   `tests/test_video_call.py`; suite at 234).

   **Done (committed) — video UI (step 8):** each call dict gains a local
   preview sink (`lsink`) the camera callback feeds with raw frames, and a
   new `call_local_video_sink(fp)` accessor sits beside
   `call_video_sink(fp)`. `ChatView` now has two `_VideoPane` widgets
   (the peer's video + a "you" self-view) above the call-panel controls; a
   100 ms `QTimer` polls the call's sinks and each pane repaints only when
   the sink's seq or frozen flag changes (a `QImage` from the 320×180 RGB
   bytes, scaled to a `QPixmap`; "waiting for video…" until the first
   frame, "video paused" when frozen). Panes appear when the call carries
   video — self-view from `calling`/`offered`, remote from `in_call` — and
   both hide (timer stops, panes reset) on `call_video_changed(fp, False)`
   (trimmed to voice or ended). `AppCore` now also emits
   `call_video_changed(fp, True)` when the video leg starts (offer/incoming),
   and `MainWindow` wires that signal to the ChatView. The **Video call**
   button is enabled when OpenCV is present (install-hint tooltip otherwise)
   and starts the same offer/answer flow as voice. Theme styles for
   `#video_pane`/`#video_caption` added. Verified headless, including a
   red-frame render check of the pane pixmap (9 tests in
   `tests/test_chat_view.py`; suite at 243).

   **Remaining (paused by user decision, 2026-11-30):** **screen share**
   over the same media path. Sub-step 1 is **committed** (`34e36af`):
   `app/core/screen.py` — an `mss`-based `ScreenCapture` thread (grab →
   fit ≤1280×720 aspect-preserving via Pillow → RGB bytes to a callback,
   probe grab at start, clean degrade via `on_error`), the new optional
   `.[screen]` extra (`mss`, pure-Python, no C library), and 13 tests
   (suite 32 files / 256 tests). Sub-steps 2–4 (signaling / frame
   transport / UI) are **on hold**: the user wants to settle the
   user-selectable media-quality design first — a simple Low/Medium/High
   (High = HD default) view + an advanced view, and 1:1 calls/shares
   negotiate a "meet-in-the-middle" quality (sender's willing quality ∩
   receiver's capability ∩ both directions' bandwidth; the sender encodes
   once at the agreed quality, no transcoding). In groups, each receiver
   leg keeps its own negotiated quality (per-leg encode on the mesh —
   don't penalise the whole group for one weak receiver). Full design in
   `docs/PLAN.md` §"Refinements". **When resuming:** re-read that section;
   the quality tiers must ride the offer/answer `profiles` (that's what
   sub-step 2's signaling negotiates), and the scaffolded
   `ScreenShareConfigDialog` should be reshaped into the simple/advanced
   control.
2. **Phase 5/6 leftovers** (small, recorded in PLAN.md): one-time
   handling/retention choices in Direct mode; in-eviction prompt options
   (raise cap / preserve files) for Partitions.
3. **Refinements** (unscheduled, in PLAN.md §Refinements): user-selectable
   media quality (simple Low/Medium/High + advanced view; 1:1
   meet-in-the-middle negotiation; group per-leg quality).
4. **Back burner** (unscheduled): group calls (multi-party voice/video —
   group keys over 1:1 channels, mesh voice / star mix-down video,
   per-leg quality), relay system (+ friend-group relays refinement:
   shared presence, auto relay discovery), passive check/listen, per-chat
   settings expansion, friend-of-friend forwarding.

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

- If this environment has a repo memory file (e.g.
  `/memories/repo/handshake.md`), keep it in sync when work completes.
  **This `SESSION-TRANSFER.md` is the canonical handoff** — update it at
  the end of every work session: header (date / commit / push state),
  environment, git history top, and pending work.
