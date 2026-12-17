"""Read API and search page (FastAPI). Both call the same functions as the MCP tools, so people, other systems
and agents get the same answers. The OpenAPI schema is at /openapi.json. FastAPI's /docs and /redoc pages are
turned off because they load their scripts from a CDN; point any OpenAPI viewer at the schema instead.

Who is asking comes from a reverse proxy that has signed the person in: `X-Remote-User`, and optionally
`X-Remote-Groups` (comma separated). The app trusts those headers, so it must only be reachable through that proxy;
it listens on 127.0.0.1 by default. For development without a proxy, set CITATA_DEV_PERSON (and CITATA_DEV_GROUPS).
A request with neither is refused.

Unlike the MCP server, where the launcher fixes the date for a session, each request may give `as_of`; the
default is today.

Labels on the pages are in English or Chinese (CITATA_UI_LANG=en|zh); the documents are shown as they are.

The browsing pages under /browse (`citata.browse`: corpora, works, versions with drafts, provisions, the source
against its split, version pairings, search explained) are for the people who load and debug the knowledge base.
They are off unless CITATA_BROWSE_GROUP names the group allowed to use them ('all' for everyone signed in), are in
English only, and are not part of the API schema.
"""

from __future__ import annotations

import datetime as dt
import hmac
import html
import logging
import os
import time
from collections.abc import AsyncGenerator, Iterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlencode

import anyio
import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from mcp.server.transport_security import TransportSecuritySettings
from psycopg_pool import PoolTimeout
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from citata import browse, db, mcp_server, objstore, oidc, schemas
from citata.mcp_server import BUSY
from citata.service import InvalidArgument, NotFound, NotSignedIn, Service, Session

log = logging.getLogger("citata.web")
HEALTH_TIMEOUT = 5  # seconds the health check waits for the database
PROXY_HEADER = "x-citata-proxy-secret"
OPEN_PATHS = ("/healthz",)  # answered without the proxy's secret: the container's health check calls them directly

LABELS = {
    "en": {
        "search": "Search",
        "as_of": "As of",
        "all": "All corpora",
        "none": "No results. Try other words.",
        "any": "No provision has every word; these have some of them, most relevant first.",
        "more": "More results exist; narrow the search.",
        "versions": "Versions",
        "related": "Related",
        "made_on": "made on",
        "context": "Neighbouring provisions",
        "newer": "A newer version exists",
        "starts": "in force from",
        "effective": "In force",
        "status": "Status",
        "source": "Source",
        "pinpoint": "Cited part",
        "back": "Back to search",
        "original": "Original file",
    },
    "zh": {
        "search": "搜索",
        "as_of": "时点",
        "all": "全部文库",
        "none": "没有结果，请换个说法。",
        "any": "没有同时包含全部词语的条文；以下条文包含其中一部分，按相关程度排列。",
        "more": "结果较多，请缩小范围。",
        "versions": "版本",
        "related": "关联",
        "made_on": "建立于",
        "context": "相邻条文",
        "newer": "已有更新版本",
        "starts": "施行日期",
        "effective": "施行期间",
        "status": "状态",
        "source": "来源",
        "pinpoint": "所引部分",
        "back": "返回搜索",
        "original": "原始文件",
    },
}


