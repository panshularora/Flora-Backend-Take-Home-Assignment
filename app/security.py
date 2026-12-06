import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt

from app import config


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(config.BCRYPT_ROUNDS)).decode()


def check_password(password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(password.encode(), password_hash.encode())


def make_token(user_id: int) -> str:
    now = datetime.now(timezone.utc)
    payload = {"sub": str(user_id), "iat": now, "exp": now + timedelta(minutes=config.JWT_TTL_MINUTES)}
    return jwt.encode(payload, config.JWT_SECRET, algorithm="HS256")


def user_id_from_token(token: str) -> int:
    """Raises jwt.PyJWTError if the token is invalid or expired."""
    payload = jwt.decode(token, config.JWT_SECRET, algorithms=["HS256"])
    return int(payload["sub"])


def new_device_key() -> str:
    # 256 bits of randomness, shown to the owner once and never stored.
    return secrets.token_urlsafe(32)


def hash_device_key(key: str) -> str:
    # A plain SHA-256 is enough here: the key is long and random, so it cannot be
    # brute-forced the way a human password can. It also allows lookup by hash.
    return hashlib.sha256(key.encode()).hexdigest()
