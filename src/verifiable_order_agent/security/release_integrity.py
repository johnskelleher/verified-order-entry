"""Ed25519-signed release manifest verification and fail-closed live gate.

Verifies:
1. Ed25519 signature over the canonical JSON manifest payload.
2. Manifest ``version`` matches the installed ``VERSION``.
3. SHA-256 digest of every tracked code and policy file matches the manifest.
4. No unmanifested ``.py`` file has been planted in code directories (blocks
   shadow-import hijacking such as dropping a malicious ``json.py`` beside code).

When verification fails, ``live_lock_reason`` returns a descriptive lock reason
that forces the agent to remain in sandbox mode rather than placing live orders.
"""
from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

MANIFEST_SCHEMA = "verifiable-order-agent-manifest/1"
MANIFEST_FILENAME = "release-manifest.json"
DEFAULT_CODE_SUFFIXES: tuple[str, ...] = (".py", ".js", ".html", ".css", ".json")
DEFAULT_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "runtime_data",
        "dist",
        "build",
        "node_modules",
    }
)


@dataclass(frozen=True)
class IntegrityReport:
    ok: bool
    version: str
    key_id: str = ""
    policy_digest: str = ""
    modified: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    planted_python: tuple[str, ...] = ()
    reason: str = ""
    checked_files: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "version": self.version,
            "key_id": self.key_id,
            "policy_digest": self.policy_digest,
            "modified": list(self.modified),
            "missing": list(self.missing),
            "planted_python": list(self.planted_python),
            "reason": self.reason,
            "checked_files": self.checked_files,
        }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def generate_signing_keypair() -> tuple[str, str, str]:
    """Generate an Ed25519 keypair returning ``(key_id, private_b64, public_b64)``."""
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key()
    priv_raw = private_key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    key_id = hashlib.sha256(pub_raw).hexdigest()[:16]
    return (
        key_id,
        base64.b64encode(priv_raw).decode("ascii"),
        base64.b64encode(pub_raw).decode("ascii"),
    )


def _canonical_payload_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )


def collect_tracked_files(
    app_root: Path,
    *,
    include_roots: Sequence[str] = ("src", "config"),
    code_suffixes: Sequence[str] = DEFAULT_CODE_SUFFIXES,
) -> dict[str, str]:
    """Hash all tracked files under ``include_roots`` relative to ``app_root``."""
    files: dict[str, str] = {}
    for rel_root in include_roots:
        base = app_root / rel_root
        if not base.exists():
            continue
        for candidate in sorted(base.rglob("*")):
            if not candidate.is_file():
                continue
            if any(part in DEFAULT_SKIP_DIRS for part in candidate.parts):
                continue
            if candidate.suffix.lower() not in code_suffixes:
                continue
            rel = candidate.relative_to(app_root).as_posix()
            files[rel] = sha256_file(candidate)
    return files


def sign_release_manifest(
    app_root: Path,
    *,
    version: str,
    key_id: str,
    private_key_b64: str,
    include_roots: Sequence[str] = ("src", "config"),
    policy_rel_path: str = "config/production-policy.json",
) -> dict[str, Any]:
    """Build and Ed25519-sign a release manifest for ``app_root``."""
    files = collect_tracked_files(app_root, include_roots=include_roots)
    policy_digest = files.get(policy_rel_path, "")
    payload: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "version": version,
        "key_id": key_id,
        "include_roots": list(include_roots),
        "policy_path": policy_rel_path,
        "policy_digest": policy_digest,
        "files": files,
    }
    priv_raw = base64.b64decode(private_key_b64.encode("ascii"), validate=True)
    private_key = Ed25519PrivateKey.from_private_bytes(priv_raw)
    signature = private_key.sign(_canonical_payload_bytes(payload))
    return {
        "payload": payload,
        "signature": base64.b64encode(signature).decode("ascii"),
    }


