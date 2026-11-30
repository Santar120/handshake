# Handshake

<p align="center">
  <img src="docs/images/handshake-icon.jpg" alt="Handshake app icon" width="220" />
</p>

Cross-platform, **GUI-only**, peer-to-peer encrypted chat for macOS, Linux,
and Windows from a single codebase.

**No central server. No cloud. No accounts. No centralized discovery service.
No telemetry.**

Two (or more) people each run the app, exchange their public identity keys
out-of-band (paste or QR), add each other, and talk over a direct, fully
encrypted channel.

## How it works (plain terms)

- Every install generates its own **identity**: a pair of cryptographic
  keys. The private key never leaves your machine. The public side becomes
  your **Identity Card** (alias, public keys, fingerprint, QR code).
- You add a person by pasting their Identity Card. Optionally you agree on
  a **shared secret** (a password) that both sides set — an extra lock that
  makes impersonation fail loudly.
- Either side can start the conversation. The app listens *and* dials.
- Everything on the wire is encrypted with the same primitives used by
  Signal and WireGuard (X25519, Ed25519, ChaCha20-Poly1305), with
  **forward secrecy**: each connection uses fresh throwaway keys.
- A **PIN** (optional, recommended) encrypts your identity and chat
  history on disk.
- Chat history is session-scoped and optionally written to a local
  **encrypted archive** so either side can pull it back after a restart.
  Archiving can be disabled globally or for an individual conversation;
  turning it off does not delete history already saved.
- Optional LAN presence can advertise availability; a separate setting can
  auto-connect only to peers already added. Unknown peers still require
  confirmation before they are added.
- **A second device can mirror the first**: on first run you can enter the
  primary's address plus a one-time pairing key, and the new device becomes
  a full copy (identity, peers, history) over the encrypted channel.
  Devices in the same "mirror group" keep syncing new messages and
  approved shared settings, and a device can be removed from the group
  securely.
- Direct file transfers use the encrypted peer connection and require the
  recipient to accept and choose where to save the file. If a connection
  drops mid-transfer, the receiving side reports which chunks it already
  got so the transfer resumes from there instead of starting over. They are
  not added to the chat archive.
- Optional per-chat Partition storage is device-local, with configurable quota
  and retention. Both peers must opt in to browse and selectively retrieve
  files; retrieval still uses a recipient-approved direct transfer.

## Status

| Phase | What it adds | Status |
|-------|--------------|--------|
| 0 — MVP | Onboarding, PIN, Identity Card, add peer, connect/disconnect with state machine + heartbeats, encrypted 1:1 text chat, encrypted archive, PyInstaller packaging for all three OSes | ✅ Done |
| 1 — SQLite archive | Per-message encrypted rows, globally unique message ids (GRID), legacy JSON auto-migration | ✅ Done |
| 2 — Second device | One-time mirror over the encrypted channel + first-run "mirror a primary" flow with a one-time pairing key | ✅ Done |
| 3 — Continuous mirroring | Per-device IDs, trusted-mirror roster, event-driven message sync, primary-authored shared state, secure revocation | ✅ Done |
| 4 — Conflict rules | Append-only messages; primary-authored, revision-ordered shared state | ✅ Done |
| 5 — Direct file transfers | Recipient-approved offers, ordered chunks with SHA-256 verification, resume after a dropped connection, in-session transfer manager | ✅ Done |
| 6 — Per-chat Partitions | Opt-in encrypted file storage per conversation, per-chat quota + retention, both-sides browsing and recipient-approved retrieval | ✅ Done |
| 7 — Voice & video calls | In progress — **voice calls are fully working** (codec, mic/speaker, signaling, in-call UI with mute/answer/reject/hang-up), and video is working through signaling (VP8 codec, camera capture/display, multi-media negotiation with graceful degradation, and video frame transport over the same encrypted channel); the in-call video UI & screen share remain | 🚧 In progress |

**What's next (Phase 7):** media carried over the existing encrypted
channel (no WebRTC). Voice calls are done and verified end-to-end: the
Opus codec, microphone/speaker adapters, the offer→answer→in-call→hang-up
state machine, and the in-call UI. Video is now working through signaling
on the same path: the VP8 codec, the camera-capture/display layer, and a
multi-media negotiation where a call can carry voice, video, or both — a
missing camera or mic degrades the call to the other media instead of
killing it, and older voice-only peers keep working. To enable calls on a
machine, install the optional extras (`pip install .[calls]` for voice —
needs PortAudio on macOS/Linux; `pip install .[video]` for camera access);
without them the app runs normally and the relevant button explains why.
Next: the in-call video UI (remote/local preview panes), then screen
share, over the same path. Call controls stay hidden while disconnected.

The full roadmap and back-burner ideas live in
[docs/PLAN.md](docs/PLAN.md).

See `docs/` for the architecture, protocol, security model, and setup.

## Development

```bash
python3.13 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
.venv/bin/python -m app.main
```

## Contributing

Handshake is open source and built in the open. Contributions of any size are
welcome — bug reports, documentation, tests, and new features.

- Read **[CONTRIBUTING.md](CONTRIBUTING.md)** for setup, project layout, and
  how to open a pull request.
- The short version: clone, `python3.13 -m venv .venv`,
  `.venv/bin/pip install -e ".[dev]"`, run `.venv/bin/pytest`, then open a PR.
- **Crypto changes** must use the `cryptography` library's vetted primitives —
  no home-rolled crypto. See `docs/SECURITY.md`.
- **Keep it serverless** — no central server, cloud, accounts, or telemetry.

## License

Handshake is licensed under the **GNU General Public License v3.0** — see the
[LICENSE](LICENSE) file.
