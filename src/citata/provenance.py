"""Where a version's text came from: the files the loading pipeline handled and the steps between them.

    fetch    `citata fetch URL` downloads a file, stores its bytes and records the URL (and where redirects led),
             the time, the server's status and headers, and who fetched it.
    convert  a load that names its original (`--from FILE`) runs `citata convert` on it again, with the options
             given, and stores the result: the text the person started from.
    edit     where the text loaded differs from that converted text, a person changed it by hand: both files are
             kept, so the change is their difference (`citata trace --diff`).
    build    a text made by a script from other files (a law consolidated from its amendments): the script and
             its inputs are stored with it (`--built-with SCRIPT --from INPUT ...`).

Every file is a kb.file, its bytes in the object store under their SHA-256; fetches and steps are kb.fetch and
kb.step. All of it is append-only in the database. `trace` walks back from a version's own file to the files that
were downloaded, and `origin` sums that up for kb_get. A version loaded without `--from` has no recorded origin, and
says so.
"""

from __future__ import annotations

import datetime as dt
import difflib
import email.utils
import importlib.metadata
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from psycopg.types.json import Jsonb

from citata import objstore

MEDIA_BY_SUFFIX = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".html": "text/html",
    ".htm": "text/html",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".py": "text/x-python",
    ".sh": "text/x-shellscript",
}
CONVERTIBLE = (".docx", ".pdf", ".html", ".htm")
HEADERS_KEPT = ("content-type", "content-length", "last-modified", "etag", "date", "content-disposition", "server")
MAX_FETCH = 200 * 1024 * 1024  # bytes: a law or a standard is far smaller; a bigger answer is not a document
TIMEOUT = 60  # seconds
MAX_DEPTH = 20  # steps followed back from a version's file


class ProvenanceError(Exception):
    """A fetch that failed, or a load whose stated origin does not hold together."""


def tool_version() -> str:
    try:
        return f"citata {importlib.metadata.version('citata')}"
    except importlib.metadata.PackageNotFoundError:
        return "citata (version unknown)"


def media_type(name: str, given: str | None = None) -> str:
    """A media type the schema accepts: the one given (a server's Content-Type, its parameters dropped), else the
    file name's, else application/octet-stream."""
    if given:
        t = given.split(";", 1)[0].strip().lower()
        if re.fullmatch(r"[a-z]+/[a-z0-9.+-]+", t):
            return t
    return MEDIA_BY_SUFFIX.get(Path(name).suffix.lower(), "application/octet-stream")


def record_file(
    conn, data: bytes, name: str | None, by: str, media: str | None = None, pending: list[bytes] | None = None
) -> str:
    """Store a file's bytes and record it, inside the caller's transaction; returns its hash. A file already recorded
    is kept as first recorded. With `pending`, the bytes are left for the caller to store (`objstore.put`) at the
    end of its transaction instead. The object's advisory lock is held until commit, so `verify --remove-orphans` never
    deletes it meanwhile."""
    h = objstore.hash_of(data)
    conn.execute("SELECT pg_advisory_xact_lock_shared(%s)", (objstore.lock_key(h),))
    conn.execute(
        """INSERT INTO kb.file (file_hash, media_type, size, name, added_by) VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (file_hash) DO NOTHING""",
        (h, media or media_type(name or ""), len(data), name, by),
    )
    if pending is None:
        objstore.put(data)
    else:
        pending.append(data)  # the caller stores it last, once nothing else can refuse the load
    return h


@dataclass
class Fetched:
    file_hash: str
    data: bytes
    final_url: str
    status: int
    headers: dict[str, str]
    fetched_at: dt.datetime


