"""Where a version's text came from, kept in an ingestion ledger (vestigo): every file the loading pipeline handled,
and the step that made each one from the others.

    fetch    `citata fetch URL` downloads a file and records it with the URL, where redirects led, the time, the
             server's status and headers, and who fetched it. Each fetch of a URL is a new version of one ledger id,
             so a URL's history is that id's versions.
    file     a file a person supplied whose download citata did not see (`--from FILE` with bytes no fetch
             recorded), or a text loaded with no origin stated.
    convert  a load that names its original (`--from`) converts it again here, with the options given, and records
             the result: the text the person started from.
    edit     where the text loaded differs from that converted text, a person changed it by hand. Both texts are
             kept, so the change is their difference (`citata trace --diff`), and the edit names who made it.
    build    a text made by a script from other files (a law consolidated from its amendments): the script and its
             inputs are recorded with it (`--built-with SCRIPT --from INPUT ...`).

Each step is a ledger version: its executor and parameters, its inputs (the versions it was made from), who
(`principal`) and when, and the SHA-256 of its bytes. Equal bytes are stored once. The ledger is written first, then
the load: `kb.version.ledger_ref` names the loaded text's ledger version, whose SHA-256 must equal the version's
`source_hash`; once the load commits, the ledger version and every step it was made from are pinned, which keeps
each from garbage collection and from deletion. A ledger entry without a load is harmless (work that was done and not
loaded); a load is never without its entry. If a pin is lost (the process stopped between commit and pin),
`citata verify --ledger --repin` makes it.

The ledger's metadata lives in the knowledge base's own database, in a schema of its own (`CITATA_LEDGER_SCHEMA`,
default `ledger`), and its bytes in a directory (`CITATA_LEDGER`). On PostgreSQL `citata init` installs vestigo's
guards, triggers that refuse rewriting a finished version or deleting a pinned one, even by plain SQL.
"""

from __future__ import annotations

import datetime as dt
import difflib
import hashlib
import http.client
import importlib.metadata
import json
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from vestigo.provenance import TransformSpec, compute_provenance_hash
from vestigo.sql_backend import PostgresDialect
from vestigo.store import ArtifactStore, ArtifactVersion, BlobNotVerified
from vestigo.uris import artifact_uri

LEDGER_ENV = "CITATA_LEDGER"  # directory holding the ledger's bytes
SCHEMA_ENV = "CITATA_LEDGER_SCHEMA"
DEFAULT_SCHEMA = "ledger"
PIN_KIND = "pin"
CONVERTIBLE = (".docx", ".pdf", ".html", ".htm")
MEDIA_SUFFIXES = {  # a download's media type, for one whose name carries none of these suffixes
    "text/html": ".html",
    "application/xhtml+xml": ".html",
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "text/plain": ".txt",
    "text/markdown": ".md",
}
HEADERS_KEPT = ("content-type", "content-length", "last-modified", "etag", "date", "content-disposition", "server")
MAX_FETCH = 200 * 1024 * 1024  # bytes: a law or a standard is far smaller; a bigger answer is not a document
TIMEOUT = 60  # seconds
MAX_DEPTH = 20  # steps followed back from a loaded text
REF = re.compile(r"^([A-Za-z0-9._-]+)@v=([1-9][0-9]*)$")
EXECUTORS = {
    "fetch": "citata.fetch@1",
    "file": "citata.file@1",
    "edit": "citata.edit@1",
    "build": "citata.build@1",
}  # convert's executor carries citata's version: a new converter is a new step


class LedgerError(Exception):
    """No ledger configured, a ledger reference that does not resolve or whose bytes do not match, or a stated origin
    that does not hold together."""


class FetchError(Exception):
    """A download that failed or was refused."""


@dataclass(frozen=True)
class Ref:
    """One ledger version, and the SHA-256 of its bytes."""

    id: str
    version: int
    sha256: str

    def __str__(self) -> str:
        return f"{self.id}@v={self.version}"


def is_ref(s: str) -> bool:
    return REF.match(s) is not None


def tool_version() -> str:
    try:
        return importlib.metadata.version("citata")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------------------------------------------------
# Opening the ledger
# --------------------------------------------------------------------------------------------------------------------
def configured() -> bool:
    return bool(os.environ.get(LEDGER_ENV))


