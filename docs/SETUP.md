# Handshake — Setup

## Development

Requires Python 3.13+.

```bash
python3.13 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest            # run the test suite
.venv/bin/python -m app.main   # launch the app
```

### Optional: voice calls

Voice calling needs [PyAudio](https://pypi.org/project/PyAudio/), which in
turn needs the **PortAudio** C library. It's an optional extra so the core
app installs everywhere; enable it with `pip install .[calls]`.

```bash
# macOS
brew install portaudio
.venv/bin/pip install ".[calls]"

# Debian/Ubuntu
sudo apt install libportaudio2
.venv/bin/pip install ".[calls]"

# Windows
.venv/bin/pip install ".[calls]"   # the wheel bundles PortAudio
```

Without it, the app runs normally and the call controls simply report that
calls are unavailable.

### Optional: video calls

Video calling uses [OpenCV](https://pypi.org/project/opencv-python/) for
camera capture. It ships binary wheels for all three platforms — **no C
library to install** — and is a separate optional extra; enable it with
`pip install .[video]` (or `pip install .[calls,video]` for both).

```bash
.venv/bin/pip install ".[video]"
```

On first video call the OS may show a camera-permission prompt (macOS:
System Settings → Privacy & Security → Camera). Without the extra, the app
runs normally and the video button reports that video is unavailable.

### Optional: screen sharing

Screen sharing uses [mss](https://pypi.org/project/mss/), a small
pure-Python package that wraps each OS's native screen-capture API —
**no C library to install** — and is a separate optional extra; enable it
with `pip install .[screen]`.

```bash
.venv/bin/pip install ".[screen]"
```

On the first screen share the OS asks for **screen-recording permission**
(macOS: System Settings → Privacy & Security → Screen Recording, then the
app must be restarted; Windows: a one-time consent prompt; Linux: granted
by default in most sessions). Without the extra, the app runs normally and
the screen-share control reports that screen sharing is unavailable.

## First launch (onboarding)

1. Set a PIN (6–8 digits) — or skip it (the app warns that your identity
   will then be stored unencrypted).
2. Choose an alias.
3. Your **Identity Card** is shown: alias, both public keys, fingerprint,
   QR code. Copy it or show the QR to the other person.

## Adding a peer

1. The other person sends you their Identity Card (paste or QR).
2. In Handshake: **Add peer** → paste the card (or scan).
3. Optionally set a **shared secret** for this peer (recommended). Both
   sides must use the same secret.
4. Enter their address `host:port` (e.g. `192.168.1.20:41337`).
5. **Connect.** Either side can initiate — the app both listens and dials.

## Adding a second device (mirror)

To make a new computer a full copy of an existing one (same identity,
peers, and history):

1. **On the primary:** Settings → **Mirrors** → **Generate pairing key**.
   A one-time key is shown as a `MIRROR-…` code; copy it (or note it
   down) and keep it secret. Only the primary device can generate keys or
   manage the mirror list.
2. **On the new device:** at first run, choose **Mirror a primary
   device…**, then enter the primary's address and the pairing key. The
   new device dials out to the primary.
3. **On the primary:** a prompt appears asking whether to allow this
   device to mirror it. Approve it.
4. The full bundle (identity, peers, settings, history) transfers over the
   encrypted channel. If the primary uses a PIN, the new device asks for
   it to unlock the bundle. The new device is now a full copy and keeps
   in sync automatically.

The devices then stay in sync: new messages and approved shared settings
propagate between them. In Settings → **Mirrors** you can see the trusted
mirrors and **revoke** one (which stops it from syncing and removes its
access to the shared identity for mirroring).

## Where things live

| Platform | Config directory |
|----------|------------------|
| Linux    | `~/.config/handshake/` |
| macOS    | `~/Library/Application Support/handshake/` |
| Windows  | `%APPDATA%/handshake/` |

Override with the `HANDSHAKE_HOME` environment variable.

Contents:

- `vault.json` — the identity (private + public keys, alias, fingerprint),
  the peer list, and all settings (listen port, advertised address,
  archive switch, theme, mirror pairing key, per-install device id and
  signing key, trusted-mirror roster). When a PIN is set the whole file is
  AES-256-GCM encrypted; without a PIN it is stored in plain text and the
  app warns you.
- `archive/archive.db` — SQLite. One row per message, each row
  AES-256-GCM encrypted with the vault key when a PIN is set. Also holds
  the mirror-sync outbox: queued message events awaiting delivery to each
  trusted device, per-device delivery/acknowledgement records, and a dedup
  index. Legacy per-peer JSON archives (`archive/<fingerprint>.json`) are
  imported automatically on first open and removed.
- `partitions/` — optional per-conversation file Partitions. Files are
  stored per peer, AES-256-GCM encrypted with the vault key when a PIN is
  set, with a small index per conversation.

## Building installers

See `packaging/README.md`. One PyInstaller spec per OS:

```bash
./packaging/build-mac.sh
./packaging/build-win.sh
./packaging/build-linux.sh
```