def session_from(
    headers: Mapping[str, str],
    as_of: dt.date | None = None,
    claims: dict[str, Any] | None = None,
    sign_in: oidc.Settings | None = None,
) -> Session:
    """Who is asking: from a verified token's claims where `/mcp` signs agents in itself (citata.oidc), else from the
    signing-in proxy's headers (or CITATA_DEV_PERSON in development). The date is `as_of` if given, else the
    `X-Citata-As-Of` header (an MCP client sets it for its whole session), else today."""
    h = {k.lower(): v for k, v in headers.items()}
    client = None
    if claims is not None and sign_in is not None:
        person = oidc.person(sign_in, claims)
        if person is None:
            raise NotSignedIn("the token names no person")
        groups: str | tuple[str, ...] = oidc.groups(sign_in, claims)
        client = oidc.client(claims)
    elif h.get("x-remote-user"):
        person, groups = h["x-remote-user"], h.get("x-remote-groups", "")
    elif os.environ.get("CITATA_DEV_PERSON"):
        person, groups = os.environ["CITATA_DEV_PERSON"], os.environ.get("CITATA_DEV_GROUPS", "")
    else:
        raise NotSignedIn("not signed in")
    if as_of is None and h.get("x-citata-as-of"):
        try:
            as_of = dt.date.fromisoformat(h["x-citata-as-of"].strip())
        except ValueError:
            raise InvalidArgument(f"X-Citata-As-Of is not a date (YYYY-MM-DD): {h['x-citata-as-of']!r}") from None
    if isinstance(groups, str):
        groups = tuple(g.strip() for g in groups.split(",") if g.strip())
    return Session(
        person=person,
        as_of=as_of or dt.date.today(),
        session_id=h.get("x-citata-session"),
        groups=groups,
        client=client,
    )


def get_session(
    request: Request,
    as_of: Annotated[dt.date | None, Query(description="The day answers are given for; default today")] = None,
) -> Session:
    try:
        return session_from(request.headers, as_of)
    except NotSignedIn as e:
        raise HTTPException(401, str(e)) from None


TEMPLATES = Jinja2Templates(directory=Path(__file__).resolve().parent / "templates")
# On a changed piece of a diff, its code points: variant characters (帐 U+5E10, 账 U+8D26) look alike.
TEMPLATES.env.filters["codepoints"] = lambda t: " ".join(f"U+{ord(c):04X}" for c in t[:20])


def _linker(as_of: str):
    def href(path: str, **params) -> str:
        """A link inside the pages that keeps the page's date."""
        params = {k: v for k, v in params.items() if v is not None and v != ""}
        return path + "?" + urlencode({**params, "as_of": as_of})

    return href


def get_service(request: Request, session: Annotated[Session, Depends(get_session)]) -> Iterator[Service]:
    with request.app.state.pool.connection() as conn:
        yield Service(conn, session)


Svc = Annotated[Service, Depends(get_service)]


def get_browser(svc: Svc) -> browse.Browser:
    browse.check_allowed(svc.s.groups)
    return browse.Browser(svc)


Browser = Annotated[browse.Browser, Depends(get_browser)]
ERRORS: dict[int | str, dict[str, Any]] = {401: {"model": schemas.Error}, 404: {"model": schemas.Error}}
Ref = Annotated[
    str, Query(min_length=1, description="A citation: KEY@DATE#PATH, KEY#PATH, 《title》第十条第二款, KEY 5.3.2")
]


CSS = """body{font-family:system-ui,"Noto Sans CJK SC",sans-serif;max-width:52rem;margin:2rem auto;padding:0 1rem;
line-height:1.6;color:#1b1b1b}form{display:flex;gap:.5rem;flex-wrap:wrap}input[type=search]{flex:1;min-width:16rem}
input,select,button{font:inherit;padding:.3rem .5rem}.hit{margin:1.2rem 0}.cite{font-family:ui-monospace,monospace;
font-size:.85rem;color:#555}.hp{color:#555;font-size:.9rem}.text{white-space:pre-wrap;border-left:3px solid #ccc;
padding-left:1rem}.note{background:#fff6d6;padding:.4rem .8rem}table{border-collapse:collapse}td,th{padding:.2rem .6rem;
border-bottom:1px solid #ddd;text-align:left}"""


def _page(title: str, body: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        status_code=status_code,
        content=f"<!doctype html><html><head><meta charset=utf-8><meta name=viewport "
        f"content='width=device-width,initial-scale=1'><title>{html.escape(title)}</title>"
        f"<style>{CSS}</style></head><body>{body}</body></html>",
    )


def _t(key: str) -> str:
    return LABELS.get(os.environ.get("CITATA_UI_LANG", "en"), LABELS["en"])[key]


def _e(x) -> str:
    return html.escape("" if x is None else str(x))


def _made_on(link: dict) -> str:
    """For a link carried over from another version of the provision: which one it was made on."""
    return f" ({_t('made_on')} {_e(link['made_on'])})" if link.get("made_on") else ""


