"""Agents signed in by bearer tokens on /mcp (citata.oidc), against an issuer served from the test's own directory."""

import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from citata import oidc
from citata.db import connect

MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
AUDIENCE = "https://kb.example.org/mcp"


@pytest.fixture
def issuer(web_files):
    """An OpenID provider: its configuration and keys over HTTP, and `issuer.token(**claims)` signing a token."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    url = web_files.url("idp")
    jwk = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
    web_files.put("idp/jwks", json.dumps({"keys": [{**jwk, "kid": "k1", "use": "sig", "alg": "RS256"}]}).encode())
    conf = {"issuer": url, "jwks_uri": web_files.url("idp/jwks"), "authorization_endpoint": url + "/authorize"}
    web_files.put("idp/.well-known/openid-configuration", json.dumps(conf).encode())

    class Issuer:
        def __init__(self):
            self.url = url
            self.other = other

        def token(self, signer=key, **claims) -> str:
            now = int(time.time())
            base = {"iss": url, "aud": AUDIENCE, "iat": now, "exp": now + 600, "azp": "agent-app"}
            return jwt.encode({**base, **claims}, signer, algorithm="RS256", headers={"kid": "k1"})

    return Issuer()


@pytest.fixture
def client(kb, issuer, monkeypatch, web_app):
    monkeypatch.setenv("CITATA_DSN", kb)
    monkeypatch.setenv("CITATA_ALLOWED_HOSTS", "testserver")
    monkeypatch.setenv("CITATA_OIDC_ISSUER", issuer.url)
    monkeypatch.setenv("CITATA_PUBLIC_URL", "https://kb.example.org")
    monkeypatch.delenv("CITATA_DEV_PERSON", raising=False)
    return web_app()


def _call(client, token: str | None, name="read_provision", args=None, **headers):
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": args or {"ref": "DAM#第四条"}},
    }
    h = {**MCP_HEADERS, "X-Citata-As-Of": "2025-06-30", **headers}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return client.post("/mcp", json=body, headers=h)


def test_a_person_signed_in_by_token(client, issuer, kb):
    r = _call(
        client, issuer.token(sub="u1", preferred_username="alice", groups=["staff"]), **{"X-Citata-Session": "o1"}
    )
    assert r.status_code == 200 and not r.json()["result"].get("isError"), r.text
    with connect(kb) as conn:
        row = conn.execute("SELECT person, detail FROM kb.access_log WHERE session_id = 'o1'").fetchone()
    assert row is not None
    assert row["person"] == "alice" and row["detail"]["client"] == "agent-app"


def test_groups_come_from_the_token_not_headers(client, issuer):
    restricted = {"ref": "SECRET#第一条"}
    plain = issuer.token(preferred_username="alice", groups=["staff"])
    assert _call(client, plain, args=restricted, **{"X-Remote-Groups": "legal"}).json()["result"]["isError"]
    legal = issuer.token(preferred_username="bob", groups="staff legal")
    assert not _call(client, legal, args=restricted).json()["result"].get("isError")


def test_headers_alone_are_not_a_sign_in(client):
    r = _call(client, None, **{"X-Remote-User": "mallory"})
    assert r.status_code == 401
    assert "resource_metadata=" in r.headers["www-authenticate"]


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": "https://elsewhere.example.org/mcp"},  # issued for another server
        {"exp": int(time.time()) - 3600},  # expired
        {"iss": "https://impostor.example.org"},  # another issuer
        {"preferred_username": None, "name": None},  # no person (and no sub)
    ],
)
def test_refused_tokens(client, issuer, claims):
    base = {"preferred_username": "alice"}
    token = issuer.token(**{**base, **claims})
    assert _call(client, token).status_code == 401


def test_a_token_signed_with_another_key(client, issuer):
    assert _call(client, issuer.token(signer=issuer.other, preferred_username="alice")).status_code == 401


def test_required_scope(kb, issuer, monkeypatch, web_app):
    monkeypatch.setenv("CITATA_DSN", kb)
    monkeypatch.setenv("CITATA_ALLOWED_HOSTS", "testserver")
    monkeypatch.setenv("CITATA_OIDC_ISSUER", issuer.url)
    monkeypatch.setenv("CITATA_OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("CITATA_OIDC_SCOPE", "citata:read")
    c = web_app()
    r = _call(c, issuer.token(preferred_username="alice"))
    assert r.status_code == 403 and "insufficient_scope" in r.headers["www-authenticate"]
    assert _call(c, issuer.token(preferred_username="alice", scope="openid citata:read")).status_code == 200


def test_protected_resource_metadata(client, issuer):
    r = client.get("/.well-known/oauth-protected-resource/mcp")
    assert r.status_code == 200, r.text
    meta = r.json()
    assert meta["resource"] == AUDIENCE and meta["authorization_servers"] == [issuer.url]


def test_a_service_account_is_its_own_person(client, issuer):
    """The client credentials grant: no person signed in, the client is the account (sub here)."""
    token = issuer.token(sub="svc-law-watch", azp="svc-law-watch")
    assert not _call(client, token).json()["result"].get("isError")


def test_issuer_needs_a_public_url(kb, issuer, monkeypatch, web_app):
    from citata.oidc import OIDCError

    monkeypatch.setenv("CITATA_DSN", kb)
    monkeypatch.setenv("CITATA_OIDC_ISSUER", issuer.url)
    monkeypatch.delenv("CITATA_PUBLIC_URL", raising=False)
    monkeypatch.delenv("CITATA_OIDC_AUDIENCE", raising=False)
    with pytest.raises(OIDCError, match="CITATA_PUBLIC_URL"):
        web_app()


@pytest.fixture
def verifier(issuer, monkeypatch):
    """A Verifier for the test issuer, and the list of URLs it fetched."""
    fetched: list[str] = []
    real = oidc._get_json

    def counting(url):
        fetched.append(url)
        return real(url)

    monkeypatch.setattr(oidc, "_get_json", counting)
    s = oidc.Settings(
        issuer=issuer.url, audience=AUDIENCE, user_claims=("preferred_username",), groups_claim="groups", scope=None
    )
    return oidc.Verifier(s), fetched


def _with_kid(issuer, kid):
    now = int(time.time())
    claims = {"iss": issuer.url, "aud": AUDIENCE, "exp": now + 600, "preferred_username": "mallory"}
    return jwt.encode(claims, issuer.other, algorithm="RS256", headers={"kid": kid})


def test_unknown_keys_do_not_make_it_fetch_every_time(verifier, issuer):
    v, fetched = verifier
    assert v.claims(issuer.token(preferred_username="alice")) is not None
    first = len(fetched)
    for i in range(20):
        assert v.claims(_with_kid(issuer, f"forged{i}")) is None
    assert len(fetched) == first  # the first fetch was less than REFETCH_MIN ago


def test_keys_held_survive_a_provider_that_is_down(verifier, issuer, monkeypatch):
    v, fetched = verifier
    assert v.claims(issuer.token(preferred_username="alice")) is not None

    def down(url):
        raise OSError("connection refused")

    monkeypatch.setattr(oidc, "_get_json", down)
    monkeypatch.setattr(oidc, "DISCOVERY_TTL", 0.0)
    monkeypatch.setattr(oidc, "REFETCH_MIN", 0.0)
    assert v.claims(issuer.token(preferred_username="alice")) is not None


@pytest.mark.parametrize("conf", [[], {"issuer": None, "jwks_uri": "x"}, {"jwks_uri": "x"}])
def test_a_broken_configuration_refuses_tokens(verifier, issuer, web_files, conf):
    v, _ = verifier
    web_files.put("idp/.well-known/openid-configuration", json.dumps(conf).encode())
    assert v.claims(issuer.token(preferred_username="alice")) is None
