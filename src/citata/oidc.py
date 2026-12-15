"""Sign-in by OAuth bearer tokens on /mcp, for agents on other machines (any OpenID Connect provider).

Where CITATA_OIDC_ISSUER is set, `/mcp` takes the person from a signed JWT access token instead of the proxy's
headers, as MCP's authorization spec has it: the server publishes its Protected Resource Metadata (RFC 9728) naming
the issuer, an MCP client signs its person in there (authorization code with PKCE, registering itself if the
provider allows dynamic client registration), and sends `Authorization: Bearer <token>`. An agent that runs without a
person (a nightly job) uses the client credentials grant and is its own person, with its own groups.

A token is accepted only if its signature verifies against the issuer's published keys (its OpenID configuration's
`jwks_uri`), `iss` is the issuer, `aud` names this server (CITATA_OIDC_AUDIENCE, default the public URL of /mcp), it
has not expired, and (checked by the MCP SDK, 403 otherwise) it carries CITATA_OIDC_SCOPE where that is set. The person is the first of the claims in
CITATA_OIDC_USER_CLAIMS that the token has (default `preferred_username,sub`; name only claims that are unique and
that people cannot change themselves, which a display name often is not), the groups the claim
CITATA_OIDC_GROUPS_CLAIM (default `groups`: a list, or a string separated by spaces or commas), and the agent's
client the `azp` or `client_id` claim, which the access log records beside the person. The date and session id still
come from the harness's headers (`X-Citata-As-Of`, `X-Citata-Session`).

Nothing here is particular to one provider; claim names are settings.
"""

from __future__ import annotations

import json
import logging
import math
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

DISCOVERY_TTL = 3600.0  # seconds the issuer's configuration and keys are kept before they are read again
REFETCH_MIN = 30.0  # seconds between two fetches at least, however many tokens name an unknown key
HTTP_TIMEOUT = 10

log = logging.getLogger(__name__)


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
    claims = tuple(c.strip() for c in os.environ.get("CITATA_OIDC_USER_CLAIMS", "preferred_username,sub").split(","))
    return Settings(
        issuer=issuer,
        audience=audience,
        user_claims=tuple(c for c in claims if c),
        groups_claim=os.environ.get("CITATA_OIDC_GROUPS_CLAIM", "groups").strip(),
        scope=os.environ.get("CITATA_OIDC_SCOPE", "").strip() or None,
    )


def _get_json(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as r:  # noqa: S310 - the operator's issuer URL
        data = json.loads(r.read())
    if not isinstance(data, dict):
        raise OIDCError(f"{url} did not answer with a JSON object")
    return data


ALGORITHMS = ["RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "PS256", "PS384", "PS512"]


class Verifier:
    """MCP's TokenVerifier for one issuer. The issuer's configuration and signing keys are fetched when first needed
    and read again after DISCOVERY_TTL, or when a token names a key not held (as after a key rotation), but at most
    once every REFETCH_MIN seconds whoever asks: a forged token naming an unknown key cannot make the server fetch
    for every request. A failed fetch keeps the keys already held, so a provider that is down for a while does not
    stop tokens signed with them from being accepted. Only the first fetch makes other requests wait for it."""

    def __init__(self, s: Settings):
        self.s = s
        self._state = threading.Lock()  # guards the fields below; never held during a fetch
        self._loading = threading.Lock()  # one fetch at a time
        self._keys: dict[str | None, jwt.PyJWK] = {}
        self._loaded_at = -math.inf  # when the keys were last fetched successfully
        self._tried_at = -math.inf  # when a fetch was last started

    def _fetch(self) -> dict[str | None, jwt.PyJWK]:
        conf = _get_json(self.s.issuer + "/.well-known/openid-configuration")
        named = conf.get("issuer")
        if not isinstance(named, str) or named.rstrip("/") != self.s.issuer:
            raise OIDCError(f"the issuer calls itself {named!r}, not {self.s.issuer!r}")
        uri = conf.get("jwks_uri")
        if not isinstance(uri, str) or not uri:
            raise OIDCError("the issuer's OpenID configuration has no jwks_uri")
        keys = jwt.PyJWKSet.from_dict(_get_json(uri)).keys
        return {k.key_id: k for k in keys if k.public_key_use in (None, "sig")}

    def _refresh(self) -> None:
        """Fetch the keys again unless a fetch started less than REFETCH_MIN ago; keep the old keys on failure."""
        with self._state:
            first = not self._keys
        # the very first fetch is waited for; later ones are skipped while another is running
        if not self._loading.acquire(blocking=first):
            return
        try:
            with self._state:
                now = time.monotonic()
                if now - self._tried_at < REFETCH_MIN:
                    return
                self._tried_at = now
            try:
                keys = self._fetch()
            except (OSError, ValueError, OIDCError, jwt.PyJWTError) as e:
                log.warning("cannot read the signing keys of %s: %s", self.s.issuer, e)
                return
            with self._state:
                self._keys = keys
                self._loaded_at = time.monotonic()
        finally:
            self._loading.release()

    def _key(self, kid: str | None) -> jwt.PyJWK | None:
        with self._state:
            stale = time.monotonic() - self._loaded_at > DISCOVERY_TTL
            known = kid in self._keys
        if stale or not known:
            self._refresh()
        with self._state:
            key = self._keys.get(kid)
            if key is None and kid is None and len(self._keys) == 1:
                key = next(iter(self._keys.values()))  # a token without a key id, an issuer with one key
        return key

    def claims(self, token: str) -> dict[str, Any] | None:
        """The token's claims if it is valid for this server, else None."""
        try:
            kid = jwt.get_unverified_header(token).get("kid")
            key = self._key(kid if isinstance(kid, str) else None)
            if key is None:
                return None
            claims = jwt.decode(
                token,
                key.key,
                algorithms=ALGORITHMS,
                audience=self.s.audience,
                issuer=[self.s.issuer, self.s.issuer + "/"],
                options={"require": ["exp", "iss", "aud"]},
                leeway=30,
            )
        except jwt.PyJWTError:
            return None
        # a required scope is checked by the MCP SDK (required_scopes), which answers 403 insufficient_scope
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
