"""Encrypted chat archive (SQLite).

Chat history is session-scoped (in memory). Optionally, each 1:1
conversation is also written to a local SQLite database so either side
can pull the conversation back after a restart.

Storage:
    archive/archive.db

Every message row stores the full envelope as JSON, AES-256-GCM
encrypted with the vault key (or plaintext when the user skipped the
PIN — same tradeoff as the vault). The peer fingerprint and timestamp
are plain columns for querying; the fingerprint is a public identifier,
not a secret.

Each message carries a globally unique id (``Envelope.id``). Appending
is a dedup by that id, so the same message is never stored twice — the
foundation for future multi-device sync.

Legacy per-peer JSON archive files (``archive/<fingerprint>.json``) are
migrated into the database automatically on first open, then removed.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from ..protocol.messages import new_message_id
from .crypto import aes_gcm_decrypt, aes_gcm_encrypt, b64_decode
from .paths import archive_dir

DB_FILENAME = "archive.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    peer TEXT NOT NULL,
    ts REAL NOT NULL,
    data BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_peer_ts ON messages(peer, ts);
CREATE TABLE IF NOT EXISTS sync_events (
    event_id TEXT PRIMARY KEY,
    peer TEXT NOT NULL,
    ts REAL NOT NULL,
    data BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_deliveries (
    event_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    PRIMARY KEY (event_id, device_id)
);
CREATE INDEX IF NOT EXISTS idx_sync_deliveries_device
    ON sync_deliveries(device_id, event_id);
CREATE TABLE IF NOT EXISTS sync_seen (
    event_id TEXT PRIMARY KEY
);
"""


