# Handshake — Roadmap & Back-Burner

Decisions are locked in with the user; items are ordered by priority.
Build incrementally: finish the top item, then move down.

## Phase 1 — SQLite archive (DONE)

- [x] Chat archive moved from per-peer JSON files to `archive/archive.db`
      (SQLite, one row per message, per-message AES-256-GCM with the
      vault key). See PROTOCOL.md §11.
- [x] Every envelope now carries a globally unique message id
      (`id`, 128 random bits, base64url) — the "GRID". Archive inserts
      are idempotent (`INSERT OR IGNORE`), so re-deliveries and future
      syncs can't create duplicates.
- [x] Legacy JSON archives auto-migrate on first open.

## UI polish (DONE)

- [x] Chat bubbles: removed the in-bubble name + time header so
      messages read like a normal chat (iPhone-style). Date dividers
      stay; left/right alignment stays.
- [x] Chat header: shows only the peer's name (fingerprint removed).
- [x] Connect/Disconnect: only the relevant button is shown
      (Connect when disconnected, Disconnect when connected).
- [x] Fingerprint moved to a right-click → "Properties…" popup on a
      peer (also still in a message's Details).
- [x] Sidebar: minimize/expand toggle (collapses to a thin strip).
- [x] Make identity labels and Settings controls transparent, and align
      hamburger/account icon sizing in both sidebar states.
- [x] Add per-chat Settings… to the peer context menu with a device-local
      archive override; disabling it preserves existing history.
- [x] Show disabled voice/video call controls only while connected, clearly
      indicating that calling is not available until media transport exists.

## Phase 2 — Add a second device (export/import over the encrypted channel)

Goal: user sets up a second personal device (e.g. a second laptop).
It becomes a full mirror of the first — same identity, same chats.

- [x] One-time mirror over the encrypted channel (commit 15f229d):
      Settings → "Add a second device…" sends the full bundle
      (keys, peers, settings, history) as a `CTL_MIRROR` control
      message; the receiver confirms (source PIN if protected) and
      becomes a full copy.
- [x] `Vault.import_bundle(replace=True)` validates/decrypts before
      touching the existing vault (wrong PIN never destroys data).

### Phase 2b — First-run "mirror a primary" flow (DONE)

The current flow is backwards: the new device must create a throwaway
identity, add the primary as a peer, and connect *before* it can be
mirrored. Replace that with a first-run flow (decided with user,
2026-11-21):

- [x] **Pairing key**: Settings on the primary generates a random
      160-bit key, shown as eight four-character base32 groups after
      `MIRROR-`. It is used as the handshake PSK and is never sent over
      the connection. The user can copy or revoke it.
- [x] **New device, first-run screen** (before any identity exists):
      "Look up a primary device to mirror" → enter the primary's
      address + the pairing key → the new device generates a
      temporary identity internally (invisible to the user) just to
      establish the encrypted channel, then dials OUT to the primary.
      The primary must be reachable at that address (on the same LAN,
      or through an available public route/port forward); a relay is
      not implemented.
- [x] **Primary side**: a key-authenticated request prompts the user
      before the bundle is sent. On acceptance, the bundle transfers
      over the encrypted channel; the receiving device gets the
      primary's identity, peers and history, and retains its own
      listening port. The temporary identity is discarded. The
      pairing key is cleared after the send and is not included in the
      transferred bundle.
- [x] **Export stays as the secondary backup path**: full bundle
      export/import remains available for offline transfer; users can
      discard an imported identity and create a fresh one.

## Phase 3 — Continuous mirroring

- [x] Give each installation a stable device ID distinct from the shared
      chat identity. A mirror import keeps the receiving installation's
      ID instead of copying the primary's.
- [x] Store trusted mirror IDs in the vault. The initial approval adds
      the new device on the primary and records the primary on the receiver.
- [x] Add a mirror-management subpage in Settings for pairing-key
      setup, listing trusted mirrors, and removing a mirror from the
      local roster.
- [x] Allow encrypted connections between two copies with the same
      identity by assigning nonce directions using dialer/listener
      roles when their fingerprints match.
- [x] Authenticate same-identity mirror handshakes with distinct
      per-install Ed25519 keys and the local trusted-mirror roster.
- [x] Enforce the trusted roster for mirror handshakes and message-sync
      events. Local revocation removes queued deliveries and disconnects
      the device.
- [x] **Event-driven message sync**: queue a message event only when a
      message is added, persist it in the encrypted per-device outbox,
      retry on mirror activity/startup, and remove it after that mirror
      acknowledges durable receipt. Sync sessions exchange pending
      message events and acknowledgements without periodic polling.
- [x] Sync primary-device peer additions/removals and explicitly selected
      shared settings. The archive preference is currently selectable;
      listen ports, addresses, and other device-local settings stay local.
- [x] The primary device is the authority for shared editable state.
      Complete snapshots carry a monotonically increasing revision, so
      newer primary state supersedes stale snapshots; messages remain
      append-only and deduplicated by message ID.
- [x] Propagate mirror revocations with primary-signed roster snapshots.
      Mirrors verify the Ed25519 signature, drop queued deliveries, and
      close active connections for removed devices. Re-pairing clears that
      device's revocation tombstone; an offline revoked device cannot be
      forced to erase its data or identity keys.
- [x] Add per-mirror connection status and queued-delivery counts to the
      mirror-management subpage. Pending counts decrease as each mirror
      acknowledges durable receipt. Keep offline export/import under Backup
      or Restore.
- [x] **Presence and auto-connect**: advertise availability on the LAN
      only when enabled; auto-connect only to already-added peers when
      the separate auto-connect option is enabled. Show connected
      (green), recently seen but disconnected (red), and not recently
      seen (gray). Keep manual connect/disconnect available. Presence and
      auto-connect are separate, device-local settings; manual discovery
      remains available and does not add peers without confirmation.

## Phase 4 — Conflict rules

- [x] Document and enforce: append-only messages merge cleanly;
      shared editable state is primary-authored and revision-ordered.

## Phase 5 — Direct file transfers

- [x] Direct transfer is the default: send a file offer and require recipient
      acceptance before transfer. No persistent shared archive by default.
- [ ] Add one-time handling and explicit recipient-local retention choices
      within Direct mode.
- [x] Use the existing encrypted peer channel, bounded ordered chunks, size
      and SHA-256 verification, completion acknowledgement, and surfaced
      transfer status/errors.
- [x] Interrupted transfers pause when the connection drops; on reconnect
      the sender re-offers and the receiver replies with `file_resume`
      (last received chunk index) so delivery continues from there instead
      of restarting from byte zero (zero only when nothing was received).
- [x] Add an in-session transfer manager for active/recent statuses.
- [x] Resume partial chunks (`file_resume` carries `next_index`).

## Phase 6 — Optional per-chat Partition storage

- [x] Add a local storage engine with opaque per-peer directories, vault-key
      encryption when enabled, integrity checks, configurable retention, and
      explicit quota-eviction candidates; peer protocol integration remains.
- [x] Persist a device-local opt-in, quota, and retention choice per chat.
      Add a local Partition browser for adding, saving, and deleting files,
      with a confirmation before quota-driven removal.
- [x] Require both device-local opt-ins before exchanging Partition file-list
      metadata; the peer protocol does not send file contents yet.
- [x] Let users choose the files they add locally and selectively retrieve
      listed files via recipient-approved Direct transfer.
- [ ] Optional automatic retrieval and offline availability remain.
- [x] Add a local Partition browser and remote metadata browsing. Remote file
      retrieval uses a user-selected destination.
- [x] Give each person an adjustable per-chat storage cap and independent
      retention (forever or custom). Treat capacity and age-based retention
      separately. (Chat settings: storage limit 1–1024 GiB + retention
      forever/30/90/custom days; both device-local, applied per conversation.)
- [x] Before quota eviction, show affected older files and let the owner
      explicitly approve a remove-oldest policy. Never silently delete.
      (Adding a file that would exceed the cap lists the oldest files that
      must go and asks "Remove them and continue?" — default No.)
- [ ] Offer in that same prompt the options to increase the cap or
      preserve specific files instead of removing them (today it is
      approve / cancel only).
- [x] Keep local deletion separate from a request to delete another person's
      copy; each person controls their own partition and retention.
      (Deletion in the Partition browser is local-only; there is no wire
      message that deletes a peer's copy, and retrieving a file leaves the
      sender's Partition copy untouched.)

## Phase 7 — Voice and video calls

**Decided approach (2026-11-29): media rides the existing encrypted
channel.** Voice is captured locally, encoded to Opus (20 ms frames at
48 kHz mono), and sent as `media` envelopes over the already-encrypted
peer connection. Signaling reuses the scaffolded `media_offer` /
`media_answer` / `media_reject` wire messages. No WebRTC, no DTLS, no ICE,
no extra ports — the session key established by the normal handshake
stays the only key, so every media byte is end-to-end encrypted exactly
like text. Trade-off: media rides the TCP connection, so latency is a bit
higher than an ideal UDP path — acceptable for 1:1 chat calls, and it
keeps the locked crypto stack intact. (An earlier attempt to pull in
WebRTC/aiortc was abandoned for this reason; the attempt is preserved in
a local git stash, not in the history.)

- [x] **Audio layer**: `app/core/audio.py` (Opus codec + streaming
      resampler) and `app/core/audio_io.py` (microphone capture → 20 ms
      frames; playback with drop-oldest overflow), each with headless unit
      tests using a fake PortAudio. PyAudio is an optional extra
      (`pip install .[calls]`); without it the app degrades to "calls
      unavailable".
- [x] **Voice call signaling** (the non-UI half of the lifecycle):
      `media_offer` / `media_answer` / `media_reject` / `hangup` / `data`
      ride the encrypted channel; `AppCore` runs a 4-state call machine
      (calling/offered/in_call/ended), routes media envelopes, and streams
      20 ms Opus frames both ways. Verified headless: a 440 Hz tone round-
      trips caller→callee→caller with 0.99 correlation (no WebRTC). The
      `media_offer`/`answer` `sdp` field is replaced by an explicit
      `action` + `profile` (the old pair were byte-identical and ambiguous).
- [x] **Voice call UI + lifecycle polish**: the Voice call button starts a
      call when connected (and is disabled with an explanatory tooltip when
      the PyAudio backend is absent); an in-call panel driven by
      `call_state_changed` shows Calling…/Cancel, incoming Answer/Reject,
      and Mute + Hang up. All call sends are non-blocking (scheduled on the
      app's loop, never waited on from the UI or the loop — no deadlocks),
      and microphone/speaker setup runs on a worker thread so the OS
      microphone-permission prompt (the explicit permission on
      macOS/Windows; macOS offers no pre-check API) never freezes the
      window. A dropped connection tears the call down (`drop_call`).
- [x] **Video after voice is stable** (done — media rides the same encrypted
      channel as voice; VP8 chosen over H.264 because PyAV's binary wheels
      ship libvpx on every platform). All four sub-steps landed (codec,
      capture, signaling, UI):
      - [x] **Video codec**: `app/core/video.py` — VP8 at 320×180 @ 10 fps,
            ~512 kbps (a 1:1 call, not a stream; packets are a few hundred
            bytes to a few KB, far under the frame limit). Cold-decoder
            round-trip verified: the first packet is a keyframe and decodes
            immediately.
      - [x] **Camera capture + display sink**: `app/core/video_io.py` — a
            `Camera` capture thread (OpenCV `VideoCapture`, fps-paced, BGR→RGB,
            injectable for tests, reports "no camera"/read failure instead of
            crashing) and a `VideoSink` (latest remote frame + seq + frozen
            flag for the UI). OpenCV is an optional extra
            (`pip install .[video]`, binary wheels, no C library); without it
            the app degrades to "video unavailable".
      - [x] **Video signaling**: offer/answer carry the media types a peer
            will actually stream (voice, voice+video) in new `types`/`profiles`
            fields while the legacy single `type`/`profile` stays the primary
            one, so voice-only peers keep working; video packets travel as a
            new `media` `video` action with a per-call frame sequence number
            (stale frames dropped). Negotiation degrades gracefully per type —
            a dead camera drops video but keeps the voice leg, a missing mic
            drops voice but keeps video, and only a fully failed start rejects
            (`no-audio` / `no-video` / `no-media`). The caller trims to the
            media the answer lists. Verified headless: voice+video both ways,
            every degradation path, legacy peer, and stale-frame drops.
      - [x] **Video UI**: the call panel gains two preview panes — the
            peer's video and a local self-view — fed by a 100 ms poll timer
            that reads the call's `VideoSink`s (seq-tracked, so no repaint
            when nothing new arrived; a frozen stream greys the pane). The
            self-view appears as soon as our camera runs (while calling, or
            offered — before answering); the remote pane only once in-call;
            both hide (and the timer stops) when the call is trimmed to
            voice or ends, driven by `call_video_changed`. The Video call
            button is enabled when OpenCV is present (same install-hint
            tooltip pattern as the Voice button) and offers every media the
            machine can do. Verified headless, including a red-frame render
            check of the pane pixmap.
- [ ] **Screen share** (in progress — reuses the same media path; the
      `screen_share_*` messages are already scaffolded) and the same VP8
      codec + `VideoSink` transport:
      - [x] **Screen capture layer**: `app/core/screen.py` — a
            `ScreenCapture` thread grabs the local screen via `mss` (the
            native screen API on macOS/Windows/Linux), fits it into a bounded
            streaming size (≤1280×720, aspect-preserving, never upscales),
            converts to RGB with Pillow, and feeds raw bytes to a callback.
            The streaming size is negotiated at `start()` and exposed so the
            codec can be built to match. `mss` is an optional extra
            (`pip install .[screen]`, pure-Python, no C library); without it
            the app degrades to "screen sharing unavailable". A raised grab
            (display dropped, screen locked) degrades cleanly via `on_error`.
      - [ ] **Screen-share signaling**: wire the scaffolded
            `screen_share_config`/`start`/`stop` media actions into `AppCore`
            so a peer can request, accept, decline, and stop a screen share.
      - [ ] **Screen frame transport**: encode captured frames with the
            (custom-sized) `Vp8Codec` and stream them as `media` envelopes;
            decode into a `VideoSink` on the receiver.
      - [ ] **Screen-share UI**: show the peer's shared screen in a pane,
            plus a "Share my screen" control and enablement tied to the `mss`
            backend. The Screen-share button stays hidden while disconnected
            and disabled with a "not available yet" tooltip until it lands.

## Refinements (recorded, not yet scheduled)

### User-selectable media quality (simple/advanced settings)

Users should be able to choose the quality of what they *send* in calls and
screen shares, so people on bad connections can trade quality for
reliability. Record from the user's design direction (2026-11-30):

- **Key insight**: resolution and bitrate are *coupled*, not independent
  dials. At a fixed bitrate, raising the resolution gives each pixel fewer
  bits, so the picture gets *blurrier* — lower resolution at the same
  bitrate is often a sharper picture, and on a bad connection lowering the
  resolution is usually what actually helps (fewer bits to deliver per
  frame, less chance of dropped frames and freezes). So quality presets
  must move **resolution and bitrate together**; a bitrate-only control
  leaves the resolution mismatched. (Also: a full native-resolution stream
  needs a big bitrate — 1080p60 wants several Mbps — so "native" is a
  *high-end* option, not the default.)
- **The codec is ready for it**: `Vp8Codec(width, height, bit_rate)`
  already takes custom sizes, and screen capture already negotiates its
  streaming size at `start()`. What's missing is the *UI* and the
  per-user config plumbing.
- **Simple view (default)**: three presets — **Low / Medium / High** —
  each a tested (resolution, bitrate, fps) pair. **High** = 720p-class
  ("HD"), which is the default. Plain labels, no jargon.
- **Advanced view (toggle)**: pick resolution and bitrate (and fps)
  independently, with a one-line hint that the two trade against each
  other (higher resolution at the same bitrate = softer picture).
- **1:1 negotiation ("meet in the middle")**: the user's choice is what I'm
  willing to send / what I can comfortably receive (and I'm fine sending
  more if the other side accepts). In a 1:1 call or share, the effective
  quality is the overlap of both sides — sender's willing quality,
  receiver's capability, and both directions' bandwidth. This generalises
  the existing offer/answer: `profiles` already carries a per-type
  profile, and a quality tier rides in the same fields. The sender encodes
  once at the agreed quality — no transcoding anywhere. Example: sender
  wants 1080p60, the receiver's connection caps at 480p → the share runs
  at 480p; or the receiver wants HD but the sender's uplink is weak → it
  runs at what the uplink can sustain. Settings persist per user.
- The scaffolded `ScreenShareConfigDialog` already sketches frame-rate and
  bitrate-tier choices; this refinement reshapes it (or a shared
  settings section) into the simple/advanced two-view control above,
  shared by video calls and screen share.

### Group media quality (per-leg — don't penalise the whole group)

Question recorded from the user (2026-11-30): in a group, if everyone can
take high quality *except one* receiver, the group should not be
downgraded to the weakest member. Options considered:

- **Sender-side per-leg encode (preferred, and the natural fit)**: our
  media is a p2p mesh — a sender already sends each receiver its own
  encrypted copy over a separate 1:1 channel (pairwise keys; there is no
  group broadcast). So the sender simply encodes the same source at each
  leg's negotiated quality: the weak receiver's leg runs low, everyone
  else keeps HD. Cost: N encodes of one frame for N receivers — fine for
  small groups and bounded by the planned group-size cap (back burner:
  group calls).
- **Receiver-side transcode (rejected as the primary path)**: send
  high quality to everyone and let the weak receiver downscale locally.
  The weak receiver is usually exactly the device lacking the CPU and
  bandwidth to decode a heavy stream, and *everyone* pays full
  bandwidth. Keep only as a fallback idea.
- **Open question**: live mid-call quality switching (true multi-stream
  from the sender, so a receiver can switch tiers without re-negotiating)
  vs. re-negotiating when settings change. Out of scope for the initial
  group-calls entry; per-leg negotiated quality is enough for small
  groups.

## Back burner (recorded, not scheduled)

### Opt-in friend-of-friend forwarding (optional expansion)

- Allow explicitly opted-in contacts to relay opaque, end-to-end-encrypted
  message packets over multiple hops when direct delivery is unavailable.
- Keep "allow relaying for this contact" separate from "allow delivery to me
  through relays"; relay permission does not imply transitive contact trust.
- Preserve direct delivery as the default and fallback. Any store-and-forward
  design needs hop/expiry limits, queue quotas, acknowledgements, abuse
  controls, and metadata-privacy review.
- This is a future expansion, not a requirement for completing the core
  mirror, presence, or auto-connect work.

### Relay system

- Individuals run their own relays on home networks (or ask a friend).
- A relay only advertises who is available and where to connect —
  it never sees message content (a "phone book", not a data store).
- Solves the coffee-shop case: on an outgoing-only network the user
  can still reach people, and incoming connections arrive via the
  relay.
- **Not needed for the initial mirror** (Phase 2b): the new device
  dials OUT to the primary, which works behind NAT. The relay only
  earns its keep for *ongoing* two-way sync (Phase 3) when both
  devices are behind NAT.

#### Refinement: friend-group relays (shared availability + auto discovery)

Because a relay already publishes only *availability* metadata (who is
online and where to connect), it is a natural carrier for a small amount
of **friend-group discovery**:

- **See each other.** Members of a shared friend group can learn that
  *other* group members are reachable — even peers they do not directly
  contact — via the group's availability channel. This is presence only;
  it never exposes message content, history, or file metadata.
- **Auto relay discovery.** If *any* one member of the group runs a
  relay, that relay becomes automatically available to the whole group
  (subject to the owner's sharing rules). This solves the "everyone is
  behind NAT" case with zero manual setup: your app dials the group
  relay, and it brokers the connection to your friend.
- **Opt-in, per-friend.** Sharing your presence and your relay with a
  given contact is an explicit, revocable consent (mirroring the
  "allow relaying" / "allow delivery" split above). By default a relay
  shares nothing about its owner's other contacts; you choose which
  friends may see you and route through you. This keeps your social
  graph private from anyone who is not explicitly let in.
- **Trust stays pairwise.** Being *visible* in a friend group is not the
  same as being a *trusted contact*. Group presence/relay availability
  never grants the ability to read your messages or access your
  partitions; it only lets a peer *attempt* a direct connection, which
  still goes through the normal identity handshake and your per-peer
  consent. A compromised or hostile group member can see that you are
  online and where, but nothing more.
- **Data minimization.** The availability record should carry the minimum
  needed to connect (public key, a short-lived relay address, and a
  nonce/rotation) and should expire or rotate on a short TTL so a stale
  entry cannot be used to pin a peer's location long after they go
  offline.

### Future per-chat settings

- Extend the existing right-click → Chat settings… dialog with transfer mode,
  partition consent, quota, retention, notifications, and other per-peer
  options as those features are implemented.

### Group calls (multi-party voice/video)

- Today every call is strictly 1:1: the call state is keyed by a single
  peer fingerprint and every media envelope is addressed to one peer. The
  `group` field on envelopes is text-only; there is no group media path.
- The two pieces that don't exist yet and must be designed first:
  - **Group keys.** Every channel key today is derived pairwise from the
    handshake (X25519 + sorted fingerprints). A group needs a key all
    members share — e.g. a group creator generates an ephemeral keypair,
    and the public half is distributed member-by-member over the existing
    1:1 encrypted channels (membership changes rotate the group key).
    This keeps "no servers" and reuses the locked crypto stack.
  - **Topology.** Voice is cheap (20 ms Opus frames): a mesh (each peer
    streams to every other) works for small groups. Video doesn't scale
    mesh-style, so prefer a **star/mix-down**: one member (the host)
    receives every stream, renders the video grid itself, and re-encodes a
    single VP8 feed per other member (audio can be mixed to a single Opus
    stream the same way — PyAudio/PyAV can sum PCM).
  - **Per-leg quality (no group penalty).** Because every receiver leg is
    its own 1:1 encrypted channel, each sender encodes the same source at
    the quality that *leg* negotiated — the one weak receiver gets a low
    leg while everyone else keeps HD, so the group is never downgraded to
    its weakest member. (See "Group media quality" under Refinements; the
    star/mix-down above is a host re-encoding per leg, which is the same
    idea at the host.)
- Signaling would move from per-peer offer/answer to a small group-session
  protocol (create / join / leave / key-rotate messages, still riding the
  existing encrypted channels for the control plane).
- Likely lands after screen share; needs its own phase with a cap on group
  size (e.g. 4–8) to keep the host's mix-down load bounded.
