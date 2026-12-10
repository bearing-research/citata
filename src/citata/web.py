"""Read API and search page (Starlette). Both call the same functions as the MCP tools.

Who is asking comes from a reverse proxy that has signed the person in: `X-Remote-User`, and optionally
`X-Remote-Groups` (comma separated). The app trusts those headers, so it must only be reachable through that proxy;
it listens on 127.0.0.1 by default. For development without a proxy, set CITATA_DEV_PERSON (and CITATA_DEV_GROUPS).
A request with neither is refused.

    GET /api/corpora
    GET /api/search?q=...&corpus=&issuer=&doc_type=&work=&limit=&as_of=
    GET /api/provision?ref=...&context=&as_of=
    GET /api/versions?work=...
    GET /api/related?ref=...&as_of=
    GET /api/check?ref=...&quote=...&on=YYYY-MM-DD      does the reference resolve, does the quote occur in it,
                                                          was it in force on that day
    GET /            search page;  GET /p?ref=...  one provision

Labels on the pages are in English or Chinese (CITATA_UI_LANG=en|zh); the documents are shown as they are.
"""

from __future__ import annotations

import datetime as dt
import html
import os
from urllib.parse import urlencode

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from citata.db import connect
from citata.service import NotFound, Service, Session

LABELS = {
    "en": {"search": "Search", "as_of": "As of", "all": "All corpora", "none": "No results. Try other words.",
           "more": "More results exist; narrow the search.", "versions": "Versions", "related": "Related",
           "context": "Neighbouring provisions", "newer": "A newer version exists", "effective": "In force",
           "status": "Status", "source": "Source", "pinpoint": "Cited part", "back": "Back to search"},
    "zh": {"search": "搜索", "as_of": "时点", "all": "全部文库", "none": "没有结果，请换个说法。",
           "more": "结果较多，请缩小范围。", "versions": "版本", "related": "关联", "context": "相邻条文",
           "newer": "已有更新版本", "effective": "施行期间", "status": "状态", "source": "来源",
           "pinpoint": "所引部分", "back": "返回搜索"},
}


def _session(request: Request) -> Session | None:
    person = request.headers.get("x-remote-user") or os.environ.get("CITATA_DEV_PERSON")
    if not person:
        return None
    groups = request.headers.get("x-remote-groups") if request.headers.get("x-remote-user") else \
        os.environ.get("CITATA_DEV_GROUPS", "")
    as_of = request.query_params.get("as_of")
    try:
        day = dt.date.fromisoformat(as_of) if as_of else dt.date.today()
    except ValueError:
        day = dt.date.today()
    return Session(person=person, as_of=day, groups=tuple(g.strip() for g in (groups or "").split(",") if g.strip()),
                   session_id=request.headers.get("x-citata-session"))


def _with_service(fn):
    def endpoint(request: Request) -> Response:
        session = _session(request)
        if session is None:
            return JSONResponse({"error": "not signed in"}, status_code=401)
        with connect() as conn:
            try:
                return fn(request, Service(conn, session))
            except NotFound as e:
                return JSONResponse({"error": str(e)}, status_code=404)
            except (ValueError, TypeError) as e:
                return JSONResponse({"error": str(e)}, status_code=400)
    return endpoint


def _need(request: Request, name: str) -> str:
    v = request.query_params.get(name, "").strip()
    if not v:
        raise ValueError(f"missing parameter {name}")
    return v


def api_corpora(request, svc):
    return JSONResponse({"corpora": svc.corpora()})


def api_search(request, svc):
    q = request.query_params
    filters = {k: q[k] for k in ("issuer", "doc_type", "work") if q.get(k)}
    return JSONResponse(svc.kb_search(_need(request, "q"), q.get("corpus") or None, filters, int(q.get("limit", 10))))


def api_provision(request, svc):
    return JSONResponse(svc.kb_get(_need(request, "ref"), int(request.query_params.get("context", 0))))


def api_versions(request, svc):
    return JSONResponse(svc.kb_versions(_need(request, "work")))


def api_related(request, svc):
    return JSONResponse(svc.kb_related(_need(request, "ref")))


def api_check(request, svc):
    on = request.query_params.get("on")
    return JSONResponse(svc.check_quote(_need(request, "ref"), request.query_params.get("quote"),
                                        dt.date.fromisoformat(on) if on else None))


# ---------------------------------------------------------------------------------------------------- pages
CSS = """body{font-family:system-ui,"Noto Sans CJK SC",sans-serif;max-width:52rem;margin:2rem auto;padding:0 1rem;
line-height:1.6;color:#1b1b1b}form{display:flex;gap:.5rem;flex-wrap:wrap}input[type=search]{flex:1;min-width:16rem}
input,select,button{font:inherit;padding:.3rem .5rem}.hit{margin:1.2rem 0}.cite{font-family:ui-monospace,monospace;
font-size:.85rem;color:#555}.hp{color:#555;font-size:.9rem}.text{white-space:pre-wrap;border-left:3px solid #ccc;
padding-left:1rem}.note{background:#fff6d6;padding:.4rem .8rem}table{border-collapse:collapse}td,th{padding:.2rem .6rem;
border-bottom:1px solid #ddd;text-align:left}"""


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(f"<!doctype html><html><head><meta charset=utf-8><meta name=viewport "
                        f"content='width=device-width,initial-scale=1'><title>{html.escape(title)}</title>"
                        f"<style>{CSS}</style></head><body>{body}</body></html>")