class Archive:
    def __init__(self, key: bytes | None, directory: Path | None = None) -> None:
        self._key = key
        self._dir = directory or archive_dir()
        self._dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            self._dir / DB_FILENAME, check_same_thread=False
        )
        self._conn.executescript(_SCHEMA)
        self._conn.execute(
            "INSERT OR IGNORE INTO sync_seen (event_id) "
            "SELECT id FROM messages"
        )
        self._conn.commit()
        self._migrate_legacy_json()

    # -- public API ---------------------------------------------------------

    def load(self, peer_fingerprint_display: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data FROM messages WHERE peer = ? ORDER BY ts, rowid",
                (peer_fingerprint_display,),
            ).fetchall()
        out: list[dict] = []
        for (blob,) in rows:
            doc = self._decrypt(blob)
            if doc is None:
                return []  # wrong key / corrupt — treat as empty (old behavior)
            out.append(doc)
        return out

    def append(self, peer_fingerprint_display: str, envelope: dict) -> bool:
        """Store one envelope; return False when its ID was already stored."""
        msg_id = envelope.get("id") or new_message_id()
        ts = float(envelope.get("ts", 0.0))
        blob = self._encrypt(json.dumps(envelope, sort_keys=True).encode("utf-8"))
        with self._lock:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO messages (id, peer, ts, data) "
                "VALUES (?, ?, ?, ?)",
                (msg_id, peer_fingerprint_display, ts, blob),
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO sync_seen (event_id) VALUES (?)",
                (msg_id,),
            )
            self._conn.commit()
        return cursor.rowcount > 0

    def mark_sync_seen(self, event_id: str) -> bool:
        """Remember a message ID even when local history archiving is off."""
        with self._lock:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO sync_seen (event_id) VALUES (?)",
                (event_id,),
            )
            self._conn.commit()
        return cursor.rowcount > 0

    def queue_sync_event(
        self,
        peer_fingerprint_display: str,
        envelope: dict,
        device_ids: list[str],
        exclude_device_id: str | None = None,
    ) -> None:
        """Persist an encrypted event and its per-device pending deliveries."""
        event_id = envelope.get("id")
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("sync event is missing its message ID")
        recipients = {
            device_id
            for device_id in device_ids
            if device_id and device_id != exclude_device_id
        }
        if not recipients:
            return
        ts = float(envelope.get("ts", 0.0))
        blob = self._encrypt(json.dumps(envelope, sort_keys=True).encode("utf-8"))
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO sync_events (event_id, peer, ts, data) "
                "VALUES (?, ?, ?, ?)",
                (event_id, peer_fingerprint_display, ts, blob),
            )
            self._conn.executemany(
                "INSERT OR IGNORE INTO sync_deliveries (event_id, device_id) "
                "VALUES (?, ?)",
                [(event_id, device_id) for device_id in recipients],
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO sync_seen (event_id) VALUES (?)",
                (event_id,),
            )
            self._conn.commit()

    def pending_sync_events(self, device_id: str) -> list[dict]:
        """Return queued event envelopes awaiting acknowledgement by a device."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT e.event_id, e.peer, e.data "
                "FROM sync_events e JOIN sync_deliveries d "
                "ON d.event_id = e.event_id "
                "WHERE d.device_id = ? ORDER BY e.ts, e.rowid",
                (device_id,),
            ).fetchall()
        events = []
        for event_id, peer, blob in rows:
            envelope = self._decrypt(blob)
            if envelope is None:
                raise RuntimeError(
                    f"could not decrypt pending sync event {event_id}"
                )
            events.append(
                {"event_id": event_id, "peer": peer, "envelope": envelope}
            )
        return events

    def pending_sync_count(self, device_id: str) -> int:
        """Return the number of unacknowledged deliveries for one mirror."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM sync_deliveries WHERE device_id = ?",
                (device_id,),
            ).fetchone()
        return int(row[0])

    def acknowledge_sync_event(self, device_id: str, event_id: str) -> None:
        """Remove one delivery after the mirror has confirmed receipt."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM sync_deliveries WHERE event_id = ? AND device_id = ?",
                (event_id, device_id),
            )
            self._conn.execute(
                "DELETE FROM sync_events WHERE event_id = ? "
                "AND NOT EXISTS (SELECT 1 FROM sync_deliveries "
                "WHERE sync_deliveries.event_id = sync_events.event_id)",
                (event_id,),
            )
            self._conn.commit()

    def revoke_sync_device(self, device_id: str) -> None:
        """Drop queued deliveries for a mirror removed from the local roster."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM sync_deliveries WHERE device_id = ?", (device_id,)
            )
            self._conn.execute(
                "DELETE FROM sync_events WHERE NOT EXISTS "
                "(SELECT 1 FROM sync_deliveries "
                "WHERE sync_deliveries.event_id = sync_events.event_id)"
            )
            self._conn.commit()

    def clear(self, peer_fingerprint_display: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM messages WHERE peer = ?",
                (peer_fingerprint_display,),
            )
            self._conn.commit()

    def list_files(self) -> dict[str, list[dict]]:
        """All archived conversations: {peer_fingerprint_display: [envelope, ...]}."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT peer, data FROM messages ORDER BY peer, ts, rowid"
            ).fetchall()
        out: dict[str, list[dict]] = {}
        for peer, blob in rows:
            doc = self._decrypt(blob)
            if doc is None:
                continue
            out.setdefault(peer, []).append(doc)
        return out

    def import_messages(
        self, peer_fingerprint_display: str, messages: list[dict]
    ) -> None:
        """Bulk-import envelopes for a peer (used by bundle import)."""
        for msg in messages:
            self.append(peer_fingerprint_display, msg)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- internals ------------------------------------------------------------

    def _encrypt(self, plaintext: bytes) -> bytes:
        if self._key is not None:
            return aes_gcm_encrypt(self._key, plaintext)
        return plaintext

    def _decrypt(self, blob: bytes) -> dict | None:
        try:
            raw = (
                aes_gcm_decrypt(self._key, blob)
                if self._key is not None
                else blob
            )
            return json.loads(raw)
        except Exception:
            return None

    def _migrate_legacy_json(self) -> None:
        """Import legacy per-peer JSON archive files, then remove them."""
        for path in sorted(self._dir.glob("*.json")):
            fp_display = path.stem.replace("_", " ")
            try:
                raw = path.read_bytes()
                if self._key is not None:
                    doc = json.loads(
                        aes_gcm_decrypt(self._key, b64_decode(raw.decode("ascii")))
                    )
                else:
                    doc = json.loads(raw)
            except Exception:
                continue  # unreadable (wrong key or corrupt) — leave the file
            if doc.get("version") != 1:
                continue
            messages = doc.get("messages", [])
            for msg in messages:
                self.append(fp_display, msg)
            if messages:
                path.unlink()
