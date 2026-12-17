"""The trial app's pages (FastAPI, Jinja2, a little plain JavaScript, nothing from a CDN), in Chinese or English
(i18n: TRIAL_LANG, or Chinese when every corpus is Chinese).

Every page needs a signed-in tester (an invite link starts the session). 问答 starts the model in a background task
and the page polls for its steps; 搜条文 calls citata directly. Judgements are small form posts."""

import asyncio
import datetime as dt
import io
import logging
import time
import zipfile
from collections.abc import Iterator
from contextlib import ExitStack, asynccontextmanager
from contextvars import ContextVar
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

import psycopg
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic_ai.models import Model

from citata_trial import agent, auth, db, export, i18n, store
from citata_trial.config import TZ, Settings, from_env
from citata_trial.kb import KB, NotFound

log = logging.getLogger("citata_trial")
HERE = Path(__file__).resolve().parent
SEARCH_LIMIT = 10
FIRST_DAY = dt.date(1900, 1, 1)  # the days a question may be about: from here
YEARS_AHEAD = 10  # to the end of the year this many years from now
LANG_TTL = 60  # seconds between looks at the corpora's languages (auto)


class SignInNeeded(Exception):
    pass


class Blank(Exception):
    """A form field held only white space."""


class BadDate(Exception):
    """A form or address gave something that is not a date."""


def clean(text: str) -> str:
    """Form text without surrounding white space; nothing left is refused (422), as an empty form is."""
    text = text.strip()
    if not text:
        raise Blank()
    return text


def meter(a: dict, msg) -> str:
    """An answer's time, model calls, tokens and cost on one line (the same as app.js shows while it runs)."""
    # a failed answer's time may span an app restart, so it is left out
    parts = [] if a.get("status") == "failed" else [msg("q.meter_time", s=f"{a.get('elapsed') or 0:.0f}")]
    u = a.get("usage") or {}
    if u:
        parts.append(msg("q.meter_calls", n=u.get("requests", 0)))
        parts.append(msg("q.meter_tokens", i=f"{u.get('input_tokens', 0):,}", o=f"{u.get('output_tokens', 0):,}"))
        if u.get("cost") is not None:
            parts.append(msg("q.meter_cost", c=f"{Decimal(u['cost']):.4f}"))
    return msg("q.meter_sep").join(parts)


HEALTH_TIMEOUT = 3  # seconds the health check waits to connect to a database
LINK_COOKIE = "trial_link"  # a new invite code, on its way from the POST that made it to the admin page