def _file(f: dict) -> Response:
    """An original file, byte for byte, with its hash as the ETag."""
    media = f["media_type"] + ("; charset=utf-8" if f["media_type"].startswith("text/") else "")
    return Response(
        f["data"],
        media_type=media,
        headers={
            "ETag": f'"{f["hash"]}"',
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(f['filename'], safe='')}",
            "X-Content-Type-Options": "nosniff",
        },
    )


def page_search(svc: Service, query: str, corpus: str) -> HTMLResponse:
    query = query.strip()
    opts = "".join(
        f"<option value='{_e(c['corpus_key'])}'{' selected' if c['corpus_key'] == corpus else ''}>"
        f"{_e(c['title'])}</option>"
        for c in svc.corpora()
    )
    form = (
        f"<form method=get action='/'><input type=search name=q value='{_e(query)}' autofocus>"
        f"<select name=corpus><option value=''>{_t('all')}</option>{opts}</select>"
        f"<label>{_t('as_of')} <input type=date name=as_of value='{svc.s.as_of.isoformat()}'></label>"
        f"<button>{_t('search')}</button></form>"
    )
    out = [form]
    if query:
        res = svc.search_provisions(query, corpus or None, None, 20)
        if not res["hits"]:
            out.append(f"<p>{_t('none')}</p>")
        elif res["match_mode"] == "any":
            out.append(f"<p class=note>{_t('any')}</p>")
        for h in res["hits"]:
            link = "/p?" + urlencode({"ref": h["citation"], "as_of": svc.s.as_of.isoformat()})
            starts = f" ({_t('starts')} {_e(h['newer_version_from'])})" if h.get("newer_version_from") else ""
            newer = f" · <em>{_t('newer')}{starts}</em>" if h["newer_version_exists"] else ""
            out.append(
                f"<div class=hit><a href='{_e(link)}'>{_e(h['title'])} {_e(h['citation'].split('#', 1)[1])}</a>"
                f"<div class=hp>{_e(h['heading_path'])}</div><div>{_e(h['snippet'])}</div>"
                f"<div class=cite>{_e(h['citation'])}{newer}</div></div>"
            )
        if res["truncated"]:
            out.append(f"<p>{_t('more')}</p>")
    return _page("citata", "".join(out))


