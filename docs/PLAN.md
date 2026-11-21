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

## UI polish (in progress)

- [x] Chat bubbles: removed the in-bubble name + time header so
      messages read like a normal chat (iPhone-style). Date dividers
      stay; left/right alignment stays.
- [x] Chat header: shows only the peer's name (fingerprint removed).
- [x] Connect/Disconnect: only the relevant button is shown
      (Connect when disconnected, Disconnect when connected).
- [x] Fingerprint moved to a right-click → "Properties…" popup on a
      peer (also still in a message's Details).
- [x] Sidebar: minimize/expand toggle (collapses to a thin strip).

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

### Phase 2b — First-run "mirror a primary" flow (NEXT)

The current flow is backwards: the new device must create a throwaway
identity, add the primary as a peer, and connect *before* it can be
mirrored. Replace that with a first-run flow (decided with user,
2026-11-21):

- [ ] **Pairing key**: Settings on the primary can generate a long
      mirror key (format `MIRROR-XXXX-XXXX-XXXX`). Mirroring requires
      this key — it authorizes "this specific device may clone me."
      (Builds on the existing PSK concept in the handshake.)
- [ ] **New device, first-run screen** (before any identity exists):
      "Look up a primary device to mirror" → enter the primary's
      address + the pairing key → the new device generates a
      temporary identity internally (invisible to the user) just to
      establish the encrypted channel, then dials OUT to the primary.
      Dial-out works behind NAT, so this works on LAN *and* the
      internet — no relay needed for the initial mirror.
- [ ] **Primary side**: prompt "a new device wants to mirror you —
      allow?" → yes → bundle is sent → new device is a full copy
      (name, peers, history, PIN). The temporary identity is
      discarded.
- [ ] **Export stays as the secondary backup path**: full bundle
      export/import remains for offline transfer; a device that
      imported a bundle can still throw away that identity and start
      fresh.

## Phase 3 — Continuous mirroring

- [ ] After the initial mirror, keep both devices in sync: new
      messages, new peers, settings changes.
- [ ] Sync uses message ids for dedup (already in place) and
      last-write-wins for editable data (aliases, settings).
- [ ] Primary device is the source of truth when both are online.

## Phase 4 — Conflict rules

- [ ] Document and enforce: append-only messages merge cleanly;
      editable fields use last-write-wins; primary device wins ties.

## Back burner (recorded, not scheduled)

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

### Passive check / passive listen

- Periodically check whether the other party is reachable, and
  listen for them to appear, so connections re-establish
  automatically without manual dialing.

### Per-chat settings

- Each conversation gets its own settings (e.g. notifications,
  archive on/off, per-peer options) in the future.