def create_app(settings: Settings | None = None, model: Model | None = None) -> FastAPI:
    """The app. Tests pass settings and a scripted model; in production both come from the environment."""
    s = settings or from_env()
    trial_pool = db.pool(s.trial_dsn, s.db_pool, "trial")  # pages and polls
    # running answers write their steps through a pool of their own, one connection per slot, so busy pages can
    # never make an answer wait for a connection (and fail)
    answer_pool = db.pool(s.trial_dsn, s.max_running, "trial-answers")
    kb = KB(db.pool(s.kb_dsn, s.db_pool, "citata"))  # pages and searches
    answer_kb = KB(db.pool(s.kb_dsn, s.max_running, "citata-answers"))  # running answers' quote checks, likewise
    # answers running at once, all testers together: each holds a tool server process and model calls, so the
    # rest wait here (status "running", shown as queued) rather than overload the machine or the model's limits
    slots = asyncio.Semaphore(s.max_running)
    queued: set[int] = set()  # answers waiting for a slot
    closing = asyncio.Event()  # set when the app stops: answers still waiting for a slot are not started
    saving: set[asyncio.Future] = set()  # finished answers being stored: the pools stay open until they are
    templates = Jinja2Templates(directory=HERE / "templates")
    chosen: dict[str, Any] = {"lang": None, "at": 0.0}

    def lang() -> str:
        """The app's language: TRIAL_LANG, or from the corpora's languages, looked at once a minute."""
        if s.lang != "auto":
            return s.lang
        now = time.monotonic()
        if chosen["lang"] is None or now - chosen["at"] > LANG_TTL:
            try:
                chosen["lang"] = i18n.choose(s.lang, kb.languages())
            except psycopg.Error:  # the knowledge base unreachable: keep the last choice, try again after LANG_TTL
                log.exception("cannot read the corpora's languages")
                chosen["lang"] = chosen["lang"] or i18n.choose(s.lang, [])
            chosen["at"] = now
        return chosen["lang"]

    request_lang: ContextVar[str | None] = ContextVar("request_lang", default=None)

    def current() -> str:
        """This request's language, fixed when it arrived, so one page never comes out in two."""
        return request_lang.get() or lang()

    def msg(key: str, **kw) -> str:
        return i18n.text(current(), key, **kw)

    templates.env.globals["t"] = msg  # every page's wording
    templates.env.globals["lang"] = current
    templates.env.globals["site"] = lambda name: s.site.get(name, current())  # the deployment's wording
    templates.env.filters["local"] = lambda d: d.astimezone(TZ)  # a stored time in the testers' time zone
    templates.env.globals["meter"] = lambda a: meter(a, msg)
    tasks: set[asyncio.Task] = set()
    loop: list[asyncio.AbstractEventLoop] = []  # the app's event loop, set at start-up; answers run on it

    def get_model() -> Model:
        return model if model is not None else agent.build_model(s)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        loop[:] = [asyncio.get_running_loop()]
        with ExitStack() as pools:
            for p in (trial_pool, answer_pool, kb.pool, answer_kb.pool):
                p.open()
                pools.callback(p.close)  # closed last, after the answers below are marked
            with trial_pool.connection() as conn:
                n = store.fail_stale(conn)
                if n:
                    log.warning("marked %d unfinished answers as failed", n)
            yield
            # Stopping: answers already running get TRIAL_SHUTDOWN_GRACE seconds to finish (a restart for an update
            # need not lose them; compose's stop_grace_period must be longer); waiting ones are not started.
            closing.set()
            if tasks:
                log.info("waiting up to %.0f s for %d answers", s.shutdown_grace, len(tasks))
                await asyncio.wait(set(tasks), timeout=s.shutdown_grace)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*saving, return_exceptions=True)

    app = FastAPI(title="citata trial", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.middleware("http")
    async def same_origin_posts(request: Request, call_next):
        """Refuse a POST from another site (the session cookie is SameSite=Lax as well)."""
        if request.method == "POST":
            origin = request.headers.get("origin") or request.headers.get("referer")
            if origin and urlsplit(origin).netloc != request.headers.get("host"):
                return Response(msg("err.cross_site"), status_code=403)
        return await call_next(request)

    @app.middleware("http")
    async def with_language(request: Request, call_next):
        """Choose the language once per request, off the event loop (it may read the corpora). Not for the health
        check, which must not wait on a knowledge base that is down."""
        if request.url.path == "/healthz":
            return await call_next(request)
        token = request_lang.set(await asyncio.to_thread(lang))
        try:
            return await call_next(request)
        finally:
            request_lang.reset(token)

    @app.exception_handler(SignInNeeded)
    def sign_in_needed(request: Request, exc: SignInNeeded):
        return templates.TemplateResponse(request, "signin.html", {}, status_code=401)

    @app.exception_handler(Blank)
    def blank(request: Request, exc: Blank):
        return JSONResponse({"detail": msg("err.blank")}, status_code=422)

    @app.exception_handler(BadDate)
    def bad_date(request: Request, exc: BadDate):
        return JSONResponse({"detail": msg("err.date")}, status_code=422)

    @app.exception_handler(store.Refused)
    def refused(request: Request, exc: store.Refused):
        return JSONResponse({"error": str(exc)}, status_code=404)

    def get_conn() -> Iterator[Any]:
        with trial_pool.connection() as conn:
            yield conn

    Conn = Annotated[Any, Depends(get_conn)]

    def get_tester(request: Request, conn: Conn) -> dict:
        try:
            return auth.tester_for(conn, request.cookies.get(auth.COOKIE))
        except auth.AuthError:
            raise SignInNeeded() from None

    Tester = Annotated[dict, Depends(get_tester)]

    def get_admin(t: Tester) -> dict:
        if not t["is_admin"]:
            raise HTTPException(403, msg("err.admin_only"))
        return t

    Admin = Annotated[dict, Depends(get_admin)]

    def page(request: Request, name: str, t: dict, **ctx) -> HTMLResponse:
        return templates.TemplateResponse(request, name, {"me": t, **ctx})

    def back(question_id: int, anchor: str = "") -> RedirectResponse:
        return RedirectResponse(f"/q/{question_id}{anchor}", status_code=303)

    def last_day() -> dt.date:
        """The latest day a question may be about: rules already published may start years from now."""
        return dt.date(s.day.year + YEARS_AHEAD, 12, 31)

    def day_of(on: str, shown: str = "") -> dt.date:
        """The day asked for; today (TRIAL_AS_OF where it is set) when it is left empty, or left as the form showed
        it: a page opened yesterday and sent today means today."""
        if not on.strip() or on.strip() == shown:
            return s.day
        try:
            day = dt.date.fromisoformat(on.strip())
        except ValueError:
            raise BadDate() from None
        if not FIRST_DAY <= day <= last_day():  # a mistyped year
            raise BadDate()
        return day

    def day_or_today(on: str) -> tuple[dt.date, bool]:
        """For an address: the day it names, or today and True where it names none that can be used."""
        try:
            return day_of(on), False
        except BadDate:
            return s.day, True

    # --- sign-in -----------------------------------------------------------------------------------------------

    @app.get("/invite/{code}", response_class=HTMLResponse)
    def invite_page(request: Request, code: str):
        """Only shows a button: link previews (WeChat fetches every link) must not spend the one-time code."""
        return templates.TemplateResponse(request, "invite.html", {"code": code})

    @app.post("/invite/{code}")
    def invite(code: str, conn: Conn):
        try:
            token = auth.redeem(conn, code)
        except auth.AuthError:
            raise SignInNeeded() from None
        r = RedirectResponse("/", status_code=303)
        r.set_cookie(
            auth.COOKIE,
            token,
            max_age=auth.SESSION_DAYS * 86400,
            httponly=True,
            secure=s.secure_cookies,
            samesite="lax",
        )
        return r

    @app.post("/signout")
    def signout(request: Request, conn: Conn):
        token = request.cookies.get(auth.COOKIE)
        if token:
            auth.sign_out(conn, token)
        r = RedirectResponse("/", status_code=303)
        r.delete_cookie(auth.COOKIE)
        return r

    @app.get("/robots.txt")
    def robots():
        return Response("User-agent: *\nDisallow: /\n", media_type="text/plain")

    @app.get("/healthz")
    def healthz():
        """For compose's health check: both databases answer. Each is tried on a connection of its own (not from the
        pools, so a busy app is not reported as down). Caddy does not serve it outside, and uvicorn does not log it."""
        down = []
        for name, dsn in (("trial", s.trial_dsn), ("citata", s.kb_dsn)):
            try:
                with psycopg.connect(dsn, connect_timeout=HEALTH_TIMEOUT) as conn:
                    conn.execute("SELECT 1")
            except psycopg.Error as e:
                log.warning("health check: the %s database does not answer: %s", name, type(e).__name__)
                down.append(name)
        return JSONResponse({"ok": not down, "down": down}, status_code=503 if down else 200)

    # --- home ----------------------------------------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, t: Tester, conn: Conn, mode: str = "ask", q: str = "", on: str = ""):
        left = max(0, s.daily_limit - store.asked_today(conn, t["tester_id"]))
        day, bad = day_or_today(on)
        return page(
            request,
            "home.html",
            t,
            mode="search" if mode == "search" else "ask",
            q=q,
            on=day,
            bad_date=bad,
            today=s.day,
            first_day=FIRST_DAY,
            last_day=last_day(),
            left=left,
            starters=s.site.starters,
            limit=s.daily_limit,
        )

    # --- 问答 -----------------------------------------------------------------------------------------------------

    async def take_slot() -> bool:
        """Wait for a slot to run an answer: True once one is taken, False if the app starts stopping first."""
        got = asyncio.ensure_future(slots.acquire())
        stop = asyncio.ensure_future(closing.wait())
        try:
            await asyncio.wait({got, stop}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
            if not got.done():
                got.cancel()
        if got.cancelled():
            return False
        if closing.is_set():  # both happened: give the slot back
            slots.release()
            return False
        return True

    def instructions_for(question: dict, person: str) -> str:
        """The deployment's prompt, and where the tester chose another day than today, which."""
        text = s.site.get("instructions", lang())
        return (
            f"{text}\n{i18n.other_day(lang(), question['as_of'], kb.undated(person))}"
            if question["other_day"]
            else text
        )

    async def run_answer(question: dict, answer_id: int, person: str, prompt: str, history: list | None) -> None:
        def write(fn, *a):
            with answer_pool.connection() as c:
                return fn(c, *a)

        async def on_step(step: dict) -> None:
            await asyncio.to_thread(write, store.add_step, answer_id, step)
            # a search the model ran for another day is not a search for this question: kept as a step only
            other_day = step.get("as_of") not in (None, question["as_of"].isoformat())
            if step["tool"] == "search_provisions" and not other_day:
                hits = [{"citation": h} for h in step.get("hits", []) if h]
                await asyncio.to_thread(
                    write,
                    store.add_query,
                    question["question_id"],
                    step.get("query", ""),
                    "model",
                    hits,
                    step.get("match_mode"),
                    answer_id,
                    step.get("truncated"),
                )

        async def on_usage(usage: dict, model: str | None) -> None:
            await asyncio.to_thread(write, store.set_usage, answer_id, usage, model)

        try:
            # lang() may query the corpora
            instructions, answer_now = await asyncio.to_thread(
                lambda: (instructions_for(question, person), s.site.get("answer_now", lang()))
            )
            queued.add(answer_id)
            try:
                started = await take_slot()
            finally:
                queued.discard(answer_id)
            if not started:  # the app is stopping: this one never started
                await asyncio.to_thread(write, store.fail_answer, answer_id, "app restarted")
                return
            try:
                await asyncio.to_thread(write, store.start_answer, answer_id)
                out = await agent.run(
                    s,
                    get_model(),
                    answer_kb,
                    person,
                    question["as_of"],
                    prompt,
                    history,
                    on_step,
                    instructions,
                    on_usage,
                    answer_now,
                )
            finally:
                slots.release()
        except asyncio.CancelledError:
            await asyncio.to_thread(write, store.fail_answer, answer_id, "cancelled")
            raise
        except Exception as e:  # any failure of the model, the tools or the network ends this answer only
            log.exception("answer %s failed", answer_id)
            await asyncio.to_thread(write, store.fail_answer, answer_id, f"{type(e).__name__}: {e}")
            return
        # an answer that has finished is stored even if the app is stopping meanwhile (shielded from the cancel)
        save = asyncio.ensure_future(
            asyncio.to_thread(
                write,
                store.finish_answer,
                answer_id,
                out["text"],
                out["citations"],
                out["messages"],
                out.get("usage"),
                out.get("model"),
            )
        )
        saving.add(save)
        save.add_done_callback(saving.discard)
        await asyncio.shield(save)

    def begin(question: dict, t: dict, prompt: str, conn) -> int:
        """A new running answer row, or the reason there cannot be one. Run in a worker thread (blocking)."""
        try:
            answer_id = store.new_answer_within(
                conn, t["tester_id"], question["question_id"], prompt, s.model or "unknown", s.daily_limit
            )
        except store.Busy:
            raise HTTPException(409, msg("err.busy")) from None
        if answer_id is None:
            raise HTTPException(429, msg("err.limit"))
        return answer_id

    def launch(question: dict, answer_id: int, t: dict, prompt: str, history: list | None) -> None:
        """Run the answer on the app's event loop; called from a worker thread once the answer row is committed."""

        def spawn() -> None:
            task = asyncio.create_task(run_answer(question, answer_id, t["code"], prompt, history))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

        loop[0].call_soon_threadsafe(spawn)

    # ask and followup are plain functions, so FastAPI runs their blocking database calls in a worker thread and
    # the event loop (polling, other testers, running answers) never waits on them.

    @app.post("/ask")
    def ask(
        t: Tester,
        conn: Conn,
        text: Annotated[str, Form(min_length=1, max_length=2000)],
        on: Annotated[str, Form(max_length=20)] = "",
        shown: Annotated[str, Form(max_length=20)] = "",
    ):
        text, as_of = clean(text), day_of(on, shown)
        with conn.transaction():  # a question refused by the daily limit is not kept
            qid = store.new_question(conn, t["tester_id"], text, "ask", as_of, as_of != s.day)
            q = store.question(conn, qid, t["tester_id"])
            answer_id = begin(q, t, text, conn)
        launch(q, answer_id, t, text, None)
        return back(qid)

    @app.post("/q/{question_id}/followup")
    def followup(question_id: int, t: Tester, conn: Conn, text: Annotated[str, Form(min_length=1, max_length=2000)]):
        q = store.question(conn, question_id, t["tester_id"])
        if q["mode"] != "ask":
            raise store.Refused("follow-ups are for 问答")
        text = clean(text)
        answer_id = begin(q, t, text, conn)  # refuses while the last answer runs, so the history below is complete
        launch(q, answer_id, t, text, store.last_messages(conn, question_id))
        return back(question_id, "#latest")

    @app.get("/a/{answer_id}/status")
    def answer_status(answer_id: int, t: Tester, conn: Conn):
        return store.answer_status(conn, answer_id, t["tester_id"]) | {"queued": answer_id in queued}

    # --- 搜条文 ---------------------------------------------------------------------------------------------------

    def run_search(conn, t: dict, question: dict, text: str) -> None:
        res = kb.search(t["code"], question["as_of"], text, SEARCH_LIMIT)
        hits = [
            {
                k: h.get(k)
                for k in ("citation", "title", "heading_path", "snippet", "newer_version_exists", "newer_version_from")
            }
            for h in res["hits"]
        ]
        store.add_query(
            conn,
            question["question_id"],
            text,
            "tester",
            hits,
            res.get("match_mode"),
            truncated=res.get("truncated"),
        )

    @app.post("/search")
    def search(
        t: Tester,
        conn: Conn,
        text: Annotated[str, Form(min_length=1, max_length=2000)],
        question: Annotated[str, Form(max_length=2000)] = "",
        on: Annotated[str, Form(max_length=20)] = "",
        shown: Annotated[str, Form(max_length=20)] = "",
    ):
        text, as_of = clean(text), day_of(on, shown)
        qid = store.new_question(conn, t["tester_id"], question.strip() or text, "search", as_of, as_of != s.day)
        run_search(conn, t, store.question(conn, qid, t["tester_id"]), text)
        return back(qid)

    @app.post("/q/{question_id}/search")
    def search_again(
        question_id: int, t: Tester, conn: Conn, text: Annotated[str, Form(min_length=1, max_length=2000)]
    ):
        run_search(conn, t, store.question(conn, question_id, t["tester_id"]), clean(text))
        return back(question_id, "#latest-search")

    # --- the question page --------------------------------------------------------------------------------------

    @app.get("/q/{question_id}", response_class=HTMLResponse)
    def question_page(request: Request, question_id: int, t: Tester, conn: Conn, rate: int | None = None):
        """The question with its answers or searches and the feedback panel (rate: the answer the panel rates, by
        default the latest finished one)."""
        q = store.question(conn, question_id, t["tester_id"])
        return page(
            request,
            "question.html",
            t,
            q=q,
            undated=kb.undated(t["code"]) if q["other_day"] else [],
            today=s.day,
            answers=store.answers(conn, question_id),
            queries=store.queries(conn, question_id, "tester"),
            judged=store.judgments(conn, question_id),
            misses=store.misses(conn, question_id),
            grades=store.GRADES,
            ratings=store.RATINGS,
            outcomes=store.OUTCOMES,
            left=max(0, s.daily_limit - store.asked_today(conn, t["tester_id"])),
            rate_id=rate,
            queued=queued,
        )

    @app.post("/judge")
    def judge(
        t: Tester,
        conn: Conn,
        question_id: Annotated[int, Form()],
        kind: Annotated[str, Form()],
        source_id: Annotated[int, Form()],
        citation: Annotated[str, Form()],
        label: Annotated[str, Form()] = "",
    ):
        grade = store.judge(conn, question_id, t["tester_id"], kind, source_id, citation, label or None)
        return {"grade": grade}

    def add_miss(conn, t: dict, question_id: int, text: str) -> None:
        q = store.question(conn, question_id, t["tester_id"])
        try:
            citation = kb.get(t["code"], q["as_of"], text)["citation"]
            in_force = kb.check(t["code"], q["as_of"], citation, None).get("in_force_on")
        except NotFound:
            citation = in_force = None
        store.add_miss(conn, question_id, t["tester_id"], text, citation, in_force)

    @app.post("/miss/{miss_id}/remove")
    def remove_miss(miss_id: int, t: Tester, conn: Conn, question_id: Annotated[int, Form()]):
        store.remove_miss(conn, miss_id, t["tester_id"])
        return back(question_id, "#feedback")

    @app.post("/q/{question_id}/feedback")
    def feedback(
        question_id: int,
        t: Tester,
        conn: Conn,
        answer_id: Annotated[int | None, Form()] = None,
        rating: Annotated[str, Form()] = "",
        correction: Annotated[str, Form(max_length=2000)] = "",
        outcome: Annotated[str, Form()] = "",
        comment: Annotated[str, Form(max_length=2000)] = "",
        where: Annotated[str, Form(max_length=200)] = "",
    ):
        """The one feedback panel. Its rating form: in 问答 an answer's rating and the right answer (answer_id, rating,
        correction, which replace what was stored), in 搜条文 how the search went and a comment (outcome, comment),
        which finishes the question. Its note form: where the answer is (where alone), resolved by citata where it
        can be; a note neither finishes a question nor touches a rating."""
        q = store.question(conn, question_id, t["tester_id"])
        note_only = bool(where.strip()) and answer_id is None and not (rating or outcome or comment.strip())
        with conn.transaction():
            if q["mode"] == "ask" and answer_id is not None:
                # the answer must be this question's: rate() checks the tester, this the question
                if store.rate(conn, answer_id, t["tester_id"], rating or None, correction) != question_id:
                    raise store.Refused("that answer is not this question's")
            elif q["mode"] == "search" and not note_only:
                store.finish(conn, question_id, t["tester_id"], outcome or None, comment)
            if where.strip():
                add_miss(conn, t, question_id, clean(where))
        if q["mode"] == "search" and not note_only:
            day = f"&on={q['as_of']}" if q["other_day"] else ""  # the next question is likely about the same time
            return RedirectResponse(f"/?mode=search&done=1{day}", status_code=303)
        return back(question_id, f"?rate={answer_id}#feedback" if answer_id is not None else "#feedback")

    @app.get("/provision", response_class=HTMLResponse)
    def provision(request: Request, ref: str, t: Tester, conn: Conn, on: dt.date | None = None):
        """One article's full text, for 展开全文."""
        try:
            p = kb.get(t["code"], on or s.day, ref)
        except NotFound:
            return HTMLResponse(f"<p>{msg('err.not_found')}</p>", status_code=404)
        return templates.TemplateResponse(request, "provision.html", {"p": p})

    # --- what the knowledge base holds ---------------------------------------------------------------------------

    @app.get("/kb", response_class=HTMLResponse)
    def contents(request: Request, t: Tester, on: str = ""):
        day, bad = day_or_today(on)
        c = kb.contents(t["code"], day)
        corpora = [x for x in c["corpora"] if x["works"]]
        total = sum(len(x["works"]) for x in corpora)
        return page(
            request,
            "contents.html",
            t,
            as_of=c["as_of"],
            corpora=corpora,
            total=total,
            bad_date=bad,
            first_day=FIRST_DAY,
            last_day=last_day(),
        )

    # --- my records and admin -----------------------------------------------------------------------------------

    @app.get("/me", response_class=HTMLResponse)
    def me(request: Request, t: Tester, conn: Conn):
        return page(request, "me.html", t, rows=store.mine(conn, t["tester_id"]))

    @app.get("/admin", response_class=HTMLResponse)
    def admin(request: Request, t: Admin, conn: Conn):
        testers = conn.execute(
            """SELECT t.*, (SELECT count(*) FROM trial.question q WHERE q.tester_id = t.tester_id) AS questions,
                      (SELECT count(*) FROM trial.judgment j JOIN trial.question q USING (question_id)
                        WHERE q.tester_id = t.tester_id) AS judgments
                 FROM trial.tester t ORDER BY t.tester_id"""
        ).fetchall()
        # A new invite link is shown once: it comes in a short-lived cookie, never in the URL, and is dropped here.
        code = request.cookies.get(LINK_COOKIE, "")
        link = f"{s.base_url}/invite/{code}" if code else ""
        r = page(
            request,
            "admin.html",
            t,
            testers=testers,
            link=link,
            feedback=store.feedback(conn),
            feedback_limit=store.FEEDBACK_LIMIT,
        )
        if code:
            r.delete_cookie(LINK_COOKIE, path="/admin")
        return r

    def show_link(code: str) -> RedirectResponse:
        """Redirect after a POST that made an invite, so a reload never makes another one."""
        r = RedirectResponse("/admin", status_code=303)
        r.set_cookie(
            LINK_COOKIE, code, max_age=600, path="/admin", httponly=True, secure=s.secure_cookies, samesite="strict"
        )
        return r

    @app.post("/admin/testers")
    def add_tester(t: Admin, conn: Conn, name: Annotated[str, Form(min_length=1, max_length=100)]):
        new = auth.add_tester(conn, name)
        return show_link(auth.invite(conn, new["tester_id"]))

    def known_tester(conn, tester_id: int) -> None:
        if conn.execute("SELECT 1 FROM trial.tester WHERE tester_id = %s", (tester_id,)).fetchone() is None:
            raise store.Refused("no such tester")

    @app.post("/admin/testers/{tester_id}/invite")
    def new_invite(tester_id: int, t: Admin, conn: Conn):
        known_tester(conn, tester_id)
        return show_link(auth.invite(conn, tester_id))

    @app.post("/admin/testers/{tester_id}/active")
    def set_active(tester_id: int, t: Admin, conn: Conn, active: Annotated[bool, Form()]):
        if tester_id == t["tester_id"] and not active:
            raise HTTPException(400, msg("err.self"))
        known_tester(conn, tester_id)
        auth.set_active(conn, tester_id, active)
        return RedirectResponse("/admin", status_code=303)

    @app.get("/admin/export.zip")
    def export_zip(t: Admin, conn: Conn):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for name, text in export.export(conn).items():
                z.writestr(name, text)
        stamp = dt.datetime.now(TZ).date().isoformat()
        return Response(
            buf.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="trial-export-{stamp}.zip"'},
        )

    return app
