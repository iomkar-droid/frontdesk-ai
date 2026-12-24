"""Signed session tokens (JWT) sent in an httpOnly cookie."""
import os
import time
from functools import lru_cache

import jwt

from frontdesk.settings import get_settings

COOKIE = "fd_session"
ALGO = "HS256"


@lru_cache
def _secret() -> str:
    p = get_settings().path(get_settings().jwt_secret_file)
    if not p.exists():
        raise RuntimeError(f"{p} missing. Run: frontdesk keygen")
    return p.read_text().strip()


def reset_secret_cache() -> None:
    _secret.cache_clear()


def write_jwt_secret(path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(os.urandom(48).hex())


def issue(user_id: int, token_version: int, session_id: str) -> str:
    now = int(time.time())
    return jwt.encode({"sub": str(user_id), "tv": token_version, "sid": session_id, "iat": now, "exp": now + get_settings().session_minutes * 60},
                      _secret(), algorithm=ALGO)


def read(token: str) -> dict | None:
    try:
        return jwt.decode(token, _secret(), algorithms=[ALGO])
    except jwt.PyJWTError:
        return None
