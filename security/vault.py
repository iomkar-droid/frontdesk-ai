"""Level 1 encryption: envelope encryption.

master key (key file, later a cloud KMS)  --wraps-->  one data key per company  --encrypts-->  that company's data.
A company's data key can't decrypt another company's rows. Rotating the master key only re-wraps the small data keys.
"""
import json
import os
import time
from pathlib import Path
from typing import Protocol

from cryptography.fernet import Fernet, MultiFernet
from sqlalchemy import select

from frontdesk.settings import get_settings


class KeyProvider(Protocol):
    def wrap(self, data_key: bytes) -> bytes: ...
    def unwrap(self, blob: bytes) -> bytes: ...


class FileKeyProvider:
    """Master keys in a local file, one per line, newest first. TODO paid tier: AwsKmsKeyProvider with the same two methods."""

    def __init__(self, path: Path):
        lines = [x.strip() for x in Path(path).read_text().splitlines() if x.strip()]
        if not lines:
            raise RuntimeError(f"Key file {path} is empty. Run: frontdesk keygen")
        self._mf = MultiFernet([Fernet(k) for k in lines])

    def wrap(self, data_key: bytes) -> bytes:
        return self._mf.encrypt(data_key)

    def unwrap(self, blob: bytes) -> bytes:
        return self._mf.decrypt(blob)

    def rewrap(self, blob: bytes) -> bytes:
        return self._mf.rotate(blob)


def write_key_file(path: Path, *, add: bool = False) -> None:
    """Create a key file (mode 600). With add=True, a new key is put first (rotation); old keys stay to read old data."""
    path = Path(path)
    new = Fernet.generate_key().decode()
    if path.exists() and not add:
        raise FileExistsError(f"{path} already exists. Refusing to overwrite (you would lose access to all data).")
    old = path.read_text() if path.exists() else ""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(new + "\n" + old)


class Vault:
    def __init__(self, provider: KeyProvider, loader, ttl: int = 300):
        self.provider, self.loader, self.ttl = provider, loader, ttl
        self._cache: dict[int, tuple[float, Fernet]] = {}

    def _fernet(self, company_id: int) -> Fernet:
        hit = self._cache.get(company_id)
        if hit and time.monotonic() - hit[0] < self.ttl:
            return hit[1]
        wrapped = self.loader(company_id)
        if wrapped is None:
            raise KeyError(f"no key for company {company_id}")
        f = Fernet(self.provider.unwrap(wrapped))
        self._cache[company_id] = (time.monotonic(), f)
        return f

    def prime(self, company_id: int, wrapped_key: bytes) -> None:
        """Cache a freshly created company key so it works before the creating transaction is committed."""
        self._cache[company_id] = (time.monotonic(), Fernet(self.provider.unwrap(wrapped_key)))

    def forget(self, company_id: int | None = None) -> None:
        self._cache.pop(company_id, None) if company_id else self._cache.clear()

    def encrypt(self, company_id: int, data: bytes | str) -> bytes:
        return self._fernet(company_id).encrypt(data.encode() if isinstance(data, str) else data)

    def decrypt(self, company_id: int, blob: bytes) -> bytes:
        return self._fernet(company_id).decrypt(blob)

    def enc_text(self, cid: int, text: str) -> bytes:
        return self.encrypt(cid, text)

    def dec_text(self, cid: int, blob: bytes | None) -> str:
        return self.decrypt(cid, blob).decode() if blob else ""

    def enc_json(self, cid: int, obj) -> bytes:
        return self.encrypt(cid, json.dumps(obj))

    def dec_json(self, cid: int, blob: bytes | None, default=None):
        return json.loads(self.decrypt(cid, blob)) if blob else default

    def new_wrapped_key(self) -> bytes:
        return self.provider.wrap(Fernet.generate_key())


_vault: Vault | None = None


def get_vault() -> Vault:
    global _vault
    if _vault is None:
        from frontdesk.db.base import new_session
        from frontdesk.db.models import Company

        def loader(cid: int):
            s = new_session()
            try:
                return s.scalar(select(Company.wrapped_key).where(Company.id == cid))
            finally:
                s.close()

        _vault = Vault(FileKeyProvider(get_settings().path(get_settings().key_file)), loader)
    return _vault


def reset_vault() -> None:
    global _vault
    _vault = None