def page_provision(svc: Service, ref: str) -> HTMLResponse:
    r = svc.read_provision(ref, 1)
    v = r["version"]
    back = "/?" + urlencode({"as_of": svc.s.as_of.isoformat()})
    original = "/api/source?" + urlencode({"ref": r["citation"].split("#", 1)[0], "as_of": svc.s.as_of.isoformat()})
    parts = [
        f"<p><a href='{_e(back)}'>{_t('back')}</a></p>",
        f"<h1>{_e(r['work']['title'])}</h1><div class=hp>{_e(r['heading_path'])}</div>",
        f"<p class=cite>{_e(r['citation'])}</p>",
    ]
    if "superseded_by" in r:
        sup = r["superseded_by"]
        starts = f" ({_t('starts')} {_e(sup['effective_from'])})" if sup.get("effective_from") else ""
        parts.append(f"<p class=note>{_t('newer')}: {_e(sup['version_date'])}{starts}</p>")
    parts.append(f"<div class=text>{_e(r['text'])}</div>")
    if r.get("pinpoint"):
        parts.append(
            f"<h3>{_t('pinpoint')} {_e(r['pinpoint']['ref'])}</h3><div class=text>"
            f"{_e(r['pinpoint']['text'] or r['pinpoint'].get('problem'))}</div>"
        )
    for a in r["assets"]:
        parts.append(f"<h4>{_e(a['caption'])}</h4><pre>{_e(a['content'])}</pre>")
    parts.append(
        f"<table><tr><th>{_t('status')}</th><td>{_e(v['status_on_as_of'])} ({_e(svc.s.as_of)})</td></tr>"
        f"<tr><th>{_t('effective')}</th><td>{_e(v['effective_from'])} – {_e(v['effective_to'])}</td></tr>"
        f"<tr><th>{_t('source')}</th><td>{_e(v['source_url'])}</td></tr>"
        f"<tr><th>{_t('original')}</th><td><a href='{_e(original)}'>{_e(v['source_hash'][:12])}</a></td></tr></table>"
    )
    if r.get("context"):
        parts.append(f"<h3>{_t('context')}</h3>")
        for c in r["context"]:
            link = "/p?" + urlencode({"ref": c["citation"], "as_of": svc.s.as_of.isoformat()})
            parts.append(f"<p><a href='{_e(link)}' class=cite>{_e(c['citation'])}</a></p>")
    versions = svc.list_versions(r["work"]["cite_key"])["versions"]
    parts.append(f"<h3>{_t('versions')}</h3><ul>")
    path = r["citation"].split("#", 1)[1]
    for ver in versions:
        link = "/p?" + urlencode(
            {"ref": f"{r['work']['cite_key']}@{ver['version_date']}#{path}", "as_of": svc.s.as_of.isoformat()}
        )
        parts.append(
            f"<li><a href='{_e(link)}'>{_e(ver['version_date'])}</a> "
            f"{_e(ver['effective_from'])} – {_e(ver['effective_to'])}</li>"
        )
    parts.append("</ul>")
    rel = svc.list_related(r["citation"])
    if rel["relations"] or rel["external_links"]:
        parts.append(f"<h3>{_t('related')}</h3><ul>")
        for x in rel["relations"]:
            line = f"{_e(x['kind'])} ({_e(x['direction'])}): {_e(x['target'])} {_e(x['title'])}"
            parts.append(f"<li>{line}{_made_on(x)}</li>")
        for x in rel["external_links"]:
            parts.append(f"<li>{_e(x['system'])}: {_e(x['object_kind'])} {_e(x['object_id'])}{_made_on(x)}</li>")
        parts.append("</ul>")
    return _page(r["citation"], "".join(parts))


class SignedIn:
    """/mcp answers only a request the proxy named a person for (or CITATA_DEV_PERSON is set): 401 otherwise, so
    that a proxy which stops sending the person shows as refused requests, not as tool errors inside 200s."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not dict(scope["headers"]).get(b"x-remote-user"):
            if not os.environ.get("CITATA_DEV_PERSON"):
                await JSONResponse({"detail": "not signed in"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


class ProxySecret:
    """Refuses every request that does not carry the signing-in proxy's shared secret (CITATA_PROXY_SECRET) in
    `X-Citata-Proxy-Secret`, so that the identity headers are believed only from that proxy, even if the server is
    reachable some other way. Off when the setting is empty; the health check is always answered."""

    def __init__(self, app: ASGIApp, secret: str):
        self.app = app
        self.secret = secret.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] not in OPEN_PATHS:
            given = dict(scope["headers"]).get(PROXY_HEADER.encode(), b"")
            if not hmac.compare_digest(given, self.secret):
                await JSONResponse({"detail": "not through the signing-in proxy"}, status_code=401)(
                    scope, receive, send
                )
                return
        await self.app(scope, receive, send)


def _mcp_security() -> TransportSecuritySettings:
    """The host names the MCP endpoint answers to (CITATA_ALLOWED_HOSTS, comma separated, such as kb.example.org or
    kb.example.org:443), against DNS rebinding; default the local machine only, as uvicorn's default address."""
    hosts = [h.strip() for h in os.environ.get("CITATA_ALLOWED_HOSTS", "").split(",") if h.strip()]
    hosts = hosts or ["127.0.0.1", "localhost", "[::1]"]
    hosts += [h + ":*" for h in hosts if ":" not in h.rpartition("]")[2]]  # any port as well, unless one is named
    origins = [f"{scheme}://{h}" for h in hosts for scheme in ("http", "https")]
    return TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins)


START_WAIT = 60.0  # seconds the server waits at start for the database to answer (it may start after the server)