def open_ledger(
    directory: Path | str | None = None, dsn: str | None = None, schema: str | None = None, create: bool = False
) -> ArtifactStore:
    """The ledger: bytes under `directory` (default CITATA_LEDGER), metadata in the database `dsn` points at (default
    CITATA_DSN, else libpq's PG* variables), in `schema` (default CITATA_LEDGER_SCHEMA, else 'ledger'). With
    `create`, the schema is made if missing (`citata init`); otherwise it must exist. The caller closes it."""
    directory = directory or os.environ.get(LEDGER_ENV)
    if not directory:
        raise LedgerError(f"no ingestion ledger: set {LEDGER_ENV} to the directory that holds its files")
    dsn = dsn if dsn is not None else os.environ.get("CITATA_DSN", "")
    schema = schema or os.environ.get(SCHEMA_ENV) or DEFAULT_SCHEMA
    with psycopg.connect(dsn, autocommit=True) as conn:
        if create:
            conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
        elif conn.execute("SELECT to_regnamespace(%s)", (schema,)).fetchone()[0] is None:  # ty: ignore[not-subscriptable]
            raise LedgerError(f"the ledger's schema {schema!r} does not exist: run `citata init`")
    Path(directory).mkdir(parents=True, exist_ok=True)
    return ArtifactStore(Path(directory), dialect=PostgresDialect(dsn, schema=schema))


def install_guards(store: ArtifactStore) -> list[str]:
    """vestigo's triggers: a finished ledger version cannot be rewritten, nor a pinned one deleted, even by plain
    SQL. Idempotent; run as the role that owns the ledger's tables, while nothing writes."""
    return store.install_guards()


# --------------------------------------------------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------------------------------------------------
def _get(store: ArtifactStore, ref: Ref | str) -> ArtifactVersion:
    if isinstance(ref, str):
        m = REF.match(ref)
        if m is None:
            raise LedgerError(f"{ref}: not a ledger reference (id@v=N)")
        aid, n = m.group(1), int(m.group(2))
    else:
        aid, n = ref.id, ref.version
    v = store.get_artifact(aid, n)
    if v is None or v.state not in ("ready", "superseded"):
        raise LedgerError(f"{aid}@v={n}: no such finished version in the ledger")
    return v


def ref_of(store: ArtifactStore, ref: str) -> Ref:
    v = _get(store, ref)
    return Ref(v.id, v.version, v.content_sha256 or "")


def read(store: ArtifactStore, ref: Ref | str) -> bytes:
    """A ledger version's bytes, checked against its recorded SHA-256."""
    v = _get(store, ref)
    try:
        data = store.read_blob(v.id, v.version, verify=True, note_use=False)
    except BlobNotVerified as e:
        raise LedgerError(f"{v.id}@v={v.version}: its bytes do not match their recorded hash: {e}") from None
    if data is None:
        raise LedgerError(f"{v.id}@v={v.version}: its bytes are missing from the ledger")
    return data


def record(
    store: ArtifactStore,
    kind: str,
    executor: str,
    params: dict[str, Any],
    inputs: list[Ref],
    data: bytes,
    by: str,
    artifact_id: str | None = None,
) -> Ref:
    """Record `data` as made by `executor` with `params` from `inputs`, by `by`; returns its ledger version. The
    bytes' SHA-256 is part of the parameters, so the same step giving other bytes is another record; the same step
    with the same bytes is the one already recorded."""
    h = sha256(data)
    spec = TransformSpec(executor, {**params, "sha256": h}, [])
    key = compute_provenance_hash([_get(store, i).provenance_hash for i in inputs], spec)
    hit = store.find_by_provenance(key)
    if hit is not None:
        return Ref(hit.id, hit.version, h)
    aid = artifact_id or f"{kind}.{key[:16]}"
    n = store.create_artifact(
        aid, key, spec, input_versions={artifact_uri(i.id, i.version): str(i) for i in inputs}, principal=by
    )
    try:
        store.write_blob(aid, n, data)
        done = store.finalize_artifact(aid, n, "{}", None, len(data), h)
    except BaseException:
        store.fail_artifact(aid, n)
        raise
    if done is None:
        store.fail_artifact(aid, n)
        raise LedgerError(f"{aid}@v={n}: the ledger did not finish the record")
    return Ref(done.id, done.version, h)


