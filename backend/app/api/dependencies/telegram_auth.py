"""Authenticate staff using the permanent Telegram access key.

The key is checked against its SHA-256 digest in the existing users row.
No UserSession is created and no Telegram identity is persisted.
"""

import hashlib
import hmac

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.models.user import User


def get_telegram_staff_user(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> User:
    if authorization is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    scheme, _, raw_key = authorization.partition(" ")
    if scheme.lower() != "bearer" or not raw_key or " " in raw_key or len(raw_key) > 128:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    user = db.scalar(
        select(User).where(User.telegram_access_key_hash.is_not(None))
    )
    # Iterate over all provisioned keys so account existence is not exposed by
    # an early lookup. Compare every stored digest in constant time.
    matched_user = None
    candidates = db.scalars(
        select(User).where(User.telegram_access_key_hash.is_not(None))
    ).all()
    for candidate in candidates:
        if hmac.compare_digest(candidate.telegram_access_key_hash or "", digest):
            matched_user = candidate

    if matched_user is None or matched_user.role not in {
        "HR", "HRAdmin", "HRManagement", "TechnicalSupport"
    }:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return matched_user
