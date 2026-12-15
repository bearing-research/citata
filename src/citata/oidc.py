"""Sign-in by OAuth bearer tokens on /mcp, for agents on other machines (any OpenID Connect provider).

Where CITATA_OIDC_ISSUER is set, `/mcp` takes the person from a signed JWT access token instead of the proxy's
headers, as MCP's authorization spec has it: the server publishes its Protected Resource Metadata (RFC 9728) naming
the issuer, an MCP client signs its person in there (authorization code with PKCE, registering itself if the
provider allows dynamic client registration), and sends `Authorization: Bearer <token>`. An agent that runs without a
person (a nightly job) uses the client credentials grant and is its own person, with its own groups.

A token is accepted only if its signature verifies against the issuer's published keys (its OpenID configuration's
`jwks_uri`), `iss` is the issuer, `aud` names this server (CITATA_OIDC_AUDIENCE, default the public URL of /mcp), it
has not expired, and it carries CITATA_OIDC_SCOPE where that is set. The person is the first of the claims in
CITATA_OIDC_USER_CLAIMS that the token has (default `preferred_username,name,sub`), the groups the claim
CITATA_OIDC_GROUPS_CLAIM (default `groups`: a list, or a string separated by spaces or commas), and the agent's
client the `azp` or `client_id` claim, which the access log records beside the person. The date and session id still
come from the harness's headers (`X-Citata-As-Of`, `X-Citata-Session`).

Nothing here is particular to one provider; claim names are settings.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Any

import anyio.to_thread
import jwt
from mcp.server.auth.provider import AccessToken

DISCOVERY_TTL = 3600.0  # seconds the issuer's configuration is kept before it is read again
HTTP_TIMEOUT = 10


class OIDCError(Exception):
    """The issuer's configuration could not be read or does not fit."""


@dataclass(frozen=True)
class Settings:
    issuer: str
    audience: str
    user_claims: tuple[str, ...]
    groups_claim: str
    scope: str | None

    @property
    def resource(self) -> str:
        return self.audience


def settings() -> Settings | None:
    """The sign-in settings, or None where CITATA_OIDC_ISSUER is unset (then /mcp trusts the proxy's headers)."""
    issuer = os.environ.get("CITATA_OIDC_ISSUER", "").strip().rstrip("/")
    if not issuer:
        return None
    audience = os.environ.get("CITATA_OIDC_AUDIENCE", "").strip()
    if not audience:
        public = os.environ.get("CITATA_PUBLIC_URL", "").strip().rstrip("/")
        if not public:
            raise OIDCError("CITATA_OIDC_ISSUER is set: set CITATA_PUBLIC_URL (or CITATA_OIDC_AUDIENCE) as well")
        audience = public + "/mcp"
    claims = tuple(
        c.strip() for c in os.environ.get("CITATA_OIDC_USER_CLAIMS", "preferred_username,name,sub").split(",")
    )
    return Settings(
        issuer=issuer,
        audience=audience,
        user_claims=tuple(c for c in claims if c),
        groups_claim=os.environ.get("CITATA_OIDC_GROUPS_CLAIM", "groups").strip(),
        scope=os.environ.get("CITATA_OIDC_SCOPE", "").strip() or None,
    )


def _get_json(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as r:  # noqa: S310 - the operator's issuer URL
        return json.loads(r.read())


class Verifier:
    """MCP's TokenVerifier for one issuer. Its configuration and keys are fetched when first needed and cached
    (PyJWKClient reads the keys again when a token names a key it does not hold, as after a key rotation)."""

    def __init__(self, s: Settings):
        self.s = s
        self._lock = threading.Lock()
        self._fetched = 0.0
        self._jwks: jwt.PyJWKClient | None = None

    def _keys(self) -> jwt.PyJWKClient:
        with self._lock:
            if self._jwks is None or time.monotonic() - self._fetched > DISCOVERY_TTL:
                try:
                    conf = _get_json(self.s.issuer + "/.well-known/openid-configuration")
                except (OSError, ValueError) as e:
                    raise OIDCError(f"cannot read the issuer's OpenID configuration: {e}") from e
                if conf.get("issuer", "").rstrip("/") != self.s.issuer:
                    raise OIDCError(f"the issuer calls itself {conf.get('issuer')!r}, not {self.s.issuer!r}")
                if not conf.get("jwks_uri"):
                    raise OIDCError("the issuer's OpenID configuration has no jwks_uri")
                self._jwks = jwt.PyJWKClient(conf["jwks_uri"], cache_keys=True, timeout=HTTP_TIMEOUT)
                self._fetched = time.monotonic()
            return self._jwks

    def claims(self, token: str) -> dict[str, Any] | None:
        """The token's claims if it is valid for this server, else None."""
        try:
            key = self._keys().get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "PS256", "PS384", "PS512"],
                audience=self.s.audience,
                issuer=[self.s.issuer, self.s.issuer + "/"],
                options={"require": ["exp", "iss", "aud"]},
                leeway=30,
            )
        except (jwt.PyJWTError, OIDCError):
            return None
        if self.s.scope and self.s.scope not in scopes(claims):
            return None
        if person(self.s, claims) is None:
            return None
        return claims

    async def verify_token(self, token: str) -> AccessToken | None:
        claims = await anyio.to_thread.run_sync(self.claims, token)
        if claims is None:
            return None
        return AccessToken(
            token=token,
            client_id=client(claims) or "",
            scopes=scopes(claims),
            expires_at=int(claims["exp"]),
            resource=self.s.audience,
            subject=str(claims.get("sub")) if claims.get("sub") is not None else None,
            claims=claims,
        )


def scopes(claims: dict[str, Any]) -> list[str]:
    raw = claims.get("scope", claims.get("scp", ""))
    return [str(x) for x in raw] if isinstance(raw, list) else str(raw).split()


def client(claims: dict[str, Any]) -> str | None:
    c = claims.get("azp") or claims.get("client_id")
    return str(c) if c else None


def person(s: Settings, claims: dict[str, Any]) -> str | None:
    for c in s.user_claims:
        v = claims.get(c)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def groups(s: Settings, claims: dict[str, Any]) -> tuple[str, ...]:
    raw = claims.get(s.groups_claim) or []
    items = raw if isinstance(raw, list) else re.split(r"[\s,]+", str(raw))
    return tuple(str(g).strip() for g in items if str(g).strip())
