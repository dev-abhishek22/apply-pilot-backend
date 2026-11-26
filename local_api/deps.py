from __future__ import annotations

from fastapi import Cookie, Depends, HTTPException, Request
from jwt import InvalidTokenError
from sqlalchemy.orm import Session

from .database import get_db
from .models import User
from .security import decode_session_token
from .settings import settings


def current_user(request: Request, db: Session = Depends(get_db),
                 session_cookie: str | None = Cookie(default=None, alias=settings.cookie_name)) -> User:
    token = session_cookie
    authorization = request.headers.get("authorization", "")
    if not token and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1]
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        user_id = decode_session_token(token)
    except (InvalidTokenError, ValueError, KeyError):
        raise HTTPException(status_code=401, detail="Invalid session")
    user = db.get(User, user_id)
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="Account unavailable")
    return user
