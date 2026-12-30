"""verify_token with real RSA keys and a fake login that hands out the public ones."""

import io
import json
import time
import urllib.error

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from jose import jwk, jwt

from src.server import auth

AUDIENCE = "https://api.example.com"
OURS = "login.example.com"
AUTH0 = "tenant.eu.auth0.com"


def make_key(kid):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    public = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    return {"kid": kid, "pem": pem, "public": {**jwk.construct(public, "RS256").to_dict(), "kid": kid, "use": "sig"}}


OLD, NEW = make_key("old"), make_key("new")


class Login:
    """What the login answers at /.well-known/jwks.json, and how often it was asked."""

    def __init__(self):
        self.keys = [OLD]
        self.down = False
        self.asked = []
        self.now = 1000.0

    def urlopen(self, request, timeout=None):
        self.asked.append((request.full_url, timeout))
        self.user_agent = request.get_header("User-agent")
        if self.down:
            raise urllib.error.URLError("refused")
        return io.BytesIO(json.dumps({"keys": [k["public"] for k in self.keys]}).encode())


@pytest.fixture
def login(monkeypatch):
    fake = Login()
    monkeypatch.setenv("AUTH0_DOMAIN", OURS)
    monkeypatch.setenv("AUTH0_MCP_AUDIENCE", AUDIENCE)
    monkeypatch.setattr(auth, "_keys", {})
    monkeypatch.setattr(auth, "_asked_at", None)
    monkeypatch.setattr(auth.urllib.request, "urlopen", fake.urlopen)
    monkeypatch.setattr(auth.time, "monotonic", lambda: fake.now)
    return fake


def token(key=OLD, issuer=f"https://{OURS}", audience=AUDIENCE, lives=600):
    claims = {
        "sub": "auth0|ana",
        "email": "ana@example.com",
        "permissions": ["products:read"],
        "iss": issuer,
        "aud": audience,
        "exp": int(time.time()) + lives,
    }
    return "Bearer " + jwt.encode(claims, key["pem"], algorithm="RS256", headers={"kid": key["kid"]})


def refused(value):
    with pytest.raises(HTTPException) as e:
        auth.verify_token(value)
    return e.value.status_code


def test_our_issuer_has_no_slash(login):
    assert auth.verify_token(token()) == {
        "sub": "auth0|ana",
        "email": "ana@example.com",
        "permissions": ["products:read"],
    }
    assert login.asked == [(f"https://{OURS}/.well-known/jwks.json", auth.TIMEOUT_SECONDS)]
    assert login.user_agent == "t4a-mcp"  # Cloudflare refuses the default one
    assert refused(token(issuer=f"https://{OURS}/")) == 401
    assert refused(token(issuer=f"https://{AUTH0}/")) == 401


def test_auth0s_issuer_has_a_slash(login, monkeypatch):
    monkeypatch.setenv("AUTH0_DOMAIN", AUTH0)
    assert auth.verify_token(token(issuer=f"https://{AUTH0}/"))["sub"] == "auth0|ana"
    assert login.asked[0][0] == f"https://{AUTH0}/.well-known/jwks.json"
    assert refused(token(issuer=f"https://{AUTH0}")) == 401


@pytest.mark.parametrize("domain", ["tenant.eu.auth0.com/", "https://tenant.eu.auth0.com/", "Tenant.EU.Auth0.com", " tenant.eu.auth0.com "])
def test_the_domain_can_be_written_in_other_ways(login, monkeypatch, domain):
    monkeypatch.setenv("AUTH0_DOMAIN", domain)
    assert auth.verify_token(token(issuer=f"https://{AUTH0}/"))["sub"] == "auth0|ana"
    assert login.asked[0][0] == f"https://{AUTH0}/.well-known/jwks.json"


def test_wrong_tokens_are_refused(login):
    good = token()
    assert refused(token(audience="https://other.example.com")) == 401
    assert refused(token(lives=-10)) == 401
    assert refused(token(key={**NEW, "kid": "old"})) == 401
    assert refused(good[:-10] + ("A" if good[-10] != "A" else "B") + good[-9:]) == 401
    for value in (None, "", "Basic abc", "Bearer ", "Bearer abc"):
        assert refused(value) == 401


def test_a_new_key_is_fetched_once_a_minute_at_most(login):
    auth.verify_token(token())
    for _ in range(3):
        auth.verify_token(token())
    assert len(login.asked) == 1

    login.now += 60
    login.keys = [OLD, NEW]
    assert auth.verify_token(token(NEW))["sub"] == "auth0|ana"
    assert len(login.asked) == 2

    unknown = make_key("unknown")
    assert refused(token(unknown)) == 401
    login.now += 59
    assert refused(token(unknown)) == 401
    assert len(login.asked) == 2
    login.now += 1
    assert refused(token(unknown)) == 401
    assert len(login.asked) == 3
    auth.verify_token(token(OLD))


def test_known_keys_go_on_while_the_login_is_down(login):
    auth.verify_token(token())
    login.down = True
    login.now += 3600
    assert refused(token(NEW)) == 401
    assert len(login.asked) == 2
    assert auth.verify_token(token())["sub"] == "auth0|ana"


def test_started_while_the_login_is_down(login):
    login.down = True
    assert refused(token()) == 503
    assert refused(token()) == 503
    assert len(login.asked) == 1
    login.down = False
    login.now += auth.RETRY_SECONDS_WITHOUT_KEYS
    assert auth.verify_token(token())["sub"] == "auth0|ana"


def test_the_static_key_needs_no_login(login, monkeypatch):
    monkeypatch.setenv("API_KEY", "service-key")
    login.down = True
    assert auth.verify_token("Bearer service-key")["permissions"] == ["admin:all"]
    assert login.asked == []
