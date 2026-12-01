"""Verify Supabase Auth access tokens (asymmetric signing keys via JWKS; legacy HS256 only if a secret is set)."""
from __future__ import annotations

import os
from typing import Callable, Optional

import jwt
from fastapi import Header, HTTPException

from .env import load_env

_jwks: Optional[jwt.PyJWKClient] = None


def _signing_key(token: str):
    global _jwks
    if _jwks is None:
        load_env()
        _jwks = jwt.PyJWKClient(os.environ["SUPABASE_URL"].rstrip("/") + "/auth/v1/.well-known/jwks.json",
                                cache_keys=True, lifespan=600)
    return _jwks.get_signing_key_from_jwt(token).key


def verify_token(token: str, key_resolver: Optional[Callable[[str], object]] = None) -> dict:
    """Return the token claims or raise 401. The algorithm comes from an allow-list, never 'none'."""
    try:
        alg = jwt.get_unverified_header(token).get("alg")
        if alg in ("ES256", "RS256"):
            key = (key_resolver or _signing_key)(token)
        elif alg == "HS256":
            load_env()
            key = os.environ.get("SUPABASE_JWT_SECRET")
            if not key:
                raise HTTPException(401, "Invalid token")
        else:
            raise HTTPException(401, "Invalid token")
        claims = jwt.decode(token, key, algorithms=[alg], audience="authenticated",
                            options={"require": ["exp", "sub"]})
    except HTTPException:
        raise
    except Exception:  # bad signature, expired, malformed, JWKS unreachable
        raise HTTPException(401, "Invalid token")
    return claims


def current_user(authorization: str = Header(default="")) -> dict:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "Missing bearer token")
    c = verify_token(token)
    return {"id": c["sub"], "email": c.get("email")}
