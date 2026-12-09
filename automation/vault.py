"""Zero-Leak Secure Credentials Store (`keyring` native priority + `AES-256-GCM` local vault fallback).

Security Red Lines:
  1. Prefer native OS keychain (`keyring` -> Windows Credential Manager / macOS Keychain / SecretService).
  2. Automatically degrade to local `AES-256-GCM` encrypted file (`data/vault/credentials.vault.json`)
     with `credential_id` bound as AEAD Associated Data (AAD) when no usable OS keychain is present.
  3. Plaintext passwords NEVER enter SQLite, API responses, logs, traces, or any LLM prompt.
  4. `retrieve_secret_for_executor` rejects any non-executor caller (e.g. API serializers or LLM tools).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import threading
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from settings import VAULT_DIR

VaultBackendType = Literal["keyring", "aes256gcm_file"]

KEYRING_SERVICE_NAME = "destudy-agent.v3.credentials"
_ALLOWED_EXECUTOR_CALLERS = frozenset(
    {
        "playwright_adapter",
        "playwright_runner",
        "imap_poller",
        "status_poller",
        "vault_selftest_executor",
    }
)


class SecretRedactor:
    """In-memory defense-in-depth redactor ensuring known secrets never leak to logs or traces."""

    placeholder = "[REDACTED_CREDENTIAL]"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._secrets: set[str] = set()

    def register(self, secret: str | None) -> None:
        if not secret:
            return
        s = str(secret)
        # Only register non-trivial strings (>= 4 chars) to avoid corrupting normal punctuation
        if len(s.strip()) >= 4:
            with self._lock:
                self._secrets.add(s)
                if s.strip() != s:
                    self._secrets.add(s.strip())

    def unregister(self, secret: str | None) -> None:
        if not secret:
            return
        with self._lock:
            self._secrets.discard(str(secret))
            self._secrets.discard(str(secret).strip())

    def clear(self) -> None:
        with self._lock:
            self._secrets.clear()

    def scrub_text(self, text: str) -> str:
        if not text:
            return text
        with self._lock:
            if not self._secrets:
                return text
            active = sorted(self._secrets, key=len, reverse=True)
        out = text
        for sec in active:
            if sec and sec in out:
                out = out.replace(sec, self.placeholder)
        return out

    def scrub_obj(self, obj: Any) -> Any:
        with self._lock:
            if not self._secrets:
                return obj
        if isinstance(obj, str):
            return self.scrub_text(obj)
        if isinstance(obj, dict):
            return {k: self.scrub_obj(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.scrub_obj(x) for x in obj]
        if isinstance(obj, tuple):
            return tuple(self.scrub_obj(x) for x in obj)
        return obj


SECRET_REDACTOR = SecretRedactor()


class CredentialRedactingLogFilter(logging.Filter):
    """Logging filter attached to application loggers to scrub registered secrets automatically."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str):
                record.msg = SECRET_REDACTOR.scrub_text(record.msg)
            if record.args:
                record.args = SECRET_REDACTOR.scrub_obj(record.args)
        except Exception:
            pass
        return True


def install_log_redaction_filter() -> None:
    flt = CredentialRedactingLogFilter()
    for logger_name in ("", "uvicorn", "uvicorn.error", "uvicorn.access", "destudy"):
        lg = logging.getLogger(logger_name)
        if not any(isinstance(f, CredentialRedactingLogFilter) for f in lg.filters):
            lg.addFilter(flt)


install_log_redaction_filter()


class CredentialSecretBackend(ABC):
    backend_name: VaultBackendType

    @abstractmethod
    def is_available(self) -> bool:
        ...

    @abstractmethod
    def set_secret(self, credential_id: str, secret: str) -> None:
        ...

    @abstractmethod
    def get_secret(self, credential_id: str) -> str | None:
        ...

    @abstractmethod
    def delete_secret(self, credential_id: str) -> bool:
        ...


class KeyringVaultBackend(CredentialSecretBackend):
    """OS Native Keychain backend (Windows Credential Manager / macOS Keychain / SecretService)."""

    backend_name: VaultBackendType = "keyring"

    def __init__(self, service_name: str = KEYRING_SERVICE_NAME, keyring_impl: Any = None) -> None:
        self.service_name = service_name
        self._keyring_impl = keyring_impl

    def _resolve_backend(self) -> Any | None:
        if self._keyring_impl is not None:
            return self._keyring_impl
        try:
            import keyring

            kr = keyring.get_keyring()
        except Exception:
            return None
        if kr is None:
            return None
        cls_qual = f"{kr.__class__.__module__}.{kr.__class__.__qualname__}".lower()
        if any(bad in cls_qual for bad in ("fail", "null")):
            return None
        # Priority <= 0 in python-keyring signals an unusable/uninitialized backend
        prio = getattr(kr, "priority", 1)
        try:
            if float(prio) <= 0:
                return None
        except Exception:
            pass
        return kr

    def is_available(self) -> bool:
        kr = self._resolve_backend()
        if kr is None:
            return False
        try:
            # Non-destructive read probe to verify the OS keyring daemon/unlock state responds
            kr.get_password(self.service_name, "__destudy_probe_nonexistent__")
            return True
        except Exception:
            return False

    def set_secret(self, credential_id: str, secret: str) -> None:
        kr = self._resolve_backend()
        if kr is None:
            raise RuntimeError("Native OS keyring is not available")
        kr.set_password(self.service_name, credential_id, secret)

    def get_secret(self, credential_id: str) -> str | None:
        kr = self._resolve_backend()
        if kr is None:
            return None
        return kr.get_password(self.service_name, credential_id)

    def delete_secret(self, credential_id: str) -> bool:
        kr = self._resolve_backend()
        if kr is None:
            return False
        existing = kr.get_password(self.service_name, credential_id)
        if existing is None:
            return False
        try:
            kr.delete_password(self.service_name, credential_id)
            return True
        except Exception:
            return False