def verify_release_manifest(
    app_root: Path,
    *,
    manifest_data: Mapping[str, Any],
    expected_version: str,
    trusted_public_keys: Mapping[str, str],
) -> IntegrityReport:
    """Verify signature, version, file digests, and absence of planted Python files."""
    payload = manifest_data.get("payload")
    signature_b64 = manifest_data.get("signature")
    if not isinstance(payload, Mapping) or not isinstance(signature_b64, str):
        return IntegrityReport(
            ok=False, version=expected_version, reason="Manifest structure is invalid."
        )

    if payload.get("schema") != MANIFEST_SCHEMA:
        return IntegrityReport(
            ok=False, version=expected_version, reason="Unsupported manifest schema."
        )

    key_id = str(payload.get("key_id") or "")
    pub_b64 = trusted_public_keys.get(key_id)
    if not pub_b64:
        return IntegrityReport(
            ok=False,
            version=expected_version,
            key_id=key_id,
            reason=f"Signing key '{key_id}' is not in trusted keys.",
        )

    try:
        pub_raw = base64.b64decode(pub_b64.encode("ascii"), validate=True)
        sig_raw = base64.b64decode(signature_b64.encode("ascii"), validate=True)
        Ed25519PublicKey.from_public_bytes(pub_raw).verify(
            sig_raw, _canonical_payload_bytes(payload)
        )
    except (ValueError, InvalidSignature):
        return IntegrityReport(
            ok=False,
            version=expected_version,
            key_id=key_id,
            reason="Manifest Ed25519 signature verification failed.",
        )

    manifest_version = str(payload.get("version") or "")
    if manifest_version != expected_version:
        return IntegrityReport(
            ok=False,
            version=expected_version,
            key_id=key_id,
            reason=(
                f"Manifest version '{manifest_version}' does not match "
                f"installed version '{expected_version}'."
            ),
        )

    listed_files = payload.get("files")
    if not isinstance(listed_files, Mapping):
        return IntegrityReport(
            ok=False, version=expected_version, key_id=key_id, reason="Manifest files map invalid."
        )

    modified: list[str] = []
    missing: list[str] = []
    for rel_path, expected_hash in sorted(listed_files.items()):
        target = app_root / rel_path
        if not target.is_file():
            missing.append(rel_path)
            continue
        if sha256_file(target) != expected_hash:
            modified.append(rel_path)

    include_roots = payload.get("include_roots") or ["src", "config"]
    planted: list[str] = []
    for rel_root in include_roots:
        base = app_root / str(rel_root)
        if not base.exists():
            continue
        for py_file in sorted(base.rglob("*.py")):
            if any(part in DEFAULT_SKIP_DIRS for part in py_file.parts):
                continue
            rel = py_file.relative_to(app_root).as_posix()
            if rel not in listed_files:
                planted.append(rel)

    policy_rel = str(payload.get("policy_path") or "")
    policy_digest = ""
    if policy_rel and (app_root / policy_rel).is_file():
        policy_digest = sha256_file(app_root / policy_rel)

    problems: list[str] = []
    if missing:
        problems.append(f"missing files: {', '.join(missing[:5])}")
    if modified:
        problems.append(f"modified files: {', '.join(modified[:5])}")
    if planted:
        problems.append(f"unmanifested Python files: {', '.join(planted[:5])}")

    if problems:
        return IntegrityReport(
            ok=False,
            version=expected_version,
            key_id=key_id,
            policy_digest=policy_digest,
            modified=tuple(modified),
            missing=tuple(missing),
            planted_python=tuple(planted),
            checked_files=len(listed_files),
            reason="Release integrity failed — " + "; ".join(problems),
        )

    return IntegrityReport(
        ok=True,
        version=expected_version,
        key_id=key_id,
        policy_digest=policy_digest,
        checked_files=len(listed_files),
    )


@dataclass
class ReleaseIntegrityGate:
    """Caches manifest verification and exposes a fail-closed live-lock reason."""

    app_root: Path
    expected_version: str
    trusted_public_keys: Mapping[str, str]
    manifest_path: Path | None = None
    enforced: bool = False
    _last_report: IntegrityReport | None = field(default=None, init=False, repr=False)

    def check(self) -> IntegrityReport:
        mpath = self.manifest_path or (self.app_root / MANIFEST_FILENAME)
        if not mpath.is_file():
            report = IntegrityReport(
                ok=False,
                version=self.expected_version,
                reason=f"Signed release manifest not found at {mpath.name}.",
            )
            self._last_report = report
            return report

        try:
            raw = json.loads(mpath.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            report = IntegrityReport(
                ok=False,
                version=self.expected_version,
                reason=f"Release manifest could not be read: {exc}",
            )
            self._last_report = report
            return report

        report = verify_release_manifest(
            self.app_root,
            manifest_data=raw,
            expected_version=self.expected_version,
            trusted_public_keys=self.trusted_public_keys,
        )
        self._last_report = report
        return report

    def live_lock_reason(self) -> str | None:
        if not self.enforced:
            return None
        report = self.check()
        return None if report.ok else report.reason
