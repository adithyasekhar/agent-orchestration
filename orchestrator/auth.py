"""Who is calling: a bearer token resolved to an employee id. Never a user id taken from the request body.

Two verifiers:
- CognitoAuth (AUTH_MODE=cognito, the AWS deployment): an Amazon Cognito *access* token, checked against the user
  pool's published signing keys (RS256), issuer, expiry, token_use and app client. The Cognito username is the
  employee id (u-alex, u-jordan, ...).
- DevAuth (AUTH_MODE=dev, local runs and the Streamlit demo): HS256 tokens signed with DEV_AUTH_SECRET and minted by
  POST /dev/token. Anyone who can reach that endpoint can be anyone, so it refuses to run on Lambda unless
  ALLOW_DEV_AUTH_ON_LAMBDA=1 is set explicitly.
"""
from __future__ import annotations

import os
import secrets
import time
from dataclasses import dataclass

import jwt


class AuthError(Exception):
    """Missing, malformed, expired or untrusted token (HTTP 401)."""


@dataclass(frozen=True)
class Identity:
    employee_id: str
    source: str  # "cognito" | "dev"


def bearer(header: str | None) -> str:
    if not header or not header.lower().startswith("bearer "):
        raise AuthError("missing bearer token")
    token = header[7:].strip()
    if not token:
        raise AuthError("missing bearer token")
    return token


class DevAuth:
    mode = "dev"

    def __init__(self, secret: str | None = None, ttl_s: int = 8 * 3600, clock=time.time):
        if os.environ.get("AWS_LAMBDA_FUNCTION_NAME") and os.environ.get("ALLOW_DEV_AUTH_ON_LAMBDA") != "1":
            raise RuntimeError("AUTH_MODE=dev mints tokens for anyone; it is refused on Lambda. Use AUTH_MODE=cognito.")
        # No secret configured: a random one per process, so tokens stop working when the process restarts.
        self._secret = secret or os.environ.get("DEV_AUTH_SECRET") or secrets.token_urlsafe(32)
        if len(self._secret) < 32:
            raise RuntimeError("DEV_AUTH_SECRET must be at least 32 characters (HS256 key length)")
        self._ttl, self._clock = ttl_s, clock

    def issue(self, employee_id: str) -> str:
        now = int(self._clock())
        return jwt.encode({"sub": employee_id, "iat": now, "exp": now + self._ttl, "iss": "helpdesk-dev"},
                          self._secret, algorithm="HS256")

    def verify(self, token: str) -> Identity:
        try:
            claims = jwt.decode(token, self._secret, algorithms=["HS256"], issuer="helpdesk-dev",
                                options={"require": ["exp", "iat", "sub", "iss"]},
                                leeway=0)
        except jwt.PyJWTError as e:
            raise AuthError(f"invalid token: {type(e).__name__}") from e
        if claims["exp"] < self._clock():  # PyJWT checks this too; kept explicit for an injectable clock in tests
            raise AuthError("invalid token: ExpiredSignatureError")
        return Identity(claims["sub"], "dev")


class CognitoAuth:
    mode = "cognito"

    def __init__(self, user_pool_id: str | None = None, client_id: str | None = None, region: str | None = None,
                 jwks_client=None, leeway_s: int = 30):
        self.pool = user_pool_id or os.environ["COGNITO_USER_POOL_ID"]
        self.client_id = client_id or os.environ["COGNITO_CLIENT_ID"]
        region = region or os.environ.get("COGNITO_REGION") or self.pool.split("_", 1)[0]
        self.issuer = f"https://cognito-idp.{region}.amazonaws.com/{self.pool}"
        # Keys are fetched once and cached; an unknown key id (after rotation) triggers one refetch.
        self._jwks = jwks_client or jwt.PyJWKClient(f"{self.issuer}/.well-known/jwks.json", cache_keys=True,
                                                    lifespan=3600)
        self._leeway = leeway_s

    def verify(self, token: str) -> Identity:
        try:
            key = self._jwks.get_signing_key_from_jwt(token).key
            claims = jwt.decode(token, key, algorithms=["RS256"], issuer=self.issuer, leeway=self._leeway,
                                options={"require": ["exp", "iat", "iss", "token_use", "client_id", "username"]})
        except jwt.PyJWTError as e:
            raise AuthError(f"invalid token: {type(e).__name__}") from e
        if claims["token_use"] != "access":
            raise AuthError("invalid token: an access token is required, not an ID token")
        if claims["client_id"] != self.client_id:
            raise AuthError("invalid token: issued to a different app client")
        return Identity(claims["username"], "cognito")


def from_env():
    mode = os.environ.get("AUTH_MODE", "dev")
    if mode == "cognito":
        return CognitoAuth()
    if mode == "dev":
        return DevAuth()
    raise RuntimeError(f"AUTH_MODE must be 'cognito' or 'dev', not {mode!r}")