def _try_restrict_posix_permissions(path: Path, mode: int) -> None:
    """Apply restrictive 0o600 / 0o700 permissions on POSIX; no-op safely on Windows (`nt`)."""
    if os.name == "posix":
        try:
            os.chmod(path, mode)
        except OSError:
            pass


class AesGcmFileVaultBackend(CredentialSecretBackend):
    """Local `AES-256-GCM` AEAD encrypted vault file with per-entry 96-bit nonce and `credential_id` AAD."""

    backend_name: VaultBackendType = "aes256gcm_file"

    def __init__(
        self,
        vault_dir: Path = VAULT_DIR,
        *,
        passphrase: str | None = None,
    ) -> None:
        self.vault_dir = Path(vault_dir)
        self.vault_file = self.vault_dir / "credentials.vault.json"
        self.master_key_file = self.vault_dir / ".master.key"
        self._explicit_passphrase = passphrase
        self._lock = threading.RLock()

    def is_available(self) -> bool:
        return True

    def _ensure_vault_dir(self) -> None:
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        _try_restrict_posix_permissions(self.vault_dir, 0o700)

    def _effective_passphrase(self) -> str:
        if self._explicit_passphrase is not None:
            return self._explicit_passphrase
        return os.getenv("DESTUDY_VAULT_PASSPHRASE", "").strip()

    def _load_raw_store(self) -> dict[str, Any]:
        if not self.vault_file.exists():
            return {"version": 1, "kdf": "master_key", "salt_b64": "", "entries": {}}
        raw = json.loads(self.vault_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("entries"), dict):
            raise ValueError("Corrupted encrypted credentials vault format")
        return raw

    def _atomic_write_store(self, data: dict[str, Any]) -> None:
        self._ensure_vault_dir()
        tmp_file = self.vault_dir / f".vault.{uuid.uuid4().hex[:10]}.tmp"
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        tmp_file.write_text(payload, encoding="utf-8")
        _try_restrict_posix_permissions(tmp_file, 0o600)
        os.replace(tmp_file, self.vault_file)
        _try_restrict_posix_permissions(self.vault_file, 0o600)

    def _resolve_aes256_key(self, store_doc: dict[str, Any]) -> bytes:
        self._ensure_vault_dir()
        passphrase = self._effective_passphrase()
        if passphrase:
            salt_b64 = str(store_doc.get("salt_b64") or "")
            if salt_b64:
                salt = base64.b64decode(salt_b64)
            else:
                salt = secrets.token_bytes(16)
                store_doc["salt_b64"] = base64.b64encode(salt).decode("ascii")
            store_doc["kdf"] = "scrypt"
            kdf = Scrypt(salt=salt, length=32, n=2**14, r=8, p=1)
            return kdf.derive(passphrase.encode("utf-8"))

        store_doc["kdf"] = "master_key"
        if self.master_key_file.exists():
            key_bytes = base64.b64decode(self.master_key_file.read_text(encoding="ascii").strip())
            if len(key_bytes) != 32:
                raise ValueError("Invalid .master.key length; expected 32 bytes for AES-256-GCM")
            return key_bytes

        fresh_key = secrets.token_bytes(32)
        tmp_key = self.vault_dir / f".master.{uuid.uuid4().hex[:8]}.tmp"
        tmp_key.write_text(base64.b64encode(fresh_key).decode("ascii"), encoding="ascii")
        _try_restrict_posix_permissions(tmp_key, 0o600)
        os.replace(tmp_key, self.master_key_file)
        _try_restrict_posix_permissions(self.master_key_file, 0o600)
        return fresh_key

    def set_secret(self, credential_id: str, secret: str) -> None:
        if not credential_id or not secret:
            raise ValueError("credential_id and secret must be non-empty")
        with self._lock:
            doc = self._load_raw_store()
            key = self._resolve_aes256_key(doc)
            nonce = secrets.token_bytes(12)
            aad = credential_id.encode("utf-8")
            ct = AESGCM(key).encrypt(nonce, secret.encode("utf-8"), aad)
            doc["entries"][credential_id] = {
                "alg": "AES-256-GCM",
                "nonce_b64": base64.b64encode(nonce).decode("ascii"),
                "ct_b64": base64.b64encode(ct).decode("ascii"),
                "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            self._atomic_write_store(doc)

    def get_secret(self, credential_id: str) -> str | None:
        with self._lock:
            if not self.vault_file.exists():
                return None
            doc = self._load_raw_store()
            entry = doc["entries"].get(credential_id)
            if not isinstance(entry, dict):
                return None
            key = self._resolve_aes256_key(doc)
            nonce = base64.b64decode(entry["nonce_b64"])
            ct = base64.b64decode(entry["ct_b64"])
            pt = AESGCM(key).decrypt(nonce, ct, credential_id.encode("utf-8"))
            return pt.decode("utf-8")

    def delete_secret(self, credential_id: str) -> bool:
        with self._lock:
            if not self.vault_file.exists():
                return False
            doc = self._load_raw_store()
            removed = doc["entries"].pop(credential_id, None)
            if removed is None:
                return False
            self._atomic_write_store(doc)
            return True


class CompositeCredentialVault:
    """Unified Credential Vault: prefers OS `keyring`, auto-degrades to `AES-256-GCM` file vault."""

    def __init__(
        self,
        *,
        keyring_backend: KeyringVaultBackend | None = None,
        file_backend: AesGcmFileVaultBackend | None = None,
        mode: Literal["auto", "keyring", "aes256gcm_file"] | None = None,
    ) -> None:
        self.keyring_backend = keyring_backend or KeyringVaultBackend()
        self.file_backend = file_backend or AesGcmFileVaultBackend()
        env_mode = os.getenv("DESTUDY_VAULT_BACKEND", "auto").strip().lower()
        resolved_mode = mode or (env_mode if env_mode in ("auto", "keyring", "aes256gcm_file") else "auto")
        self.mode: str = resolved_mode

    def active_backend_name(self) -> VaultBackendType:
        if self.mode == "aes256gcm_file":
            return "aes256gcm_file"
        if self.keyring_backend.is_available():
            return "keyring"
        return "aes256gcm_file"

    def probe_status(self) -> dict[str, Any]:
        active = self.active_backend_name()
        return {
            "active_backend": active,
            "mode": self.mode,
            "keyring_available": self.keyring_backend.is_available(),
            "encryption": "OS Native Keychain" if active == "keyring" else "AES-256-GCM (96-bit Nonce + AAD)",
        }

    def store_secret(self, credential_id: str, secret: str) -> VaultBackendType:
        if not secret or not secret.strip():
            raise ValueError("Secret cannot be empty")
        SECRET_REDACTOR.register(secret)

        if self.mode != "aes256gcm_file" and self.keyring_backend.is_available():
            try:
                self.keyring_backend.set_secret(credential_id, secret)
                # Ensure no stale fallback copy remains if previously degraded
                self.file_backend.delete_secret(credential_id)
                return "keyring"
            except Exception:
                if self.mode == "keyring":
                    raise
                # Automatic degradation when OS keyring fails mid-flight (e.g. locked headless session)

        self.file_backend.set_secret(credential_id, secret)
        return "aes256gcm_file"

    def retrieve_secret_for_executor(
        self,
        credential_id: str,
        *,
        caller: str,
        backend_hint: str | None = None,
    ) -> str | None:
        """Strictly gated secret reader reserved ONLY for browser/IMAP executors (never API or LLM)."""
        if caller not in _ALLOWED_EXECUTOR_CALLERS:
            raise PermissionError(
                f"Caller {caller!r} is strictly forbidden from reading plaintext credentials. "
                "Credentials may only be injected directly inside authorized Playwright/IMAP executors."
            )

        secret: str | None = None
        if backend_hint == "aes256gcm_file":
            secret = self.file_backend.get_secret(credential_id)
        elif backend_hint == "keyring":
            if self.keyring_backend.is_available():
                secret = self.keyring_backend.get_secret(credential_id)
            if secret is None:
                secret = self.file_backend.get_secret(credential_id)
        else:
            if self.mode != "aes256gcm_file" and self.keyring_backend.is_available():
                secret = self.keyring_backend.get_secret(credential_id)
            if secret is None:
                secret = self.file_backend.get_secret(credential_id)

        if secret:
            SECRET_REDACTOR.register(secret)
        return secret

    def has_secret(self, credential_id: str, *, backend_hint: str | None = None) -> bool:
        val = self.retrieve_secret_for_executor(
            credential_id,
            caller="vault_selftest_executor",
            backend_hint=backend_hint,
        )
        return bool(val)

    def delete_secret(self, credential_id: str, *, backend_hint: str | None = None) -> bool:
        deleted_kr = False
        if backend_hint != "aes256gcm_file" and self.keyring_backend.is_available():
            try:
                deleted_kr = self.keyring_backend.delete_secret(credential_id)
            except Exception:
                deleted_kr = False
        deleted_file = self.file_backend.delete_secret(credential_id)
        return bool(deleted_kr or deleted_file)


_vault_singleton: CompositeCredentialVault | None = None


def get_credential_vault() -> CompositeCredentialVault:
    global _vault_singleton
    if _vault_singleton is None:
        _vault_singleton = CompositeCredentialVault()
    return _vault_singleton
