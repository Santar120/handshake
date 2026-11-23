"""Encrypted, per-conversation file partitions."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from .crypto import (
    aes_gcm_decrypt,
    aes_gcm_encrypt,
    fingerprint_display,
    fingerprint_parse,
)
from .paths import partition_dir

MAX_PARTITION_FILE_BYTES = 100 * 1024 * 1024


@dataclass(frozen=True)
class PartitionEntry:
    file_id: str
    name: str
    size: int
    sha256: str
    added_at: float


class PartitionQuotaExceeded(ValueError):
    def __init__(self, required_bytes: int, candidates: list[PartitionEntry]):
        super().__init__("partition quota would be exceeded")
        self.required_bytes = required_bytes
        self.candidates = candidates


class PartitionStore:
    """Stores files under a stable, opaque directory per peer."""

    def __init__(self, key: bytes | None, root: Path | None = None) -> None:
        self._key = key
        self._root = root or partition_dir()

    def list_files(
        self, peer_fingerprint: str, retention_days: int | None = None
    ) -> list[PartitionEntry]:
        peer_fingerprint = fingerprint_display(fingerprint_parse(peer_fingerprint))
        if retention_days is not None and retention_days < 0:
            raise ValueError("retention days must not be negative")
        directory = self._peer_dir(peer_fingerprint)
        entries = self._load_index(peer_fingerprint)
        if retention_days is not None:
            cutoff = time.time() - retention_days * 86400
            expired = [entry for entry in entries if entry.added_at < cutoff]
            if expired:
                entries = [entry for entry in entries if entry not in expired]
                self._save_index(peer_fingerprint, entries)
                for entry in expired:
                    (directory / f"{entry.file_id}.blob").unlink(missing_ok=True)
        return sorted(entries, key=lambda entry: (entry.added_at, entry.file_id))

    def required_evictions(
        self, peer_fingerprint: str, file_size: int, quota_bytes: int
    ) -> list[PartitionEntry]:
        if file_size < 0 or quota_bytes < 0:
            raise ValueError("file size and partition quota must not be negative")
        entries = self.list_files(peer_fingerprint)
        used = sum(entry.size for entry in entries)
        if file_size > quota_bytes:
            return entries
        candidates: list[PartitionEntry] = []
        for entry in entries:
            if used + file_size <= quota_bytes:
                break
            candidates.append(entry)
            used -= entry.size
        return candidates

    def add_file(
        self,
        peer_fingerprint: str,
        source: str | Path,
        quota_bytes: int,
        *,
        evict_ids: set[str] = frozenset(),
        retention_days: int | None = None,
    ) -> PartitionEntry:
        peer_fingerprint = fingerprint_display(fingerprint_parse(peer_fingerprint))
        path = Path(source)
        if not path.is_file():
            raise ValueError("the selected file does not exist")
        size = path.stat().st_size
        if size > MAX_PARTITION_FILE_BYTES:
            raise ValueError("file exceeds the 100 MiB partition limit")
        if quota_bytes < 0:
            raise ValueError("partition quota must not be negative")
        if retention_days is not None and retention_days < 0:
            raise ValueError("retention days must not be negative")

        entries = self.list_files(peer_fingerprint, retention_days)
        selected = [entry for entry in entries if entry.file_id in evict_ids]
        remaining = [entry for entry in entries if entry.file_id not in evict_ids]
        if sum(entry.size for entry in remaining) + size > quota_bytes:
            required = self.required_evictions(
                peer_fingerprint, size, quota_bytes
            )
            required_bytes = max(
                0, sum(entry.size for entry in remaining) + size - quota_bytes
            )
            raise PartitionQuotaExceeded(required_bytes, required)

        directory = self._peer_dir(peer_fingerprint)
        file_id = secrets.token_hex(16)
        data = path.read_bytes()
        if len(data) != size:
            raise OSError("file changed while it was being stored")
        digest = hashlib.sha256(data).hexdigest()
        encrypted = self._encrypt(
            peer_fingerprint, file_id, data
        )
        temp_path = directory / f".{file_id}.tmp"
        blob_path = directory / f"{file_id}.blob"
        temp_path.write_bytes(encrypted)
        os.replace(temp_path, blob_path)
        entry = PartitionEntry(file_id, path.name, size, digest, time.time())
        try:
            self._save_index(peer_fingerprint, remaining + [entry])
        except Exception:
            blob_path.unlink(missing_ok=True)
            raise
        for evicted in selected:
            (directory / f"{evicted.file_id}.blob").unlink(missing_ok=True)
        return entry

    def read_file(self, peer_fingerprint: str, file_id: str) -> bytes:
        peer_fingerprint = fingerprint_display(fingerprint_parse(peer_fingerprint))
        if not self._valid_file_id(file_id):
            raise ValueError("invalid partition file ID")
        entries = self._load_index(peer_fingerprint)
        if not any(entry.file_id == file_id for entry in entries):
            raise FileNotFoundError("file is not in this partition")
        blob = (self._peer_dir(peer_fingerprint) / f"{file_id}.blob").read_bytes()
        data = self._decrypt(peer_fingerprint, file_id, blob)
        if hashlib.sha256(data).hexdigest() != next(
            entry.sha256 for entry in entries if entry.file_id == file_id
        ):
            raise ValueError("partition file integrity check failed")
        return data

    def remove_file(self, peer_fingerprint: str, file_id: str) -> None:
        peer_fingerprint = fingerprint_display(fingerprint_parse(peer_fingerprint))
        if not self._valid_file_id(file_id):
            raise ValueError("invalid partition file ID")
        entries = self._load_index(peer_fingerprint)
        if not any(entry.file_id == file_id for entry in entries):
            raise FileNotFoundError("file is not in this partition")
        remaining = [entry for entry in entries if entry.file_id != file_id]
        self._save_index(peer_fingerprint, remaining)
        (self._peer_dir(peer_fingerprint) / f"{file_id}.blob").unlink(
            missing_ok=True
        )

    def _peer_dir(self, peer_fingerprint: str) -> Path:
        fingerprint = fingerprint_parse(peer_fingerprint)
        opaque_id = hashlib.sha256(fingerprint).hexdigest()
        directory = self._root / opaque_id
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _load_index(self, peer_fingerprint: str) -> list[PartitionEntry]:
        path = self._peer_dir(peer_fingerprint) / "index"
        if not path.exists():
            return []
        data = path.read_bytes()
        if self._key is not None:
            data = aes_gcm_decrypt(
                self._key, data, peer_fingerprint.encode("ascii")
            )
        document = json.loads(data)
        return [PartitionEntry(**item) for item in document]

    def _save_index(
        self, peer_fingerprint: str, entries: list[PartitionEntry]
    ) -> None:
        path = self._peer_dir(peer_fingerprint) / "index"
        payload = json.dumps(
            [entry.__dict__ for entry in entries], sort_keys=True
        ).encode("utf-8")
        if self._key is not None:
            payload = aes_gcm_encrypt(
                self._key, payload, peer_fingerprint.encode("ascii")
            )
        temp_path = path.with_suffix(".tmp")
        temp_path.write_bytes(payload)
        os.replace(temp_path, path)

    def _encrypt(self, peer_fingerprint: str, file_id: str, data: bytes) -> bytes:
        if self._key is None:
            return data
        return aes_gcm_encrypt(
            self._key, data, f"{peer_fingerprint}:{file_id}".encode("ascii")
        )

    def _decrypt(self, peer_fingerprint: str, file_id: str, data: bytes) -> bytes:
        if self._key is None:
            return data
        return aes_gcm_decrypt(
            self._key, data, f"{peer_fingerprint}:{file_id}".encode("ascii")
        )

    @staticmethod
    def _valid_file_id(file_id: str) -> bool:
        return (
            len(file_id) == 32
            and all(character in "0123456789abcdef" for character in file_id)
        )
