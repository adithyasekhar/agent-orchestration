import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from orchestrator.auth import AuthError, CognitoAuth, DevAuth, bearer, from_env

POOL, CLIENT = "us-east-1_TestPool", "client-123"
ISS = f"https://cognito-idp.us-east-1.amazonaws.com/{POOL}"


class StaticJWKS:
    """Stands in for PyJWKClient: returns the one public key, as Cognito's JWKS endpoint would."""

    def __init__(self, public_key):
        self.public_key = public_key

    def get_signing_key_from_jwt(self, token):
        return type("K", (), {"key": self.public_key})()


@pytest.fixture(scope="module")
def keys():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return priv, priv.public_key()


def cognito_token(priv, **over):
    now = int(time.time())
    claims = {"sub": "abc", "username": "u-jordan", "token_use": "access", "client_id": CLIENT, "iss": ISS,
              "iat": now, "exp": now + 3600, **over}
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, priv, algorithm="RS256",
                      headers={"kid": "k1"})


def test_cognito_access_token(keys):
    priv, pub = keys
    a = CognitoAuth(POOL, CLIENT, jwks_client=StaticJWKS(pub))
    assert a.issuer == ISS
    assert a.verify(cognito_token(priv)).employee_id == "u-jordan"


@pytest.mark.parametrize("over, why", [
    ({"token_use": "id"}, "access token is required"),
    ({"client_id": "another-app"}, "different app client"),
    ({"iss": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_Other"}, "InvalidIssuer"),
    ({"exp": int(time.time()) - 120}, "ExpiredSignature"),
    ({"username": None}, "MissingRequiredClaim"),
])
def test_cognito_rejects(keys, over, why):
    priv, pub = keys
    with pytest.raises(AuthError, match=why):
        CognitoAuth(POOL, CLIENT, jwks_client=StaticJWKS(pub)).verify(cognito_token(priv, **over))


def test_cognito_rejects_other_signers_and_algorithms(keys):
    _, pub = keys
    a = CognitoAuth(POOL, CLIENT, jwks_client=StaticJWKS(pub))
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(AuthError, match="InvalidSignature"):
        a.verify(cognito_token(other))
    hs = jwt.encode({"username": "u-jordan", "token_use": "access", "client_id": CLIENT, "iss": ISS,
                     "iat": int(time.time()), "exp": int(time.time()) + 60}, "x" * 32, algorithm="HS256")
    with pytest.raises(AuthError):
        a.verify(hs)


def test_dev_tokens():
    a = DevAuth(secret="s" * 32)
    assert a.verify(a.issue("u-alex")).employee_id == "u-alex"
    with pytest.raises(AuthError):
        DevAuth(secret="t" * 32).verify(a.issue("u-alex"))
    old = DevAuth(secret="s" * 32, ttl_s=10, clock=lambda: time.time() - 3600)
    with pytest.raises(AuthError, match="Expired"):
        a.verify(old.issue("u-alex"))


def test_bearer_header():
    assert bearer("Bearer abc") == "abc" and bearer("bearer abc") == "abc"
    for bad in (None, "", "Basic abc", "Bearer "):
        with pytest.raises(AuthError):
            bearer(bad)


def test_dev_auth_refused_on_lambda(monkeypatch):
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "helpdesk")
    monkeypatch.setenv("AUTH_MODE", "dev")
    with pytest.raises(RuntimeError, match="refused on Lambda"):
        from_env()
    monkeypatch.setenv("AUTH_MODE", "basic")
    with pytest.raises(RuntimeError, match="AUTH_MODE"):
        from_env()