@dataclass
class Fetched:
    data: bytes
    final_url: str
    status: int
    headers: dict[str, str]
    fetched_at: dt.datetime


_IDNA_DEVIATIONS = "\u00df\u03c2\u200c\u200d"
# What a browser leaves as it is (WHATWG URL: the path and the special-query percent-encode sets kept out)
_PRINTABLE = "".join(chr(c) for c in range(0x21, 0x7F))
_PATH_SAFE = "".join(c for c in _PRINTABLE if c not in '"#<>?`{}')
_QUERY_SAFE = "".join(c for c in _PRINTABLE if c not in "\"#<>'")


def request_url(url: str) -> str:
    """The URL as it goes on the wire: a host in another script in IDNA, other characters outside ASCII
    percent-encoded as UTF-8 (as a browser sends them); escapes already present are kept. The ledger records
    the URL as given."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
    except ValueError as e:  # a bracketed host that is not an IPv6 address, an unclosed bracket
        raise FetchError(f"{url}: {e}") from None
    if any(c in host for c in _IDNA_DEVIATIONS):
        # Python's codec is IDNA 2003, which maps these away (faß.de to fass.de): another host than a browser's
        raise FetchError(f"{url}: a host name with ß, ς or a zero-width joiner is not fetched")
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError as e:
        raise FetchError(f"{url}: invalid host name: {e}") from None
    netloc = f"[{host}]" if ":" in host else host
    try:
        port = parts.port
    except ValueError as e:
        raise FetchError(f"{url}: {e}") from None
    if port is not None:
        netloc += f":{port}"
    if parts.username is not None:
        raise FetchError(f"{url}: a URL with a user name is not fetched")
    path = urllib.parse.quote(parts.path, safe=_PATH_SAFE)
    query = urllib.parse.quote(parts.query, safe=_QUERY_SAFE)
    # urlunsplit drops an empty query, so "x?" would lose its "?"
    return urllib.parse.urlunsplit((parts.scheme, netloc, path, "", "")) + (
        "?" + query if "?" in url.split("#", 1)[0] else ""
    )


def download(url: str) -> Fetched:
    """GET a URL (redirects followed). Refused for anything but http(s), an error status, or an answer past
    MAX_FETCH bytes."""
    if not re.match(r"^https?://", url):
        raise FetchError(f"{url}: only http and https URLs are fetched")
    req = urllib.request.Request(request_url(url), headers={"User-Agent": f"citata/{tool_version()}"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = r.read(MAX_FETCH + 1)
            if len(data) > MAX_FETCH:
                raise FetchError(f"{url}: more than {MAX_FETCH} bytes; not a document")
            headers = {k.lower(): v for k, v in r.headers.items() if k.lower() in HEADERS_KEPT}
            final = r.geturl()
            # not redirected: the URL as given, as the ledger records it, not its encoded form
            final = url if final == req.full_url else final
            return Fetched(data, final, r.status, headers, dt.datetime.now(dt.UTC))
    except urllib.error.HTTPError as e:
        e.close()  # it holds the response open
        raise FetchError(f"{url}: the server answered {e.code} {e.reason}") from None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError) as e:
        # HTTPException: a body cut short (IncompleteRead), a malformed answer; ValueError: an invalid URL
        raise FetchError(f"{url}: {e}") from None


def file_name(f: Fetched) -> str:
    """The name a fetched file goes by: the server's Content-Disposition filename, else the URL path's last part,
    else 'download'."""
    cd = f.headers.get("content-disposition", "")
    m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd)
    name = m.group(1) if m else urllib.request.url2pathname(f.final_url.split("?", 1)[0]).rsplit("/", 1)[-1]
    name = re.sub(r"[/\\\x00]", "_", urllib.parse.unquote(name)).strip(". ") or "download"
    # A page such as default.aspx or detail?id=… is named for its type, so that a load from it converts it.
    ext = MEDIA_SUFFIXES.get(f.headers.get("content-type", "").split(";", 1)[0].strip().lower())
    if ext and Path(name).suffix.lower() not in (*CONVERTIBLE, ".txt", ".md"):
        name += ext
    return name


def save(f: Fetched, out: Path) -> bool:
    """Write a download to `out`, never over other content: False if `out` holds other bytes (nothing is written),
    True once it holds these."""
    try:
        with open(out, "xb") as fh:
            fh.write(f.data)
    except FileExistsError:
        return out.read_bytes() == f.data
    return True


def fetch(store: ArtifactStore, url: str, by: str) -> tuple[Ref, Fetched]:
    """Download a URL and record it; the URL's fetches are the versions of one ledger id."""
    f = download(url)
    params = {
        "url": url,
        "final_url": f.final_url,
        "status": f.status,
        "headers": f.headers,
        "fetched_at": f.fetched_at.isoformat(),
        "name": file_name(f),
    }
    aid = "fetch." + sha256(url.encode())[:16]
    return record(store, "fetch", EXECUTORS["fetch"], params, [], f.data, by, artifact_id=aid), f