async def _schema_check(pool) -> None:
    """Refuse to serve a database whose schema is not this code's (db.SchemaOutOfDate). Waits up to START_WAIT for
    the database to answer first, as a server started with its database must."""
    deadline = time.monotonic() + START_WAIT
    while True:
        try:
            with pool.connection(timeout=5) as conn:
                db.check_current(conn)
            return
        except (PoolTimeout, psycopg.OperationalError) as e:
            if time.monotonic() > deadline:
                raise
            log.warning("waiting for the database: %s", type(e).__name__)
            await anyio.sleep(2)


def app() -> FastAPI:
    pool = db.pool()
    sign_in = oidc.settings()
    # CITATA_MCP_EXPAND=1 offers the expand_question prototype on /mcp too (off by default)
    mcp = mcp_server.build_http(pool, session_from, sign_in, expand=os.environ.get("CITATA_MCP_EXPAND") == "1")
    # stateless: each MCP request stands alone, so any worker can answer it and a restart loses no session
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True, transport_security=_mcp_security()
    )

    @asynccontextmanager
    async def lifespan(api: FastAPI) -> AsyncGenerator[None]:
        pool.open()
        try:
            await _schema_check(pool)
            async with mcp.session_manager.run():
                yield
        finally:
            pool.close()

    api = FastAPI(
        title="citata",
        summary="Read API of a knowledge base of precisely cited text",
        version="0.0.1",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    api.state.pool = pool
    if secret := os.environ.get("CITATA_PROXY_SECRET", ""):
        api.add_middleware(ProxySecret, secret=secret)
    # /mcp itself, not a mount (which would redirect /mcp to /mcp/), and with token sign-in its protected resource
    # metadata; without, /mcp answers only requests the proxy named a person for
    if sign_in is None:
        mcp_routes = [Route(r.path, SignedIn(r.endpoint)) if isinstance(r, Route) else r for r in mcp_app.routes]
    else:
        # the SDK's bearer-token middleware sits on its own app; put it around /mcp here
        mcp_routes = []
        for r in mcp_app.routes:
            if isinstance(r, Route) and r.path == "/mcp":
                endpoint: ASGIApp = r.app
                for cls, args, kwargs in reversed(mcp_app.user_middleware):
                    endpoint = cls(endpoint, *args, **kwargs)
                r = Route(r.path, endpoint)
            mcp_routes.append(r)
    api.router.routes.extend(mcp_routes)

    @api.get("/healthz", include_in_schema=False)
    def healthz():
        """The database answers, on a connection of its own (not from the pool, so a busy server is not reported as
        down): 200, else 503. For a container's health check or a load balancer."""
        try:
            with psycopg.connect(os.environ.get("CITATA_DSN", ""), connect_timeout=HEALTH_TIMEOUT) as conn:
                conn.execute(f"SET statement_timeout = '{HEALTH_TIMEOUT}s'")  # a lock held by a load does not hang it
                conn.execute("SELECT 1 FROM kb.corpus LIMIT 1")
        except psycopg.Error as e:
            log.warning("health check: the database does not answer: %s", type(e).__name__)
            return JSONResponse({"ok": False}, status_code=503)
        return {"ok": True}

    @api.exception_handler(NotFound)
    def not_found(request: Request, exc: NotFound) -> Response:
        if request.url.path.startswith("/browse"):
            return _page("Not found", f"<p><a href='/browse'>Browse</a></p><p>{_e(exc)}</p>", 404)
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @api.exception_handler(InvalidArgument)
    def invalid(request: Request, exc: InvalidArgument) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @api.exception_handler(browse.BrowseOff)
    def browse_off(request: Request, exc: browse.BrowseOff) -> Response:
        return _page("Not found", f"<p>{_e(exc)}</p>", 404)

    @api.exception_handler(browse.BrowseRefused)
    def browse_refused(request: Request, exc: browse.BrowseRefused) -> Response:
        return _page("Forbidden", f"<p>{_e(exc)}</p>", 403)

    @api.exception_handler(PoolTimeout)
    @api.exception_handler(psycopg.errors.QueryCanceled)
    def busy(request: Request, exc: Exception) -> JSONResponse:
        log.warning("%s on %s", type(exc).__name__, request.url.path)
        return JSONResponse({"detail": BUSY}, status_code=503, headers={"Retry-After": "5"})

    @api.exception_handler(objstore.ObjectError)
    def object_error(request: Request, exc: objstore.ObjectError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=500)

    @api.get("/api/corpora", response_model=schemas.Corpora, responses=ERRORS, tags=["read"])
    def corpora(svc: Svc):
        """The corpora the caller may read."""
        return {"corpora": svc.corpora()}

    @api.get(
        "/api/search",
        response_model=schemas.SearchResult,
        response_model_exclude_unset=True,
        responses=ERRORS,
        tags=["read"],
    )
    def search(
        svc: Svc,
        q: Annotated[str, Query(min_length=1, description="Words, all required; a citation is looked up first")],
        match: Annotated[
            Literal["auto", "all", "any"],
            Query(description="all: every word must match; any: any word; auto: all, then any if that finds nothing"),
        ] = "auto",
        corpus: str | None = None,
        issuer: str | None = None,
        doc_type: str | None = None,
        work: Annotated[str | None, Query(description="Citation key of one work")] = None,
        limit: Annotated[int, Query(ge=1, le=50)] = 10,
    ):
        """Full-text search over provisions in force on `as_of` (search_provisions)."""
        filters = {k: v for k, v in (("issuer", issuer), ("doc_type", doc_type), ("work", work)) if v}
        return svc.search_provisions(q, corpus, filters, limit, match)

    @api.get(
        "/api/expand",
        response_model=schemas.Expansion,
        response_model_exclude_unset=True,
        responses=ERRORS,
        tags=["read"],
    )
    def expand(
        svc: Svc,
        seed: Annotated[list[str], Query(min_length=1, max_length=10, description="Citations judged useful")],
        q: Annotated[str, Query(min_length=1, description="The question")],
        exclude: Annotated[list[str] | None, Query(description="Citations already seen")] = None,
        limit: Annotated[int, Query(ge=1, le=50)] = 10,
        terms: Annotated[int, Query(ge=1, le=40)] = 20,
    ):
        """Terms from the seeds tied to the question, and the provisions in force they find (expand_question)."""
        return svc.expand_question(seed, q, limit, terms, exclude)

    @api.get(
        "/api/provision",
        response_model=schemas.Provision,
        response_model_exclude_unset=True,
        responses=ERRORS,
        tags=["read"],
    )
    def provision(svc: Svc, ref: Ref, context: Annotated[int, Query(ge=0, le=5)] = 0):
        """One provision by citation, with its version, assets, pinpoint and newer version (read_provision)."""
        return svc.read_provision(ref, context)

    @api.get(
        "/api/versions",
        response_model=schemas.Versions,
        response_model_exclude_unset=True,
        responses=ERRORS,
        tags=["read"],
    )
    def versions(svc: Svc, work: Annotated[str, Query(min_length=1, description="Citation key or title")]):
        """Every published version of a work and what changed between them (list_versions)."""
        return svc.list_versions(work)

    @api.get(
        "/api/related",
        response_model=schemas.Related,
        response_model_exclude_unset=True,
        responses=ERRORS,
        tags=["read"],
    )
    def related(svc: Svc, ref: Ref):
        """Relations to and from a provision or work, and outside objects that rest on it (list_related)."""
        return svc.list_related(ref)

    @api.get(
        "/api/check",
        response_model=schemas.Check,
        response_model_exclude_unset=True,
        responses={401: ERRORS[401]},
        tags=["check"],
    )
    def check(
        svc: Svc,
        ref: Ref,
        quote: str | None = None,
        on: Annotated[dt.date | None, Query(description="Was the version in force on this day?")] = None,
    ):
        """For another system checking a citation: does the reference resolve, does the quote occur in the
        provision (white space ignored), and was that version in force on a given day. A lookup, no model."""
        return svc.check_quote(ref, quote, on)

    @api.post(
        "/api/check",
        response_model=schemas.Checks,
        response_model_exclude_unset=True,
        responses={401: ERRORS[401], 400: {"model": schemas.Error}},
        tags=["check"],
    )
    def check_many(svc: Svc, body: schemas.QuotesToCheck):
        """Check an answer's citations at once (check_quotes): for each reference and quotation, whether the reference
        resolves, the quotation occurs in it, and its version is in force on `as_of`."""
        return svc.check_quotes([(q.ref, q.quote) for q in body.quotes])

    @api.get(
        "/api/contents",
        response_model=schemas.Contents,
        response_model_exclude_unset=True,
        responses={401: ERRORS[401]},
        tags=["read"],
    )
    def contents(svc: Svc):
        """Each corpus the caller may read with the works in force on `as_of` and their provision counts
        (list_contents)."""
        return svc.list_contents()

    @api.get(
        "/api/source",
        response_class=Response,
        responses={
            200: {"description": "The original file, byte for byte", "content": {"text/plain": {}}},
            **ERRORS,
            500: {"model": schemas.Error, "description": "The file is missing from the object store or damaged"},
        },
        tags=["read"],
    )
    def source(svc: Svc, ref: Ref) -> Response:
        """The original file of the version a reference resolves to, as loaded, checked against its SHA-256.
        The hash is also the ETag. A reference without a date gives the version in force on `as_of`."""
        return _file(svc.source(ref))

    @api.get("/", response_class=HTMLResponse, include_in_schema=False)
    def search_page(svc: Svc, q: str = "", corpus: str = ""):
        return page_search(svc, q, corpus)

    @api.get("/p", response_class=HTMLResponse, include_in_schema=False)
    def provision_page(svc: Svc, ref: Ref):
        return page_provision(svc, ref)

    def render(request: Request, b: browse.Browser, name: str, keep: dict | None = None, **context):
        as_of = b.s.as_of.isoformat()
        return TEMPLATES.TemplateResponse(
            request, f"browse/{name}.html", {"as_of": as_of, "href": _linker(as_of), "keep": keep or {}, **context}
        )

    @api.get("/browse", response_class=HTMLResponse, include_in_schema=False)
    def browse_corpora(request: Request, b: Browser):
        return render(request, b, "corpora", corpora=b.corpora())

    @api.get("/browse/corpus", response_class=HTMLResponse, include_in_schema=False)
    def browse_corpus(request: Request, b: Browser, key: str):
        return render(request, b, "corpus", {"key": key}, **b.corpus(key))

    @api.get("/browse/work", response_class=HTMLResponse, include_in_schema=False)
    def browse_work(request: Request, b: Browser, key: str):
        return render(request, b, "work", {"key": key}, **b.work(key))

    @api.get("/browse/version", response_class=HTMLResponse, include_in_schema=False)
    def browse_version(request: Request, b: Browser, key: str, date: dt.date, view: str = "provisions"):
        keep = {"key": key, "date": date.isoformat(), "view": view}
        return render(request, b, "version", keep, view=view, **b.version(key, date))

    @api.get("/browse/source", include_in_schema=False)
    def browse_source(b: Browser, key: str, date: dt.date) -> Response:
        return _file(b.source(key, date))

    @api.get("/browse/provision", response_class=HTMLResponse, include_in_schema=False)
    def browse_provision(request: Request, b: Browser, id: int):
        return render(request, b, "provision", {"id": id}, **b.provision(id))

    @api.get("/browse/diff", response_class=HTMLResponse, include_in_schema=False)
    def browse_diff(request: Request, b: Browser, key: str, old: dt.date, new: dt.date, all: bool = False):
        keep = {"key": key, "old": old.isoformat(), "new": new.isoformat(), **({"all": 1} if all else {})}
        return render(request, b, "diff", keep, show_all=all, **b.diff(key, old, new))

    @api.get("/browse/search", response_class=HTMLResponse, include_in_schema=False)
    def browse_search(request: Request, b: Browser, q: str = "", corpus: str = "", pid: int | None = None):
        keep = {k: v for k, v in (("q", q), ("corpus", corpus), ("pid", pid)) if v}
        return render(
            request, b, "explain", keep, all_corpora=b.svc.corpora(), **b.explain(q.strip(), corpus or None, pid)
        )

    return api
