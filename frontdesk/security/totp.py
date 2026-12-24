"""Optional two-step login (authenticator app codes + one-time recovery codes)."""
import hashlib
import hmac
import json
import secrets
import time

import pyotp

from frontdesk.security.vault import get_vault

ISSUER = "FrontDesk AI"


def new_secret() -> str:
    return pyotp.random_base32()


def wrap(secret: str) -> bytes:
    return get_vault().provider.wrap(secret.encode())          # protected by the master key


def unwrap(blob: bytes) -> str:
    return get_vault().provider.unwrap(blob).decode()


def uri(secret: str, email: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name=ISSUER)


def qr_svg(setup_uri: str) -> str:
    """The setup QR code as an inline SVG, drawn on this server (the secret never goes to an outside QR service).
    Black on white so every phone scanner can read it, whatever the page theme."""
    import segno
    return segno.make(setup_uri, error="m").svg_inline(scale=4, border=2, dark="#000000", light="#ffffff")


def verify_step(secret: str, code: str, last_step: int | None) -> int | None:
    """Returns the matched 30-second step, or None. A step that was already used is refused (no replay)."""
    totp, now = pyotp.TOTP(secret), int(time.time() // 30)
    for step in (now - 1, now, now + 1):
        if step > (last_step or 0) and hmac.compare_digest(totp.at(step * 30), code):
            return step
    return None


def _hash(code: str) -> str:
    return hashlib.sha256(code.strip().lower().encode()).hexdigest()


def new_recovery_codes(n: int = 8) -> tuple[list[str], str]:
    codes = [secrets.token_hex(5) for _ in range(n)]
    return codes, json.dumps([_hash(c) for c in codes])


def _use_recovery(user, code: str) -> bool:
    hashes, h = json.loads(user.recovery_hashes or "[]"), _hash(code)
    match = next((x for x in hashes if hmac.compare_digest(x, h)), None)
    if match is None:
        return False
    hashes.remove(match)                                        # each recovery code works once
    user.recovery_hashes = json.dumps(hashes)
    return True


def check_code(user, code: str) -> bool:
    code = code.strip().replace(" ", "")
    if code.isdigit() and len(code) == 6 and user.totp_secret:
        step = verify_step(unwrap(user.totp_secret), code, user.totp_last_step)
        if step is not None:
            user.totp_last_step = step
            return True
        return False
    return _use_recovery(user, code)