def _fetched_as(store: ArtifactStore, h: str) -> ArtifactVersion | None:
    """The latest recorded fetch that gave these bytes, if any."""
    # superseded too: a later fetch of the same URL supersedes this one, which still names where these bytes came from
    hits = [
        v
        for v in store.list_versions_by_id_prefix("fetch.")
        if v.content_sha256 == h and v.state in ("ready", "superseded")
    ]
    return max(hits, key=lambda v: _spec(v)["params"]["fetched_at"], default=None)


def source(store: ArtifactStore, given: str, by: str) -> tuple[Ref, bytes, str]:
    """A load's stated original: a ledger reference, or a file. A file with the bytes of a recorded fetch is that
    fetch; any other file is recorded as supplied by `by`. Returns its ref, its bytes and its name."""
    if is_ref(given):
        v = _get(store, given)
        return Ref(v.id, v.version, v.content_sha256 or ""), read(store, given), _spec(v)["params"].get("name") or v.id
    p = Path(given)
    data = p.read_bytes()
    hit = _fetched_as(store, sha256(data))
    if hit is not None:
        return Ref(hit.id, hit.version, hit.content_sha256 or ""), data, p.name
    return record(store, "file", EXECUTORS["file"], {"name": p.name}, [], data, by), data, p.name


@dataclass
class Origin:
    """What a load was made from, as the librarian states it: the originals (`sources`: ledger references or files),
    and a script that built the text from them, or the conversion options for one original, and why the text was
    corrected or built so (`note`)."""

    sources: list[str] = field(default_factory=list)
    script: str | None = None
    root: str | None = None
    headings: bool = False
    note: str | None = None


@dataclass
class Recorded:
    ref: Ref
    warnings: list[str]
    source_url: str | None  # where the one original was fetched from, if citata fetched it
    retrieved_at: dt.datetime | None


def record_origin(store: ArtifactStore, origin: Origin | None, loaded: bytes, name: str, by: str) -> Recorded:
    """Record how the loaded text was made, before the load; returns the loaded text's ledger version.

    No origin: the text is recorded as a file `by` supplied. One original and no script: an original Word, PDF or HTML
    file is converted again, here, and the result recorded (`convert`); a text original is the starting text itself.
    Where the loaded text differs from that starting text, an `edit` by `by` records it. With a script: one `build`
    from the sources and the script."""
    if origin is None or not (origin.sources or origin.script):
        params = {"name": name, **({"note": origin.note} if origin and origin.note else {})}
        return Recorded(record(store, "file", EXECUTORS["file"], params, [], loaded, by), [], None, None)
    if not origin.sources:
        raise LedgerError("--built-with needs the files the script read (--from)")
    if origin.script is None and len(origin.sources) > 1:
        raise LedgerError(
            "a text converted or copied from an original has one --from; a text made from several "
            "files names the script that made it (--built-with)"
        )
    srcs = [source(store, s, by) for s in origin.sources]
    if origin.script is not None:
        script, _, script_name = source(store, origin.script, by)
        params = {"script": str(script), "script_name": script_name, "note": origin.note}
        ref = record(store, "build", EXECUTORS["build"], params, [r for r, _, _ in srcs] + [script], loaded, by)
        return Recorded(ref, [], None, None)
    (src, data, src_name) = srcs[0]
    warnings: list[str] = []
    start = src
    # Only an original (a download or a supplied file) is converted: a convert or edit record is already text,
    # though it carries the original's name.
    original = step_kind(_spec(_get(store, src)).get("executor", "")) in ("fetch", "file")
    if original and Path(src_name).suffix.lower() in CONVERTIBLE:
        from citata import convert as conversion  # its parsers are imported when used: the convert extra

        try:
            with tempfile.TemporaryDirectory() as d:  # convert reads a path; these are the recorded bytes
                tmp = Path(d) / ("original" + Path(src_name).suffix.lower())
                tmp.write_bytes(data)
                c = conversion.convert(tmp, origin.root, origin.headings)
        except ImportError as e:
            raise LedgerError(
                f"converting {src_name} needs the convert extra (pip install 'citata[convert]'): {e}"
            ) from None
        except conversion.ConversionError as e:
            raise LedgerError(f"{src_name}: {e}") from None
        warnings = list(c.warnings)
        params = {"root": origin.root, "headings": origin.headings, "warnings": warnings, "name": src_name}
        start = record(store, "convert", f"citata.convert@{tool_version()}", params, [src], c.text.encode(), by)
    if start.sha256 != sha256(loaded):
        start = record(store, "edit", EXECUTORS["edit"], {"note": origin.note, "name": name}, [start], loaded, by)
    url, at = None, None
    v = _get(store, src)
    if v.id.startswith("fetch."):
        p = _spec(v)["params"]
        url, at = p["final_url"], dt.datetime.fromisoformat(p["fetched_at"])
    return Recorded(start, warnings, url, at)


