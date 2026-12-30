"""JWT validation with the public keys of the login: Auth0 or our own login service, whichever AUTH0_DOMAIN names."""

import json
import logging
import os
import threading
import time
import urllib.request

from fastapi import HTTPException
from jose import JWTError, jwt

logger = logging.getLogger(__name__)

# The keys are kept until a token names one we don't have. Then they are fetched again, but at most once a minute, so
# made-up tokens can't make us ask all the time. Without any keys yet nobody gets in, so that is tried more often.
RETRY_SECONDS = 60
RETRY_SECONDS_WITHOUT_KEYS = 5
TIMEOUT_SECONDS = 3

_keys: dict[str, dict] = {}
_asked_at: float | None = None
_lock = threading.Lock()


def _domain() -> str:
    """As people write it: https:// in front, a slash at the end or capitals mean the same domain."""
    return os.getenv("AUTH0_DOMAIN", "").strip().lower().removeprefix("https://").rstrip("/")


def _issuer() -> str:
    """Auth0's issuer ends with a slash, ours doesn't."""
    domain = _domain()
    return f"https://{domain}/" if domain.endswith(".auth0.com") else f"https://{domain}"


def _fetch_keys() -> dict[str, dict]:
    # With Python's own User-Agent, Cloudflare in front of our login service answers 403.
    request = urllib.request.Request(
        f"https://{_domain()}/.well-known/jwks.json", headers={"User-Agent": "t4a-mcp"}
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        return {k["kid"]: k for k in json.loads(response.read())["keys"] if k.get("kid")}


def _signing_key(kid: str | None) -> dict:
    global _keys, _asked_at
    with _lock:
        wait = RETRY_SECONDS if _keys else RETRY_SECONDS_WITHOUT_KEYS
        if kid not in _keys and (_asked_at is None or time.monotonic() - _asked_at >= wait):
            try:
                _keys = _fetch_keys() or _keys
            except Exception as e:
                logger.error("Could not fetch the login's public keys: %s", e)
            _asked_at = time.monotonic()
        if not _keys:
            raise HTTPException(status_code=503, detail="The login's public keys are not available, try again later")
        if kid not in _keys:
            raise HTTPException(status_code=401, detail="Unable to find matching signing key")
        return _keys[kid]


def verify_token(authorization: str | None) -> dict:
    """Validate a Bearer JWT and return {sub, email, permissions}."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")

    token = authorization[7:]

    api_key = os.getenv("API_KEY")
    if api_key and token == api_key:
        return {"sub": "api_key", "email": "", "permissions": ["admin:all"]}

    try:
        key = _signing_key(jwt.get_unverified_header(token).get("kid"))

        payload = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=os.getenv("AUTH0_MCP_AUDIENCE"),
            issuer=_issuer(),
        )

        return {
            "sub": payload.get("sub", ""),
            "email": payload.get("email", ""),
            "permissions": payload.get("permissions", []),
        }
    except JWTError as e:
        raise HTTPException(status_code=401, detail=f"Invalid token: {e}")