def _t(key: str) -> str:
    return LABELS.get(os.environ.get("CITATA_UI_LANG", "en"), LABELS["en"])[key]


def _e(x) -> str:
    return html.escape("" if x is None else str(x))


def page_search(request, svc):
    q = request.query_params
    query, corpus = q.get("q", "").strip(), q.get("corpus", "")
    opts = "".join(f"<option value='{_e(c['corpus_key'])}'{' selected' if c['corpus_key'] == corpus else ''}>"
                   f"{_e(c['title'])}</option>" for c in svc.corpora())
    form = (f"<form method=get action='/'><input type=search name=q value='{_e(query)}' autofocus>"
            f"<select name=corpus><option value=''>{_t('all')}</option>{opts}</select>"
            f"<label>{_t('as_of')} <input type=date name=as_of value='{svc.s.as_of.isoformat()}'></label>"
            f"<button>{_t('search')}</button></form>")
    out = [form]
    if query:
        res = svc.kb_search(query, corpus or None, None, 20)
        if not res["hits"]:
            out.append(f"<p>{_t('none')}</p>")
        for h in res["hits"]:
            link = "/p?" + urlencode({"ref": h["citation"], "as_of": svc.s.as_of.isoformat()})
            newer = f" · <em>{_t('newer')}</em>" if h["newer_version_exists"] else ""
            out.append(f"<div class=hit><a href='{_e(link)}'>{_e(h['title'])} {_e(h['citation'].split('#', 1)[1])}</a>"
                       f"<div class=hp>{_e(h['heading_path'])}</div><div>{_e(h['snippet'])}</div>"
                       f"<div class=cite>{_e(h['citation'])}{newer}</div></div>")
        if res["truncated"]:
            out.append(f"<p>{_t('more')}</p>")
    return _page("citata", "".join(out))


def page_provision(request, svc):
    ref = _need(request, "ref")
    r = svc.kb_get(ref, 1)
    v = r["version"]
    back = "/?" + urlencode({"as_of": svc.s.as_of.isoformat()})
    parts = [f"<p><a href='{_e(back)}'>{_t('back')}</a></p>",
             f"<h1>{_e(r['work']['title'])}</h1><div class=hp>{_e(r['heading_path'])}</div>",
             f"<p class=cite>{_e(r['citation'])}</p>"]
    if "superseded_by" in r:
        parts.append(f"<p class=note>{_t('newer')}: {_e(r['superseded_by']['version_date'])}</p>")
    parts.append(f"<div class=text>{_e(r['text'])}</div>")
    if r.get("pinpoint"):
        parts.append(f"<h3>{_t('pinpoint')} {_e(r['pinpoint']['ref'])}</h3><div class=text>"
                     f"{_e(r['pinpoint']['text'] or r['pinpoint'].get('problem'))}</div>")
    for a in r["assets"]:
        parts.append(f"<h4>{_e(a['caption'])}</h4><pre>{_e(a['content'])}</pre>")
    parts.append(f"<table><tr><th>{_t('status')}</th><td>{_e(v['status_on_as_of'])} ({_e(svc.s.as_of)})</td></tr>"
                 f"<tr><th>{_t('effective')}</th><td>{_e(v['effective_from'])} – {_e(v['effective_to'])}</td></tr>"
                 f"<tr><th>{_t('source')}</th><td>{_e(v['source_url'])}</td></tr></table>")
    if r.get("context"):
        parts.append(f"<h3>{_t('context')}</h3>")
        for c in r["context"]:
            link = "/p?" + urlencode({"ref": c["citation"], "as_of": svc.s.as_of.isoformat()})
            parts.append(f"<p><a href='{_e(link)}' class=cite>{_e(c['citation'])}</a></p>")
    versions = svc.kb_versions(r["work"]["cite_key"])["versions"]
    parts.append(f"<h3>{_t('versions')}</h3><ul>")
    path = r["citation"].split("#", 1)[1]
    for ver in versions:
        link = "/p?" + urlencode({"ref": f"{r['work']['cite_key']}@{ver['version_date']}#{path}",
                                  "as_of": svc.s.as_of.isoformat()})
        parts.append(f"<li><a href='{_e(link)}'>{_e(ver['version_date'])}</a> "
                     f"{_e(ver['effective_from'])} – {_e(ver['effective_to'])}</li>")
    parts.append("</ul>")
    rel = svc.kb_related(r["citation"])
    if rel["relations"] or rel["external_links"]:
        parts.append(f"<h3>{_t('related')}</h3><ul>")
        for x in rel["relations"]:
            parts.append(f"<li>{_e(x['kind'])} ({_e(x['direction'])}): {_e(x['target'])} {_e(x['title'])}</li>")
        for x in rel["external_links"]:
            parts.append(f"<li>{_e(x['system'])}: {_e(x['object_kind'])} {_e(x['object_id'])}</li>")
        parts.append("</ul>")
    return _page(r["citation"], "".join(parts))


def app() -> Starlette:
    return Starlette(routes=[
        Route("/api/corpora", _with_service(api_corpora)),
        Route("/api/search", _with_service(api_search)),
        Route("/api/provision", _with_service(api_provision)),
        Route("/api/versions", _with_service(api_versions)),
        Route("/api/related", _with_service(api_related)),
        Route("/api/check", _with_service(api_check)),
        Route("/", _with_service(page_search)),
        Route("/p", _with_service(page_provision)),
    ])
