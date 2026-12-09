"""Encrypt secrets before they go into the database (the GitHub token, Step 21).

The key comes from OPSPILOT_SECRET_KEY (a Fernet key) or, if that is not set, from a file
`opspilot-secret.key` next to the database, created on first use and readable only by its owner.
Keep that file out of git (*.key is ignored) and back it up with the database: without it the stored
token cannot be read, and an admin simply connects GitHub again.

Make a key:  python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
"""
from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

KEY_FILE = "opspilot-secret.key"


class SecretBox:
    def __init__(self, key: bytes):
        self._f = Fernet(key)

    @classmethod
    def for_store(cls, db_path: str, env: dict | None = None) -> "SecretBox":
        env = os.environ if env is None else env
        key = (env.get("OPSPILOT_SECRET_KEY") or "").strip()
        if key:
            return cls(key.encode())
        if db_path == ":memory:":
            return cls(Fernet.generate_key())
        path = Path(db_path).resolve().parent / KEY_FILE
        if not path.exists():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(Fernet.generate_key())
        return cls(path.read_bytes().strip())

    def seal(self, text: str) -> str:
        return self._f.encrypt(text.encode()).decode()

    def open(self, sealed: str) -> str | None:
        """The secret, or None if it was sealed with another key."""
        try:
            return self._f.decrypt(sealed.encode()).decode()
        except (InvalidToken, ValueError):
            return None
