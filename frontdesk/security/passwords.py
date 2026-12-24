from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

_ph = PasswordHasher()
MIN_LEN = 10


def check_strength(pw: str) -> None:
    if len(pw) < MIN_LEN:
        raise ValueError(f"Password must be at least {MIN_LEN} characters.")
    if pw.lower() == pw or pw.isalpha() or pw.isdigit():
        raise ValueError("Use a mix of letters and numbers (and some capitals).")


def hash_password(pw: str) -> str:
    return _ph.hash(pw)


def verify_password(hashed: str, pw: str) -> bool:
    try:
        return _ph.verify(hashed, pw)
    except (VerificationError, InvalidHashError):
        return False
