from __future__ import annotations
import os
from pathlib import Path
from cryptography.fernet import Fernet
from app.config import SECRET_DIR


class LocalVault:
    """Encrypts sensitive JSON payloads at rest using a local Fernet key."""
    def __init__(self, key_path: Path | None = None):
        SECRET_DIR.mkdir(parents=True, exist_ok=True)
        self.key_path = key_path or (SECRET_DIR / "data.key")
        if not self.key_path.exists():
            key = Fernet.generate_key()
            fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(key)
        try:
            os.chmod(self.key_path, 0o600)
        except OSError:
            pass
        self.raw_key = self.key_path.read_bytes().strip()
        self.fernet = Fernet(self.raw_key)

    def encrypt(self, value: bytes) -> bytes:
        return self.fernet.encrypt(value)

    def decrypt(self, value: bytes) -> bytes:
        return self.fernet.decrypt(value)

    def pseudonym(self, value: bytes) -> str:
        # A stable, keyed pseudonym for NFC UID mapping; raw UID is not persisted.
        import hmac, hashlib
        key = self.raw_key
        return hmac.new(key, value, hashlib.sha256).hexdigest()