def download(url: str) -> Fetched:
    """GET a URL (redirects followed). Refused for anything but http(s), an error status, or an answer past
    MAX_FETCH bytes."""
    if not re.match(r"^https?://", url):
        raise ProvenanceError(f"{url}: only http and https URLs are fetched")
    req = urllib.request.Request(url, headers={"User-Agent": tool_version().replace(" ", "/")})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = r.read(MAX_FETCH + 1)
            if len(data) > MAX_FETCH:
                raise ProvenanceError(f"{url}: more than {MAX_FETCH} bytes; not a document")
            headers = {k.lower(): v for k, v in r.headers.items() if k.lower() in HEADERS_KEPT}
            return Fetched(objstore.hash_of(data), data, r.geturl(), r.status, headers, dt.datetime.now(dt.UTC))
    except urllib.error.HTTPError as e:
        raise ProvenanceError(f"{url}: the server answered {e.code} {e.reason}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ProvenanceError(f"{url}: {e}") from None


def file_name(f: Fetched, url: str) -> str:
    """The name a fetched file goes by: the server's Content-Disposition filename, else the URL path's last part,
    else its hash."""
    cd = f.headers.get("content-disposition", "")
    m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd)
    name = m.group(1) if m else Path(urllib.request.url2pathname(f.final_url.split("?", 1)[0])).name
    name = re.sub(r"[/\\\x00]", "_", name).strip(". ")
    return name or f.file_hash[:16]


def record_fetch(conn, url: str, f: Fetched, by: str) -> int:
    """Store a downloaded file and record where it came from, in one transaction; returns the fetch's id."""
    with conn.transaction():
        record_file(conn, f.data, file_name(f, url), by, media_type(file_name(f, url), f.headers.get("content-type")))
        row = conn.execute(
            """INSERT INTO kb.fetch (url, final_url, file_hash, fetched_at, fetched_by, http_status, headers)
               VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING fetch_id""",
            (url, f.final_url, f.file_hash, f.fetched_at, by, f.status, Jsonb(f.headers)),
        ).fetchone()
    return row["fetch_id"]


def add_step(
    conn,
    kind: str,
    output: str,
    inputs: list[tuple[str, str]],
    tool: str,
    by: str,
    params: dict | None = None,
    warnings: list[str] | None = None,
    note: str | None = None,
) -> int:
    """Record a step that made file `output` from `inputs` ([(hash, 'source' | 'script')]), inside the caller's
    transaction."""
    row = conn.execute(
        """INSERT INTO kb.step (kind, output_hash, tool, params, warnings, note, done_by)
           VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING step_id""",
        (kind, output, tool, Jsonb(params or {}), Jsonb(warnings or []), note, by),
    ).fetchone()
    for h, role in dict(inputs).items():
        conn.execute(
            "INSERT INTO kb.step_input (step_id, file_hash, role) VALUES (%s, %s, %s)", (row["step_id"], h, role)
        )
    return row["step_id"]


@dataclass
class Origin:
    """What a load was made from, as the librarian states it: the original files (`sources`), and a script that
    built the text from them, or the conversion options for one original."""

    sources: list[Path] = field(default_factory=list)
    script: Path | None = None
    root: str | None = None
    headings: bool = False
    note: str | None = None


def record_origin(conn, origin: Origin, loaded_hash: str, by: str, pending: list[bytes] | None = None) -> list[str]:
    """Record how the loaded text was made, inside the load's transaction. Returns warnings (the conversion's).

    One original and no script: an original Word, PDF or HTML file is converted again, here, and the result
    stored (`convert`); a text original is the starting text itself. Where the loaded text differs from that
    starting text, an `edit` step by hand records it. With a script: one `build` step from the sources and the
    script."""
    if not origin.sources:
        if origin.script:
            raise ProvenanceError("--built-with needs the files the script read (--from)")
        return []
    if origin.script is None and len(origin.sources) > 1:
        raise ProvenanceError(
            "a text converted or copied from an original has one --from; a text made from several "
            "files names the script that made it (--built-with)"
        )
    if origin.script is not None:
        inputs = [(record_file(conn, p.read_bytes(), p.name, by, pending=pending), "source") for p in origin.sources]
        inputs.append(
            (record_file(conn, origin.script.read_bytes(), origin.script.name, by, pending=pending), "script")
        )
        add_step(conn, "build", loaded_hash, inputs, origin.script.name, by, note=origin.note)
        return []
    src = origin.sources[0]
    data = src.read_bytes()
    src_hash = record_file(conn, data, src.name, by, pending=pending)
    warnings: list[str] = []
    if src.suffix.lower() in CONVERTIBLE:
        from citata import convert as conversion  # the convert extra

        c = conversion.convert(src, origin.root, origin.headings)
        warnings = list(c.warnings)
        start = c.text.encode("utf-8")
        suffix = ".md" if origin.headings else ".txt"
        start_hash = record_file(conn, start, Path(src.name).with_suffix(suffix).name, by, pending=pending)
        params = {k: v for k, v in (("root", origin.root), ("headings", origin.headings)) if v}
        add_step(conn, "convert", start_hash, [(src_hash, "source")], tool_version(), by, params, warnings)
    else:
        start, start_hash = data, src_hash
    if start_hash != loaded_hash:
        add_step(conn, "edit", loaded_hash, [(start_hash, "source")], "by hand", by, note=origin.note)
    return warnings