def _walk(store: ArtifactStore, ref: Ref | str) -> tuple[list[ArtifactVersion], list[str]]:
    """A ledger version and every version it was made from that resolves, each once, the version itself first; and
    the steps that do not resolve (deleted), each as the error naming it. The walk goes on past a missing step."""
    out: dict[tuple[str, int], ArtifactVersion] = {}
    missing: list[str] = []
    todo: list[Ref | str] = [ref]
    while todo:
        try:
            v = _get(store, todo.pop())
        except LedgerError as e:
            if str(e) not in missing:
                missing.append(str(e))
            continue
        if (v.id, v.version) not in out:
            out[(v.id, v.version)] = v
            todo.extend(_inputs(v))
    return list(out.values()), missing


def chain(store: ArtifactStore, ref: Ref | str) -> list[ArtifactVersion]:
    """A ledger version and every version it was made from, each once, the version itself first. A step that is
    missing (deleted) raises LedgerError naming it."""
    steps, missing = _walk(store, ref)
    if missing:
        raise LedgerError("; ".join(missing))
    return steps


def _pinned(store: ArtifactStore, v: ArtifactVersion, holder: str) -> bool:
    return any(r["holder"] == holder for r in store.retention_roots(v.id, v.version, kind=PIN_KIND))


def pin(store: ArtifactStore, ref: Ref | str, holder: str, by: str | None) -> list[ArtifactVersion]:
    """Pin a loaded text and every step it was made from, each under `holder`. A pin on the text alone would keep
    its inputs from garbage collection, but not from an explicit delete (vestigo lets an explicit delete take a
    version that a kept one descends from); a pin on each step keeps each one, by the store and by its guards.
    Returns the versions newly pinned. A step that is missing does not stop the others being pinned; it raises
    LedgerError naming it once they are."""
    steps, missing = _walk(store, ref)
    made = []
    for v in steps:
        if not _pinned(store, v, holder):
            store.retain(v.id, v.version, kind=PIN_KIND, holder=holder, created_by=by)
            made.append(v)
    if missing:
        raise LedgerError("; ".join(missing))
    return made


def holder(cite_key: str, version_date: dt.date) -> str:
    return f"citata {cite_key}@{version_date.isoformat()}"


# --------------------------------------------------------------------------------------------------------------------
# Reading back
# --------------------------------------------------------------------------------------------------------------------
def _spec(v: ArtifactVersion) -> dict[str, Any]:
    return json.loads(v.transform_spec or "{}")


def _inputs(v: ArtifactVersion) -> list[str]:
    return list(json.loads(v.input_versions or "{}").values())


def step_kind(executor: str) -> str:
    return executor.removeprefix("citata.").split("@", 1)[0]


