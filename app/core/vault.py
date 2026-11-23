"""Vault: local storage for identity, peers, and settings.

The vault file lives in the platform app-data directory
(``~/.config/handshake/vault.json`` etc.). When a PIN is set, the payload
is AES-256-GCM encrypted with a key derived from the PIN (argon2id +
HKDF). When the user skips the PIN, the payload is stored in plaintext
and the app warns the user at onboarding.
"""

from __future__ import annotations

import binascii
import json
import math
import os
import secrets
import string
import time
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
)

from .crypto import (
    VaultError,
    aes_gcm_decrypt,
    aes_gcm_encrypt,
    b64_decode,
    b64_encode,
    derive_vault_key,
    fingerprint_parse,
)
from .identity import Identity, PeerIdentity

VAULT_VERSION = 1
BUNDLE_VERSION = 1
# Default listen port. Override with HANDSHAKE_PORT (useful for running a
# second instance on the same machine, e.g. for local two-user testing).
DEFAULT_LISTEN_PORT = int(os.environ.get("HANDSHAKE_PORT", "41337"))


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


def generate_mirror_key() -> str:
    """Generate a 160-bit pairing key suitable for out-of-band entry."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
    groups = [
        "".join(secrets.choice(alphabet) for _ in range(4))
        for _ in range(8)
    ]
    return "MIRROR-" + "-".join(groups)


def new_device_id() -> str:
    """Generate an installation identifier independent of the chat identity."""
    return secrets.token_hex(16)


def _validate_chat_partition_settings(value: object) -> dict[str, dict]:
    if not isinstance(value, dict):
        raise ValueError("invalid per-chat partition settings")
    validated: dict[str, dict] = {}
    for fingerprint, preferences in value.items():
        if not isinstance(fingerprint, str):
            raise ValueError("invalid per-chat partition fingerprint")
        try:
            fingerprint_parse(fingerprint)
        except ValueError as exc:
            raise ValueError("invalid per-chat partition fingerprint") from exc
        if not isinstance(preferences, dict):
            raise ValueError("invalid per-chat partition preference")
        enabled = preferences.get("enabled")
        quota_bytes = preferences.get("quota_bytes")
        retention_days = preferences.get("retention_days")
        if type(enabled) is not bool:
            raise ValueError("invalid per-chat partition enabled setting")
        if (
            type(quota_bytes) is not int
            or quota_bytes < 0
            or quota_bytes > 1024**5
        ):
            raise ValueError("invalid per-chat partition quota")
        if retention_days is not None and (
            type(retention_days) is not int
            or retention_days < 1
            or retention_days > 36500
        ):
            raise ValueError("invalid per-chat partition retention")
        validated[fingerprint] = {
            "enabled": enabled,
            "quota_bytes": quota_bytes,
            "retention_days": retention_days,
        }
    return validated


SHAREABLE_SETTINGS = frozenset({"archive_enabled"})


@dataclass
class Peer:
    """A configured peer: identity + transport + optional shared secret."""

    alias: str
    x25519_pub: bytes
    ed25519_pub: bytes
    host: str
    port: int
    psk: str | None = None  # shared secret (optional, recommended)

    @property
    def fingerprint(self) -> bytes:
        from .crypto import fingerprint_bytes

        return fingerprint_bytes(self.x25519_pub, self.ed25519_pub)

    @property
    def fingerprint_display(self) -> str:
        from .crypto import fingerprint_display

        return fingerprint_display(self.fingerprint)

    @property
    def transport(self) -> str:
        return f"{self.host}:{self.port}"

    def to_identity(self) -> PeerIdentity:
        return PeerIdentity(
            alias=self.alias,
            x25519_pub=self.x25519_pub,
            ed25519_pub=self.ed25519_pub,
        )

    def to_dict(self) -> dict:
        return {
            "alias": self.alias,
            "x25519_pub": b64_encode(self.x25519_pub),
            "ed25519_pub": b64_encode(self.ed25519_pub),
            "host": self.host,
            "port": self.port,
            "psk": self.psk,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Peer":
        return cls(
            alias=d["alias"],
            x25519_pub=b64_decode(d["x25519_pub"]),
            ed25519_pub=b64_decode(d["ed25519_pub"]),
            host=d["host"],
            port=int(d["port"]),
            psk=d.get("psk") or None,
        )


@dataclass
class TrustedMirror:
    device_id: str
    label: str
    fingerprint_display: str
    device_public_key: str = ""
    host: str = ""
    port: int = 0
    trusted_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "device_id": self.device_id,
            "label": self.label,
            "fingerprint_display": self.fingerprint_display,
            "device_public_key": self.device_public_key,
            "host": self.host,
            "port": self.port,
            "trusted_at": self.trusted_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "TrustedMirror":
        device_id = data["device_id"]
        device_public_key = data.get("device_public_key") or ""
        if (
            not isinstance(device_id, str)
            or len(device_id) != 32
            or any(
                character not in string.hexdigits.lower()
                for character in device_id
            )
        ):
            raise ValueError("invalid trusted mirror device ID")
        if device_public_key:
            if not isinstance(device_public_key, str):
                raise ValueError("invalid trusted mirror device key")
            try:
                public_key = b64_decode(device_public_key)
            except (binascii.Error, TypeError, ValueError) as exc:
                raise ValueError("invalid trusted mirror device key") from exc
            if len(public_key) != 32:
                raise ValueError("invalid trusted mirror device key")
        try:
            port = int(data.get("port", 0))
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid trusted mirror port") from exc
        if not 0 <= port <= 65535:
            raise ValueError("invalid trusted mirror port")
        return cls(
            device_id=device_id,
            label=str(data.get("label") or "Mirror device"),
            fingerprint_display=str(data.get("fingerprint_display") or ""),
            device_public_key=device_public_key,
            host=str(data.get("host") or ""),
            port=port,
            trusted_at=float(data.get("trusted_at", time.time())),
        )


@dataclass
class Settings:
    listen_port: int = DEFAULT_LISTEN_PORT
    archive_enabled: bool = True
    theme: str = "dark"
    # Address to advertise on the Identity Card (host others connect to).
    # Priority in best_address(): custom_url > public_ip > lan_ip.
    public_ip: str = ""
    lan_ip: str = ""
    custom_url: str = ""
    # Key used to authorize a device to mirror this one.
    mirror_pairing_key: str | None = None
    device_id: str = field(default_factory=new_device_id)
    device_signing_key: str = field(
        default_factory=lambda: secrets.token_hex(32)
    )
    trusted_mirrors: list[TrustedMirror] = field(default_factory=list)
    primary_device_id: str = ""
    shared_settings: list[str] = field(default_factory=list)
    shared_state_version: int = 0
    revoked_mirror_ids: list[str] = field(default_factory=list)
    presence_enabled: bool = False
    auto_connect_enabled: bool = False
    chat_archive_enabled: dict[str, bool] = field(default_factory=dict)
    chat_partition_settings: dict[str, dict] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.primary_device_id:
            self.primary_device_id = self.device_id

    @property
    def device_public_key(self) -> str:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )

        private_key = Ed25519PrivateKey.from_private_bytes(
            bytes.fromhex(self.device_signing_key)
        )
        return b64_encode(private_key.public_key().public_bytes_raw())

    def to_dict(self) -> dict:
        return {
            "listen_port": self.listen_port,
            "archive_enabled": self.archive_enabled,
            "theme": self.theme,
            "public_ip": self.public_ip,
            "lan_ip": self.lan_ip,
            "custom_url": self.custom_url,
            "mirror_pairing_key": self.mirror_pairing_key,
            "device_id": self.device_id,
            "device_signing_key": self.device_signing_key,
            "trusted_mirrors": [
                mirror.to_dict() for mirror in self.trusted_mirrors
            ],
            "primary_device_id": self.primary_device_id,
            "shared_settings": list(self.shared_settings),
            "shared_state_version": self.shared_state_version,
            "revoked_mirror_ids": list(self.revoked_mirror_ids),
            "presence_enabled": self.presence_enabled,
            "auto_connect_enabled": self.auto_connect_enabled,
            "chat_archive_enabled": dict(self.chat_archive_enabled),
            "chat_partition_settings": {
                fingerprint: dict(preferences)
                for fingerprint, preferences in self.chat_partition_settings.items()
            },
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Settings":
        mirrors = d.get("trusted_mirrors", [])
        if not isinstance(mirrors, list) or not all(
            isinstance(mirror, dict) for mirror in mirrors
        ):
            raise ValueError("invalid trusted mirror list")
        signing_key = d.get("device_signing_key") or secrets.token_hex(32)
        if (
            not isinstance(signing_key, str)
            or len(signing_key) != 64
            or any(character not in string.hexdigits for character in signing_key)
        ):
            raise ValueError("invalid device signing key")
        primary_device_id = d.get("primary_device_id")
        if primary_device_id is not None and (
            not isinstance(primary_device_id, str)
            or len(primary_device_id) != 32
            or any(
                character not in "0123456789abcdef"
                for character in primary_device_id
            )
        ):
            raise ValueError("invalid primary device ID")
        shared_settings = d.get("shared_settings", [])
        if (
            not isinstance(shared_settings, list)
            or not all(
                isinstance(name, str) and name in SHAREABLE_SETTINGS
                for name in shared_settings
            )
        ):
            raise ValueError("invalid shared settings")
        shared_state_version = d.get("shared_state_version", 0)
        if type(shared_state_version) is not int or shared_state_version < 0:
            raise ValueError("invalid shared state version")
        revoked_mirror_ids = d.get("revoked_mirror_ids", [])
        if (
            not isinstance(revoked_mirror_ids, list)
            or not all(
                isinstance(device_id, str)
                and len(device_id) == 32
                and all(
                    character in "0123456789abcdef"
                    for character in device_id
                )
                for device_id in revoked_mirror_ids
            )
        ):
            raise ValueError("invalid revoked mirror IDs")
        presence_enabled = d.get("presence_enabled", False)
        auto_connect_enabled = d.get("auto_connect_enabled", False)
        if type(presence_enabled) is not bool:
            raise ValueError("invalid presence setting")
        if type(auto_connect_enabled) is not bool:
            raise ValueError("invalid auto-connect setting")
        chat_archive_enabled = d.get("chat_archive_enabled", {})
        if not isinstance(chat_archive_enabled, dict):
            raise ValueError("invalid per-chat archive settings")
        for fingerprint, enabled in chat_archive_enabled.items():
            if not isinstance(fingerprint, str) or type(enabled) is not bool:
                raise ValueError("invalid per-chat archive setting")
            try:
                fingerprint_parse(fingerprint)
            except ValueError as exc:
                raise ValueError("invalid per-chat archive fingerprint") from exc
        chat_partition_settings = _validate_chat_partition_settings(
            d.get("chat_partition_settings", {})
        )
        device_id = d.get("device_id") or new_device_id()
        trusted_mirrors = [
            TrustedMirror.from_dict(mirror) for mirror in mirrors
        ]
        if primary_device_id is None:
            primary_device_id = next(
                (
                    mirror.device_id
                    for mirror in trusted_mirrors
                    if mirror.label == "Primary device"
                ),
                device_id,
            )
        return cls(
            listen_port=int(d.get("listen_port", DEFAULT_LISTEN_PORT)),
            archive_enabled=bool(d.get("archive_enabled", True)),
            theme=d.get("theme", "dark"),
            public_ip=d.get("public_ip", ""),
            lan_ip=d.get("lan_ip", ""),
            custom_url=d.get("custom_url", ""),
            mirror_pairing_key=d.get("mirror_pairing_key"),
            device_id=device_id,
            device_signing_key=signing_key,
            trusted_mirrors=trusted_mirrors,
            primary_device_id=primary_device_id,
            shared_settings=list(dict.fromkeys(shared_settings)),
            shared_state_version=shared_state_version,
            revoked_mirror_ids=list(dict.fromkeys(revoked_mirror_ids)),
            presence_enabled=presence_enabled,
            auto_connect_enabled=auto_connect_enabled,
            chat_archive_enabled=dict(chat_archive_enabled),
            chat_partition_settings=chat_partition_settings,
        )


# ---------------------------------------------------------------------------
# Vault
# ---------------------------------------------------------------------------


class Vault:
    """In-memory vault bound to a file on disk."""

    def __init__(
        self,
        path: Path,
        identity: Identity,
        peers: list[Peer],
        settings: Settings,
        has_pin: bool,
        salt: bytes | None,
        _key: bytes | None,
    ) -> None:
        self.path = path
        self.identity = identity
        self.peers = peers
        self.settings = settings
        self.has_pin = has_pin
        self._salt = salt
        self._key = _key  # None when PIN was skipped

    # -- lifecycle ---------------------------------------------------------

    @classmethod
    def create(
        cls,
        path: Path,
        identity: Identity,
        pin: str | None,
    ) -> "Vault":
        if path.exists():
            raise VaultError(f"vault already exists at {path}")
        salt = os.urandom(16) if pin else None
        key, salt = (derive_vault_key(pin, salt) if pin else (None, None))
        vault = cls(
            path=path,
            identity=identity,
            peers=[],
            settings=Settings(),
            has_pin=bool(pin),
            salt=salt,
            _key=key,
        )
        vault.save()
        return vault

    @classmethod
    def open(cls, path: Path, pin: str | None) -> "Vault":
        if not path.exists():
            raise VaultError(f"no vault at {path}")
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise VaultError(f"vault file is unreadable: {exc}") from None
        if doc.get("version") != VAULT_VERSION:
            raise VaultError("unsupported vault version")

        if doc.get("has_pin"):
            if not pin:
                raise VaultError("this vault is PIN-protected")
            salt = b64_decode(doc["salt"])
            key, _ = derive_vault_key(pin, salt)
            try:
                payload = aes_gcm_decrypt(key, b64_decode(doc["data"]))
            except Exception as exc:
                raise VaultError("wrong PIN or corrupt vault") from exc
        else:
            if pin:
                # A PIN was provided but the vault has none — accept it,
                # the vault simply isn't PIN-protected.
                pass
            key = None
            payload = json.dumps(doc["plain"]).encode("utf-8")

        data = json.loads(payload)
        identity = _identity_from_dict(data["identity"])
        peers = [Peer.from_dict(p) for p in data.get("peers", [])]
        settings_data = data.get("settings", {})
        settings = Settings.from_dict(settings_data)
        vault = cls(
            path=path,
            identity=identity,
            peers=peers,
            settings=settings,
            has_pin=bool(doc.get("has_pin")),
            salt=b64_decode(doc["salt"]) if doc.get("has_pin") else None,
            _key=key,
        )
        if (
            not settings_data.get("device_id")
            or not settings_data.get("device_signing_key")
            or not settings_data.get("primary_device_id")
        ):
            vault.save()
        return vault

    def save(self) -> None:
        data = {
            "identity": _identity_to_dict(self.identity),
            "peers": [p.to_dict() for p in self.peers],
            "settings": self.settings.to_dict(),
        }
        payload = json.dumps(data, sort_keys=True).encode("utf-8")
        if self._key is not None:
            assert self._salt is not None
            doc = {
                "version": VAULT_VERSION,
                "has_pin": True,
                "salt": b64_encode(self._salt),
                "data": b64_encode(aes_gcm_encrypt(self._key, payload)),
            }
        else:
            doc = {
                "version": VAULT_VERSION,
                "has_pin": False,
                "plain": data,
            }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    # -- export / import bundle --------------------------------------------

    def export_bundle(self, archive: dict[str, list[dict]] | None = None) -> str:
        """Full identity bundle (identity + peers + settings + chat history).

        When the vault is PIN-protected the payload is AES-256-GCM encrypted
        with the vault key, so the file is useless without the PIN. A
        PIN-less vault exports in plaintext (same tradeoff as the vault file).
        The active mirror pairing key is omitted; it is a one-time credential,
        not part of a device backup.
        """
        settings = self.settings.to_dict()
        settings["mirror_pairing_key"] = None
        settings["device_id"] = None
        settings["device_signing_key"] = None
        data = {
            "identity": _identity_to_dict(self.identity),
            "peers": [p.to_dict() for p in self.peers],
            "settings": settings,
            "archive": archive or {},
        }
        payload = json.dumps(data, sort_keys=True).encode("utf-8")
        if self._key is not None:
            assert self._salt is not None
            doc = {
                "magic": "HANDSHAKE-BUNDLE",
                "version": BUNDLE_VERSION,
                "encrypted": True,
                "salt": b64_encode(self._salt),
                "data": b64_encode(aes_gcm_encrypt(self._key, payload)),
            }
        else:
            doc = {
                "magic": "HANDSHAKE-BUNDLE",
                "version": BUNDLE_VERSION,
                "encrypted": False,
                "plain": data,
            }
        return json.dumps(doc, indent=2)

    @classmethod
    def import_bundle(
        cls,
        text: str,
        path: Path,
        pin: str | None,
        archive_dir: Path | None = None,
        replace: bool = False,
    ) -> "Vault":
        """Restore a vault (and its archive) from an exported bundle.

        Refuses to overwrite an existing vault unless ``replace`` is True
        (used by the add-device mirror, where the receiving device's
        throwaway identity is discarded). Returns the new Vault.

        The bundle is fully validated (and decrypted, if PIN-protected)
        *before* the existing vault is removed, so a wrong PIN or a
        corrupt file never destroys the current vault.
        """
        if path.exists() and not replace:
            raise VaultError(
                "a vault already exists here — delete it first to import"
            )

        # Validate and decrypt first — never touch the existing vault
        # until we know the bundle is good.
        try:
            doc = json.loads(text)
        except json.JSONDecodeError as exc:
            raise VaultError(f"not a valid bundle file: {exc}") from None
        if not isinstance(doc, dict):
            raise VaultError("not a Handshake bundle file")
        if doc.get("magic") != "HANDSHAKE-BUNDLE":
            raise VaultError("not a Handshake bundle file")
        if doc.get("version") != BUNDLE_VERSION:
            raise VaultError("unsupported bundle version")

        try:
            if doc.get("encrypted"):
                if not pin:
                    raise VaultError(
                        "this bundle is PIN-protected — enter the PIN"
                    )
                if not isinstance(doc.get("salt"), str) or not isinstance(
                    doc.get("data"), str
                ):
                    raise VaultError("invalid or corrupt bundle")
                salt = b64_decode(doc["salt"])
                key, _ = derive_vault_key(pin, salt)
                try:
                    payload = aes_gcm_decrypt(key, b64_decode(doc["data"]))
                except InvalidTag as exc:
                    raise VaultError("wrong PIN or corrupt bundle") from exc
            else:
                key = None
                payload = json.dumps(doc["plain"]).encode("utf-8")

            data = json.loads(payload)
            if not isinstance(data, dict):
                raise VaultError("invalid or corrupt bundle")
            identity_data = data["identity"]
            peers_data = data.get("peers", [])
            settings_data = data.get("settings", {})
            if not isinstance(settings_data, dict):
                raise VaultError("invalid or corrupt bundle")
            trusted_mirrors_data = settings_data.get("trusted_mirrors", [])
            archive = data.get("archive")
            if archive is None:
                archive = {}
            if (
                not isinstance(identity_data, dict)
                or not isinstance(peers_data, list)
                or not all(isinstance(peer, dict) for peer in peers_data)
                or not isinstance(trusted_mirrors_data, list)
                or not all(
                    isinstance(mirror, dict) for mirror in trusted_mirrors_data
                )
                or not isinstance(archive, dict)
                or not all(
                    isinstance(fp, str)
                    and isinstance(messages, list)
                    and all(
                        isinstance(message, dict)
                        and (
                            message.get("id") is None
                            or isinstance(message.get("id"), str)
                        )
                        and type(message.get("ts", 0.0)) in (int, float)
                        and math.isfinite(message.get("ts", 0.0))
                        for message in messages
                    )
                    for fp, messages in archive.items()
                )
            ):
                raise VaultError("invalid or corrupt bundle")

            identity = _identity_from_dict(identity_data)
            peers = [Peer.from_dict(peer) for peer in peers_data]
            settings = Settings.from_dict(settings_data)
            if not replace and not settings_data.get("device_id"):
                settings.primary_device_id = settings.device_id
        except VaultError:
            raise
        except (
            binascii.Error,
            KeyError,
            TypeError,
            UnicodeDecodeError,
            ValueError,
            OverflowError,
        ) as exc:
            raise VaultError("invalid or corrupt bundle") from exc

        # Bundle is valid — now safe to replace the existing vault.
        if path.exists():
            path.unlink()
            if archive_dir is not None:
                db = Path(archive_dir) / "archive.db"
                if db.exists():
                    db.unlink()

        vault = cls(
            path=path,
            identity=identity,
            peers=peers,
            settings=settings,
            has_pin=key is not None,
            salt=b64_decode(doc["salt"]) if doc.get("encrypted") else None,
            _key=key,
        )
        vault.save()

        # Restore the chat archive next to the vault.
        if archive:
            from .archive import Archive

            arch = Archive(key, archive_dir)
            for fp_display, messages in archive.items():
                arch.import_messages(fp_display, messages)
            arch.close()
        return vault

    # -- peers -------------------------------------------------------------

    def find_peer_by_fingerprint(self, fp: bytes) -> Peer | None:
        for peer in self.peers:
            if peer.fingerprint == fp:
                return peer
        return None

    def add_peer(self, peer: Peer) -> None:
        existing = self.find_peer_by_fingerprint(peer.fingerprint)
        if existing is not None:
            # Update transport/psk for an existing identity.
            existing.host = peer.host
            existing.port = peer.port
            existing.psk = peer.psk
            existing.alias = peer.alias
        else:
            self.peers.append(peer)
        self.save()

    def remove_peer(self, fingerprint: bytes) -> None:
        self.peers = [p for p in self.peers if p.fingerprint != fingerprint]
        self.save()

    # -- identity ----------------------------------------------------------

    def rotate_identity(self, new_identity: Identity) -> None:
        """Replace the identity with a fresh keypair (old keys wiped)."""
        self.identity = new_identity
        self.save()

    # -- settings ----------------------------------------------------------

    def update_settings(self, **kwargs) -> None:
        for k, v in kwargs.items():
            if not hasattr(self.settings, k):
                raise ValueError(f"unknown setting: {k}")
            if k in {
                "primary_device_id",
                "shared_state_version",
                "revoked_mirror_ids",
            }:
                raise ValueError(f"{k} is managed internally")
            if k == "shared_settings" and (
                not isinstance(v, list)
                or not all(
                    isinstance(name, str) and name in SHAREABLE_SETTINGS
                    for name in v
                )
            ):
                raise ValueError("invalid shared settings")
            if (
                k in {"presence_enabled", "auto_connect_enabled"}
                and type(v) is not bool
            ):
                raise ValueError(f"invalid {k}")
            if k == "chat_archive_enabled":
                if not isinstance(v, dict):
                    raise ValueError("invalid per-chat archive settings")
                for fingerprint, enabled in v.items():
                    if (
                        not isinstance(fingerprint, str)
                        or type(enabled) is not bool
                    ):
                        raise ValueError("invalid per-chat archive setting")
                    try:
                        fingerprint_parse(fingerprint)
                    except ValueError as exc:
                        raise ValueError(
                            "invalid per-chat archive fingerprint"
                        ) from exc
            if k == "chat_partition_settings":
                v = _validate_chat_partition_settings(v)
            setattr(
                self.settings,
                k,
                (
                    list(dict.fromkeys(v))
                    if k == "shared_settings"
                    else dict(v)
                    if k == "chat_archive_enabled"
                    else {
                        fingerprint: dict(preferences)
                        for fingerprint, preferences in v.items()
                    }
                    if k == "chat_partition_settings"
                    else v
                ),
            )
        self.save()


# ---------------------------------------------------------------------------
# (De)serialization of the identity (private keys)
# ---------------------------------------------------------------------------


def _identity_to_dict(identity: Identity) -> dict:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
    )
    from cryptography.hazmat.primitives.asymmetric.x25519 import (
        X25519PrivateKey,
    )

    x_priv = identity.x25519.private_bytes(
        Encoding.Raw, PrivateFormat.Raw, NoEncryption()
    )
    e_priv = identity.ed25519.private_bytes(
        Encoding.Raw, PrivateFormat.Raw, NoEncryption()
    )
    return {
        "alias": identity.alias,
        "x25519_priv": b64_encode(x_priv),
        "ed25519_priv": b64_encode(e_priv),
    }


def _identity_from_dict(d: dict) -> Identity:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
    )
    from cryptography.hazmat.primitives.asymmetric.x25519 import (
        X25519PrivateKey,
    )

    x_priv = X25519PrivateKey.from_private_bytes(b64_decode(d["x25519_priv"]))
    e_priv = Ed25519PrivateKey.from_private_bytes(b64_decode(d["ed25519_priv"]))
    return Identity(alias=d["alias"], x25519=x_priv, ed25519=e_priv)