def fetches_of(conn, file_hash: str) -> list[dict]:
    return conn.execute(
        """SELECT fetch_id, url, final_url, fetched_at, fetched_by, http_status, headers FROM kb.fetch
            WHERE file_hash = %s ORDER BY fetched_at""",
        (file_hash,),
    ).fetchall()


def trace(conn, file_hash: str, depth: int = 0) -> dict:
    """The record of one file: what it is, where it was fetched from, and the steps that made it, each with its
    inputs traced the same way."""
    f = conn.execute("SELECT * FROM kb.file WHERE file_hash = %s", (file_hash,)).fetchone()
    out: dict = {
        "file": file_hash,
        "name": f["name"] if f else None,
        "media_type": f["media_type"] if f else None,
        "size": f["size"] if f else None,
        "fetched": [{**r, "fetched_at": r["fetched_at"].isoformat()} for r in fetches_of(conn, file_hash)],
        "made_by": [],
    }
    if depth >= MAX_DEPTH:
        return out
    for s in conn.execute("SELECT * FROM kb.step WHERE output_hash = %s ORDER BY step_id", (file_hash,)).fetchall():
        inputs = conn.execute(
            "SELECT file_hash, role FROM kb.step_input WHERE step_id = %s ORDER BY role DESC, file_hash",
            (s["step_id"],),
        ).fetchall()
        out["made_by"].append(
            {
                "step": s["kind"],
                "tool": s["tool"],
                "params": s["params"],
                "warnings": s["warnings"],
                "note": s["note"],
                "by": s["done_by"],
                "at": s["done_at"].isoformat(),
                "inputs": [{"role": i["role"], **trace(conn, i["file_hash"], depth + 1)} for i in inputs],
            }
        )
    return out


def origin_summary(t: dict) -> dict:
    """A trace in brief, for kb_get: `kind` is 'fetched' (the text, or the original it was converted from, was
    downloaded by citata), 'built' (a script made it), or 'unrecorded'; `edited_by_hand` whether a person changed
    the text after conversion; `urls`, where the downloaded files came from."""
    urls: list[str] = []
    kinds: set[str] = set()

    def walk(node: dict) -> None:
        urls.extend(f["final_url"] for f in node["fetched"])
        for s in node["made_by"]:
            kinds.add(s["step"])
            for i in s["inputs"]:
                walk(i)

    walk(t)
    kind = "built" if "build" in kinds else "fetched" if urls else "unrecorded"
    return {"kind": kind, "edited_by_hand": "edit" in kinds, "urls": list(dict.fromkeys(urls))}


def edits(conn, t: dict) -> list[str]:
    """The hand edits in a trace, each as a unified diff of the text before and after."""
    out: list[str] = []

    def walk(node: dict) -> None:
        for s in node["made_by"]:
            if s["step"] == "edit":
                before = s["inputs"][0]
                a = objstore.get(before["file"]).decode("utf-8", "replace").splitlines(keepends=True)
                b = objstore.get(node["file"]).decode("utf-8", "replace").splitlines(keepends=True)
                out.append(
                    "".join(
                        difflib.unified_diff(
                            a, b, before["name"] or before["file"][:12], node["name"] or node["file"][:12]
                        )
                    )
                )
            for i in s["inputs"]:
                walk(i)

    walk(t)
    return out


def http_date(s: str | None) -> dt.datetime | None:
    """A Last-Modified or Date header as a time, None if absent or unreadable."""
    if not s:
        return None
    try:
        return email.utils.parsedate_to_datetime(s)
    except (TypeError, ValueError):
        return None
