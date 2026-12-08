"""Personal access tokens: how AI tools authenticate to the MCP server.

Tokens are long random strings, so a plain SHA-256 is enough to store them
(a slow hash like bcrypt is for low-entropy passwords) and it allows a direct
indexed lookup. They are read-only by design: the MCP server exposes no tool
that changes data.
"""

import hashlib
import secrets
from datetime import timedelta

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.models import ApiToken, utcnow

TOKEN_PREFIX = "nhp_"
PREFIX_SHOWN = 12
MAX_ACTIVE_TOKENS = 10
# Avoids a database write on every MCP request; "last used" only needs minute precision.
LAST_USED_RESOLUTION = timedelta(minutes=1)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _active(query, now):
    return query.filter(
        ApiToken.revoked_at.is_(None),
        (ApiToken.expires_at.is_(None)) | (ApiToken.expires_at > now),
    )


def create_token(db: Session, user_id: str, name: str, expires_in_days: int | None) -> tuple[ApiToken, str]:
    """Create a token and return it with its plaintext, which is never stored."""
    now = utcnow()
    active = _active(db.query(ApiToken).filter(ApiToken.user_id == user_id), now).count()
    if active >= MAX_ACTIVE_TOKENS:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"You can have at most {MAX_ACTIVE_TOKENS} active tokens. Revoke one first.",
        )
    plaintext = TOKEN_PREFIX + secrets.token_urlsafe(32)
    token = ApiToken(
        user_id=user_id,
        name=name.strip(),
        token_hash=hash_token(plaintext),
        prefix=plaintext[:PREFIX_SHOWN],
        created_at=now,
        expires_at=now + timedelta(days=expires_in_days) if expires_in_days else None,
    )
    db.add(token)
    db.commit()
    db.refresh(token)
    return token, plaintext


def list_tokens(db: Session, user_id: str) -> list[ApiToken]:
    query = db.query(ApiToken).filter(ApiToken.user_id == user_id)
    return _active(query, utcnow()).order_by(ApiToken.created_at.desc()).all()


def revoke_token(db: Session, user_id: str, token_id: str) -> None:
    token = db.query(ApiToken).filter_by(id=token_id, user_id=user_id).first()
    if token is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Token not found")
    if token.revoked_at is None:
        token.revoked_at = utcnow()
        db.commit()


def verify_token(db: Session, plaintext: str) -> str | None:
    """Return the owner's user ID for a valid token, otherwise None."""
    if not plaintext.startswith(TOKEN_PREFIX):
        return None
    now = utcnow()
    token = _active(db.query(ApiToken).filter(ApiToken.token_hash == hash_token(plaintext)), now).first()
    if token is None:
        return None
    if token.last_used_at is None or now - token.last_used_at >= LAST_USED_RESOLUTION:
        token.last_used_at = now
        db.commit()
    return token.user_id
