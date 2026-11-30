# Handshake Protocol — v1

This document is the normative wire format. Implementation must match it
exactly. Changes require a version bump and a migration note.

## 1. Transport

- TCP. Every install listens on a configurable port (default `41337`).
- All data on the wire is framed:

  ```
  frame = u32be(length) | frame_bytes
  frame_bytes = nonce(12) | ciphertext+tag(variable)
  ```

  `length` is the byte length of `frame_bytes` (NOT including the 4 length
  bytes). Maximum frame size: **16 MiB**; larger frames → close connection.

- Before the session key exists, handshake messages are sent **unencrypted**
  as:

  ```
  hello_frame = u32be(length) | b"HSK1" | json_bytes
  ```

  (magic `HSK1` distinguishes handshake frames from encrypted frames).

## 2. Encoding conventions

- Public keys: raw 32 bytes, base64 (standard, with padding) in text forms.
- Fingerprints: see §3.
- JSON: UTF-8, no requirement on key order (canonical serialization is used
  only for signatures, §5).
- All integers on the wire: big-endian.

## 3. Identity

Each install holds:

- an **X25519** keypair (long-term; identity continuity),
- an **Ed25519** keypair (long-term; signing / key-ownership proof).

**Fingerprint** = first 160 bits (20 bytes) of
`SHA-256(x25519_pub || ed25519_pub)`, rendered as **8 groups of 4 uppercase
RFC 4648 base32 characters** (no padding), space-separated:

```
ABCD EFGH IJKL MNOP QRST UVWX YZAB CDEF
```

### Identity Card (text form, paste-able and QR-encodable)

```
HANDSHAKE-IDENTITY v1
alias: Alice
x25519: <base64 32 bytes>
ed25519: <base64 32 bytes>
fingerprint: ABCD EFGH IJKL MNOP QRST UVWX YZAB CDEF
```

Parsing is line-based and tolerant of surrounding whitespace. The
fingerprint line is **verified** against the two public keys on import;
mismatch → reject the card.

## 4. Handshake

Symmetric: works whether A dials B or B dials A. **Ephemeral** X25519 keys
provide forward secrecy; long-term keys are never used for key exchange.

1. Each side generates a fresh **ephemeral X25519 keypair** for this
   connection only.
