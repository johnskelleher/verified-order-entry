"""Authenticated encryption (AES-256-GCM) for local agent state files.

Wire format::

    b"VOASEAL1\\0" | 12-byte random nonce | ciphertext | 16-byte GCM tag

Associated Authenticated Data (AAD) binds the magic header and the lowercase
filename together, so copying one sealed state file over another (e.g., copying
an old cache over the processed-order ledger) fails tag verification.

Rollout modes:
- ``off``: reads and writes plain JSON (still decodes sealed files if a key is available).
- ``migrate``: reads both plain and sealed files; every write is sealed.
- ``enforce``: refuses plain files and tampered files with ``TamperedStateError``.

Threat model note:
This defends against accidental out-of-band edits or third-party local tools
modifying state files under the same OS user account. It does not defend
against an attacker who controls the OS account and extracts both the keychain
secret and the application pepper.
"""
from __future__ import annotations

import base64
import secrets
from typing import Any, Literal

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

SealMode = Literal["off", "migrate", "enforce"]

MAGIC = b"VOASEAL1\0"
NONCE_BYTES = 12
TAG_BYTES = 16
KEY_BYTES = 32
DEFAULT_KEYRING_SERVICE = "verifiable-order-agent"
DEFAULT_KEYRING_KEY_NAME = "state-seal-key-v1"
_HKDF_INFO = b"verifiable-order-agent state seal v1"
_DEFAULT_PEPPER = b"verifiable-order-agent-dev-pepper"


class TamperedStateError(RuntimeError):
    """Raised when a sealed state file fails authentication or mode policy."""


class StateSealer:
    """Seals and verifies state-file payloads using AES-256-GCM + HKDF."""

    def __init__(
        self,
        *,
        mode: SealMode = "off",
        root_key: bytes | None = None,
        pepper: bytes = _DEFAULT_PEPPER,
        keyring_backend: Any | None = None,
        service_name: str = DEFAULT_KEYRING_SERVICE,
        key_name: str = DEFAULT_KEYRING_KEY_NAME,
    ) -> None:
        if mode not in ("off", "migrate", "enforce"):
            raise ValueError(f"Unsupported seal mode: {mode}")
        self.mode: SealMode = mode
        self._pepper = pepper
        self._keyring = keyring_backend
        self._service_name = service_name
        self._key_name = key_name
        self._root_key = root_key

    def _resolve_root_key(self, *, create_if_missing: bool) -> bytes | None:
        if self._root_key is not None:
            if len(self._root_key) != KEY_BYTES:
                raise TamperedStateError("State seal root key must be 32 bytes.")
            return self._root_key

        if self._keyring is None:
            return None

        try:
            stored = self._keyring.get_password(self._service_name, self._key_name)
        except Exception as exc:
            raise TamperedStateError(f"Unable to read state seal key from keychain: {exc}") from exc

        if stored:
            try:
                decoded = base64.b64decode(stored.encode("ascii"), validate=True)
            except Exception as exc:
                raise TamperedStateError("Stored state seal key is malformed.") from exc
            if len(decoded) != KEY_BYTES:
                raise TamperedStateError("Stored state seal key has invalid length.")
            self._root_key = decoded
            return decoded

        if not create_if_missing:
            return None

        generated = secrets.token_bytes(KEY_BYTES)
        encoded = base64.b64encode(generated).decode("ascii")
        self._keyring.set_password(self._service_name, self._key_name, encoded)
        self._root_key = generated
        return generated

    def _derive_aead(self, *, create_if_missing: bool) -> AESGCM:
        root = self._resolve_root_key(create_if_missing=create_if_missing)
        if root is None:
            raise TamperedStateError(
                "State sealing key is unavailable; refusing to fabricate a new key."
            )
        derived = HKDF(
            algorithm=hashes.SHA256(),
            length=KEY_BYTES,
            salt=self._pepper,
            info=_HKDF_INFO,
        ).derive(root)
        return AESGCM(derived)

    @staticmethod
    def _aad(filename: str) -> bytes:
        clean = filename.strip().lower()
        if not clean:
            raise ValueError("filename is required for associated data binding")
        return MAGIC + clean.encode("utf-8")

    @staticmethod
    def is_sealed(raw: bytes) -> bool:
        return raw.startswith(MAGIC)

    def seal_bytes(self, plaintext: bytes, *, filename: str) -> bytes:
        if self.mode == "off":
            return plaintext
        aead = self._derive_aead(create_if_missing=True)
        nonce = secrets.token_bytes(NONCE_BYTES)
        ciphertext = aead.encrypt(nonce, plaintext, self._aad(filename))
        return MAGIC + nonce + ciphertext

    def unseal_bytes(self, raw: bytes, *, filename: str) -> bytes:
        if not self.is_sealed(raw):
            if self.mode == "enforce":
                raise TamperedStateError(
                    f"Plaintext state file '{filename}' refused under enforce mode."
                )
            return raw

        min_len = len(MAGIC) + NONCE_BYTES + TAG_BYTES
        if len(raw) < min_len:
            raise TamperedStateError(f"Sealed file '{filename}' is truncated.")

        aead = self._derive_aead(create_if_missing=False)
        nonce = raw[len(MAGIC) : len(MAGIC) + NONCE_BYTES]
        ciphertext = raw[len(MAGIC) + NONCE_BYTES :]
        try:
            return aead.decrypt(nonce, ciphertext, self._aad(filename))
        except InvalidTag as exc:
            raise TamperedStateError(
                f"Authentication tag mismatch for '{filename}' "
                "(file modified, wrong key, or swapped from another store)."
            ) from exc