def trace(store: ArtifactStore, ref: Ref | str, depth: int = 0) -> dict[str, Any]:
    """The record of one ledger version: the step that made it (kind, tool, parameters, who, when, its bytes' hash)
    and, traced the same way, what it was made from."""
    v = _get(store, ref)
    spec = _spec(v)
    out: dict[str, Any] = {
        "ref": f"{v.id}@v={v.version}",
        "step": step_kind(spec.get("executor", "")),
        "tool": spec.get("executor"),
        "params": spec.get("params", {}),
        "by": v.principal,
        "at": dt.datetime.fromtimestamp(v.created_at, dt.UTC).isoformat() if v.created_at is not None else None,
        "sha256": v.content_sha256,
        "size": v.byte_size,
        "inputs": [],
    }
    if depth < MAX_DEPTH:
        out["inputs"] = [trace(store, i, depth + 1) for i in _inputs(v)]
    return out


def origin_summary(t: dict[str, Any]) -> dict[str, Any]:
    """A trace in brief: `kind` is 'fetched' (the text, or the original it was converted from, was downloaded by
    citata), 'built' (a script made it) or 'supplied' (a person gave the file); `edited_by_hand`, whether a person
    changed the text after conversion; `urls`, where the downloaded files came from."""
    urls: list[str] = []
    kinds: set[str] = set()

    def walk(node: dict[str, Any]) -> None:
        kinds.add(node["step"])
        if node["step"] == "fetch":
            urls.append(node["params"]["final_url"])
        for i in node["inputs"]:
            walk(i)

    walk(t)
    kind = "built" if "build" in kinds else "fetched" if urls else "supplied"
    return {"kind": kind, "edited_by_hand": "edit" in kinds, "urls": list(dict.fromkeys(urls))}


def edits(store: ArtifactStore, t: dict[str, Any]) -> list[str]:
    """The hand edits in a trace, each as a unified diff of the text before and after, headed by who and why."""
    out: list[str] = []

    def walk(node: dict[str, Any]) -> None:
        if node["step"] == "edit" and node["inputs"]:  # past MAX_DEPTH a node's inputs are not traced
            before = node["inputs"][0]
            a = read(store, before["ref"]).decode("utf-8", "replace").splitlines(keepends=True)
            b = read(store, node["ref"]).decode("utf-8", "replace").splitlines(keepends=True)
            head = f"# edit {node['ref']} by {node['by']} at {node['at']}: {node['params'].get('note') or ''}\n"
            out.append(head + "".join(difflib.unified_diff(a, b, before["ref"], node["ref"])))
        for i in node["inputs"]:
            walk(i)

    walk(t)
    return out


def check_loaded(
    conn: psycopg.Connection[Any], store: ArtifactStore, repin: bool = False
) -> tuple[list[str], list[str]]:
    """Each version's ledger record and every step it was made from: each resolves, its bytes are there and match
    their recorded SHA-256, the text's hash to the version's source_hash, and each is pinned (with `repin`, a missing
    pin is made). Returns the problems found, and the steps pinned again."""
    problems: list[str] = []
    repinned: list[str] = []
    rows = conn.execute(
        """SELECT w.cite_key, v.version_date, v.source_hash, v.ledger_ref, v.loaded_by
             FROM kb.version v JOIN kb.work w USING (work_id) WHERE v.ledger_ref IS NOT NULL
            ORDER BY 1, 2"""
    ).fetchall()
    for r in rows:
        name = f"{r['cite_key']}@{r['version_date']}"
        # A missing or damaged step is reported, and the others are still checked and pinned: one broken input must
        # not leave the rest of the chain, the loaded text included, open to deletion.
        steps, missing = _walk(store, r["ledger_ref"])
        problems.extend(f"{name}: {m}" for m in missing)
        for v in steps:
            ref = f"{v.id}@v={v.version}"
            try:
                data = read(store, ref)
            except LedgerError as e:
                problems.append(f"{name}: {e}")
                continue
            except OSError as e:  # the blob store itself: missing directory, no permission
                problems.append(f"{name}: {ref}: {e}")
                continue
            if ref == r["ledger_ref"] and sha256(data) != r["source_hash"]:
                problems.append(f"{name}: {r['ledger_ref']} holds other bytes than the version loaded")
        h = holder(r["cite_key"], r["version_date"])
        for v in steps:
            if _pinned(store, v, h):
                continue
            if repin:
                store.retain(v.id, v.version, kind=PIN_KIND, holder=h, created_by=r["loaded_by"])
                repinned.append(f"{name}: {v.id}@v={v.version}")
            else:
                problems.append(f"{name}: {v.id}@v={v.version} is not pinned (`citata verify --ledger --repin`)")
    return problems, repinned