2. **Dialer → Listener: `HELLO`** (unencrypted, §1 hello_frame):

   ```json
   {
     "v": 1,
     "alias": "Alice",
     "x25519": "<b64>",
     "ed25519": "<b64>",
     "fingerprint": "ABCD ...",
     "eph_pub": "<b64 32 bytes>",
     "psk_flag": true,
     "sig": "<b64 Ed25519 signature>",
     "device_id": "<optional per-install ID>",
     "device_pub": "<optional b64 per-install Ed25519 public key>",
     "device_sig": "<optional signature by the per-install key>"
   }
   ```

   `sig` = Ed25519 signature (with the dialer's long-term Ed25519 key) over
   the canonical serialization (§5).
   Current installs also include the optional device fields. `device_sig`
   signs `b"DEVICE-HELLO-v1" || canonical_hello || u16be(len(device_id)) ||
   device_id || device_pub` (using the HELLO or HELLO_ACK canonical form as
   appropriate). A mirror connection whose long-term fingerprint matches the
   local identity is accepted only when this signature matches a public key
   in the local trusted-mirror roster. The per-install private key is not
   copied in identity bundles. Older clients may omit the optional fields for
   ordinary, distinct-identity peer connections.
3. **Listener** verifies, in order:
   1. `v == 1`.
   2. `x25519` + `ed25519` match a **configured peer** (public-key
      equality). Mismatch → send `HELLO_REJECT(reason="unknown-peer")`,
      close.
   3. Fingerprint matches the derived value for those keys.
   4. `sig` verifies under the peer's Ed25519 public key.
   5. `psk_flag` equals the listener's own PSK flag for this peer.
      Mismatch → `HELLO_REJECT(reason="psk-mismatch")`, close.
4. **Listener → Dialer: `HELLO_ACK`** (unencrypted):

   ```json
   {
     "v": 1,
     "alias": "Bob",
     "x25519": "<b64>",
     "ed25519": "<b64>",
     "fingerprint": "WXYZ ...",
     "eph_pub": "<b64 32 bytes>",
     "psk_flag": true,
     "sig": "<b64>",
     "device_id": "<optional per-install ID>",
     "device_pub": "<optional b64 per-install Ed25519 public key>",
     "device_sig": "<optional signature by the per-install key>"
   }
   ```

   The dialer performs the same verifications (its peer entry must match).
5. **Session key derivation** (both sides, independently):

   ```
   eph_shared = X25519(local_ephemeral_priv, peer_ephemeral_pub)
   (fp_a, fp_b) = sorted([fp_local, fp_peer])        # canonical order
   session_key = HKDF-SHA256(
       ikm  = eph_shared,
       salt = b"",
       info = b"handshake-v1"
              || fp_a(20) || fp_b(20)                 # raw fingerprint bytes
              || (psk_bytes if psk_flag else b""),
       length = 32
   )
   ```

   `psk_bytes` is the UTF-8 encoding of the shared secret. The two
   fingerprints are sorted (byte-wise) so both sides derive the same key
   regardless of which is local.

   Two direction-specific 8-byte nonce prefixes are also derived from the
   session key:

   ```
   prefix_a = HKDF-SHA256(session_key, info = b"handshake-v1-nonce-a", length = 8)
   prefix_b = HKDF-SHA256(session_key, info = b"handshake-v1-nonce-b", length = 8)
   ```

   If fingerprints differ, the side whose fingerprint sorts **first** sends
   with `prefix_a` and receives with `prefix_b`; the other side does the
   reverse. If both installs share the same identity fingerprint (a mirror),
   the dialer sends with `prefix_a` and receives with `prefix_b`, and the
   listener does the reverse. Distinct prefixes per direction guarantee the
   two directions never share a nonce.
6. **Key confirmation.** Each side computes
   `key_check = SHA-256(session_key)[:16]`. The **first encrypted frame**
   each side sends is a `keycheck` control message carrying its
   `key_check`. A side that receives a mismatched `key_check` closes with
   reason `shared-secret-mismatch`. (This is how a wrong PSK surfaces as a
   clear error instead of a silent auth failure.)
7. From then on, all frames are encrypted (§6). Ephemeral keys are
   discarded immediately after derivation.

### Rejection

`HELLO_REJECT` (unencrypted): `{ "v": 1, "reason": "unknown-peer" |
"psk-mismatch" | "bad-signature" | "bad-fingerprint" | "unsupported-version" }`
The sender closes the connection right after sending it.

## 5. Canonical serialization (for signatures)

```
HELLO:     b"HELLO-v1"     || u8(v) || u16be(len(alias)) || alias
           || x25519_pub(32) || ed25519_pub(32) || eph_pub(32) || u8(psk_flag)
HELLO_ACK: b"HELLO_ACK-v1" || ... (same fields)
```

## 6. Encrypted frames

- Cipher: **ChaCha20-Poly1305** (AEAD), 12-byte nonce.
- Nonce layout: `nonce(12) = prefix(8) || counter(4, big-endian)`.
  `prefix` is the direction-specific prefix derived in §4.5 (each side sends
  with its own prefix and receives with the other's); `counter` starts at 0
  and increments by 1 per frame sent. **Never reuse a (prefix, counter)
  pair.** The per-direction prefix plus the monotonic counter guarantees a
  unique nonce for every frame in a session.
- AAD: empty.
- Plaintext: the JSON envelope (§7), UTF-8.

## 7. Message envelope

```json
{
  "id": "dGhpcyBpcyBhIG1lc3NhZ2UgaWQ",
  "type": "text",
  "sender": "ABCD EFGH ...",
  "group": null,
  "seq": 1,
  "ts": 1700000000.123,
  "payload": { "text": "hello" }
}
```

- `id`: globally unique message id — 128 random bits, base64url
  (22 chars). Generated by the sender; used for deduplication in the
  local archive and (later) for cross-device sync.
- `type`: `text` | `typing` | `control` | `media` (Phase 7; voice and
  video are active, screen share is scaffolded).
- `sender`: sender's fingerprint (display form).
- `group`: group name, or null for 1:1.
- `seq`: per-sender, per-connection monotonic counter (starts at 1).
- `ts`: Unix seconds (float).
- `payload`: type-specific object.

### Control messages (`type: "control"`)

`payload = { "subtype": ..., ... }`:

| subtype    | extra fields            | meaning |
|------------|-------------------------|---------|
| `keycheck` | `key_check` (b64 16)    | first encrypted frame, §4.6 |
| `ping`     | —                       | heartbeat, every 10 s |
| `pong`     | —                       | reply to ping |
| `connect`  | `alias`                 | "I'm connected" notice |
| `disconnect` | —                     | clean close notice |
| `rotate`   | `new_card` (text)       | key-rotation notice |
| `mirror_request` | `device_id`, `device_public_key`, `listen_port` | first-run mirror: a key-authenticated unknown installation asks the primary for permission before the bundle is sent |
| `mirror`   | `bundle`, `device_id`, `device_public_key`, `host`, `listen_port` | encrypted identity bundle (keys, peers, settings, history) to be imported by the receiver |
| `sync_request` | `device_id`, `session_id` | begin an authenticated mirror sync session |
| `sync_event` | `device_id`, `session_id`, `event_id`, `peer`, `envelope` | deliver one archived message to an authenticated mirror |
| `sync_ack` | `device_id`, `session_id`, `event_id` | acknowledge durable receipt of a sync event |
| `sync_done` | `device_id`, `session_id` | signal that this device has sent its current backlog |
| `file_offer` | `transfer_id`, `name`, `size` | offer a direct transfer (maximum 100 MiB) |
| `file_accept` | `transfer_id` | accept an offered direct transfer |
| `file_reject` | `transfer_id` | decline an offered direct transfer |
| `file_chunk` | `transfer_id`, `index`, `data` | ordered base64 chunk (maximum 64 KiB before encoding) |
| `file_complete` | `transfer_id`, `size`, `sha256` | finish a transfer; receiver replies with `ack: true` only after verifying and saving it |
| `file_error` | `transfer_id`, `reason` | report a transfer failure |
| `file_resume` | `transfer_id`, `next_index` | receiver tells the sender the index of the first chunk it still needs; the sender continues from `next_index` |
| `partition_list_request` | — | request the peer's Partition status and file list |
| `partition_list` | `enabled`, `files` | report local opt-in and up to 200 file metadata entries |
| `partition_fetch` | `file_id` | ask the peer to offer one listed file |
| `partition_fetch_error` | `reason` | report a disabled Partition or unavailable file |

Sync control messages are accepted only on an authenticated same-identity
connection, and their device and session IDs must match that connection.
Message events are persisted and deduplicated before they are acknowledged;
unacknowledged events remain in the encrypted per-device outbox for a later
connection.

An event envelope may also have `type: "sync_state"`. Its sequence number is
the primary device's monotonically increasing shared-state revision, and its
payload is a complete snapshot containing `author_device_id`, the peer list,
the explicitly selected shared-setting names, and values for those settings.
Mirrors accept snapshots only from the configured primary device and apply
only revisions newer than their stored revision. Peer credentials in a
snapshot are sent only inside the encrypted, trusted-mirror channel.

`mirror_request` and `mirror` are used by the first-run "mirror a primary"
flow. A new device that authenticated with the primary's one-time pairing
key (PSK) sends `mirror_request` right after connecting; the primary
validates the device credentials and prompts its user before approving. On
approval the primary sends `mirror` with the full identity `bundle` plus the
primary's `device_id`, `device_public_key`, advertised `host`, and
`listen_port`. The receiving device imports the bundle (entering the
primary's PIN when the vault is encrypted) and becomes a full copy of the
primary's identity and history. The pairing key itself is never sent over
the connection and is cleared after the bundle is delivered.

Direct file transfers use the authenticated peer connection and are not
archived automatically. The receiver chooses whether to accept and where to
save the file. Chunks must arrive in order; the receiver verifies the declared
size and SHA-256 digest before atomically moving the temporary file to the
chosen destination.

When a connection drops mid-transfer, both sides pause the transfer. On
reconnect the sender re-sends the `file_offer`; the receiver reopens the
partial temporary file and replies with `file_resume` carrying the index of
the first chunk it still needs (`next_index = 0` when nothing was received).
The sender then continues from that index — an interrupted transfer resumes
from the last received chunk instead of starting over.

Partition list exchange is sent only over the authenticated peer connection.
It exposes metadata only when the responding peer has enabled its local
Partition for that conversation. Retrieval requests also require local opt-in
on both sides and become recipient-approved Direct transfers; the receiver
chooses the destination, and the sender's local Partition copy is unchanged.

### Media messages (`type: "media"`)

`type: "media"` carries call and screen-share traffic (Phase 7). Voice and
video are **active**: they ride the existing encrypted channel as `media`
envelopes (no WebRTC/SDP — we encode Opus and VP8 ourselves, see PLAN.md
Phase 7). The payload always carries an `action` string; the subtypes below
are the wire `action` values. Every envelope is end-to-end encrypted exactly
like text (the handshake session key is the only key).

**Call signaling (voice + video).** Every codec `profile` is a fixed,
versioned string — `opus/48k/mono/20ms` for voice, `vp8/320x180@10fps/512k`
for video — and a peer that doesn't understand it should reject.
`initiator` tells each side which role it has.

Offer and answer are **multi-media** but stay backward-compatible: they
carry the legacy single-media `type`/`profile` pair (the *primary* media —
voice when present, else the first type) **and** a `types` list with a
`profiles` map of every media the sender offers / will stream. A voice-only
(legacy) peer that sends or receives just the single `type`/`profile` keeps
working; readers normalise a missing `types` list to `[type]`.

| action      | payload fields | meaning |
|-------------|----------------|---------|
| `offer`     | `type`, `profile`, `initiator`, `types` (list), `profiles` (map) | caller proposes a session; `types` is every media it can stream |
| `answer`    | same as `offer` | callee accepts; `types` is the subset it will actually stream |
| `reject`    | `reason`       | callee declines (`busy`, `no-audio`, `no-video`, `no-media`) |
| `hangup`    | —              | either side ends the call |
| `data`      | `payload` (base64 Opus), `mute`, `seq_offset` | one 20 ms audio packet |
| `video`     | `payload` (base64 VP8), `seq_offset` | one VP8 video packet (a keyframe on the first, then ~3–8 KB per frame) |

**Negotiation & graceful degradation.** The caller offers every media type
it has backends for. The callee accepts all offered types and starts each
independently — a dead camera must not kill a working voice leg, and a
missing mic must not kill a working video leg. Only when *nothing* starts
does the callee reject, with `no-audio` / `no-video` / `no-media` naming
what is missing (`busy` when a call is already active). The caller then
trims the call to the media the answer lists; if the answer is empty it
ends the call. A media that failed on the caller's own side (e.g. the
camera) is trimmed there the same way.

**Frames.** `data.payload` is a base64 Opus packet (a 20 ms frame of
48 kHz mono s16 PCM); `mute` is `true` when the sender is muted (the
receiver plays silence for that frame). `video.payload` is a base64 VP8
packet. Both carry `seq_offset`, the sender's per-call frame counter
(0-based), so a receiver can drop out-of-order/stale frames.

**State machine.** Caller: `calling → in_call → ended`. Callee:
`offered → in_call → ended` (or `ended` on `reject`). A `hangup` or dropped
connection moves either side to `ended`. While `calling`/`offered`, no media
flows; audio/video flow once both sides are `in_call`.

**Screen share** reuses the same channel (scaffolded, not yet active):

| action                | payload fields | meaning |
|-----------------------|----------------|---------|
| `screen_share_config` | `enabled`, `frame_rate`, `bitrate_tier` | negotiated parameters |
| `screen_share_start`  | —              | begin sharing |
| `screen_share_stop`   | —              | end sharing |

## 8. Heartbeats & drop detection

- Each side sends `ping` every **10 s** while connected.
- Receiving a `ping` → reply `pong` immediately.
- If **no frame at all** is received for **30 s** → connection lost;
  transition to `DISCONNECTED`, notify UI.

## 9. Connection state machine

```
DISCONNECTED → CONNECTING → HANDSHAKE → CONNECTED → CLOSING → DISCONNECTED
```

- `CONNECTING`: TCP dial in progress (or listener accepted, awaiting HELLO).
- `HANDSHAKE`: HELLO/HELLO_ACK exchange + key confirmation.
- `CONNECTED`: data channel up.
- `CLOSING`: either side initiated close; `disconnect` control sent best-effort.
- Any state → `DISCONNECTED` on error/timeout.

The dialer/listener roles also disambiguate encrypted channel directions
when two mirrored installs share the same long-term identity fingerprint.

## 10. Versioning

- Protocol version `1` is carried in HELLO/HELLO_ACK (`v`).
- A side receiving an unsupported `v` sends
  `HELLO_REJECT(reason="unsupported-version")` and closes.

## 11. Local archive (SQLite)

Each device stores its own copy of every conversation in
`archive/archive.db` (SQLite). One row per message:

| column  | type   | meaning                                        |
|---------|--------|------------------------------------------------|
| `id`    | TEXT   | message id (§7) — primary key, dedup on insert |
| `peer`  | TEXT   | peer fingerprint (display form)                |
| `ts`    | REAL   | Unix seconds (float)                           |
| `data`  | BLOB   | envelope JSON, AES-256-GCM with the vault key  |

- `data` is encrypted per message with the vault key (same key that
  protects the vault file); without a PIN it is stored as plaintext
  JSON. The fingerprint and timestamp are kept as plain columns for
  querying — they are not secret.
- Insert is `INSERT OR IGNORE`: a message id seen twice (e.g. a
  re-delivery or a sync from a second device) is dropped, so the
  archive is append-only and idempotent.
- Legacy per-peer JSON files (`archive/<fingerprint>.json`) are
  imported automatically on first open and then removed.
