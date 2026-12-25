"""Command line: set up the database, load and confirm documents, run the servers.

`uv run citata --help` lists the commands; each has its own `--help`. The database is the one named by
CITATA_DSN. Exit codes: 0 done, 1 a file failed its profile's checks (`check`) or the object store is missing or
has damaged files (`verify`), 2 a write was refused (by citata or by the database's own controls: a repeated
version, overlapping dates, a change to confirmed text) or the arguments were wrong.
"""

import datetime as dt
import enum
import json
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import psycopg
import typer
from vestigo.store import ArtifactStore

from citata import db, load, objstore, provenance
from citata.db import connect, install_schema
from citata.split import UnknownProfile, split

app = typer.Typer(
    name="citata",
    help="Knowledge base of precisely cited text.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)
corpus_app = typer.Typer(help="Manage corpora.", no_args_is_help=True)
app.add_typer(corpus_app, name="corpus")


class Reason(enum.StrEnum):
    amended = "amended"
    repealed = "repealed"


class RelationKind(enum.StrEnum):
    amends = "amends"
    repeals = "repeals"
    interprets = "interprets"
    implements = "implements"
    cites = "cites"


def _date(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


# Typer has no date type; these parse ISO dates and show the format in --help.
DateOpt = Annotated[dt.date, typer.Option(parser=_date, metavar="YYYY-MM-DD")]
OptDateOpt = Annotated[dt.date | None, typer.Option(parser=_date, metavar="YYYY-MM-DD")]
DateArg = Annotated[dt.date, typer.Argument(parser=_date, metavar="VERSION_DATE")]
ExistingFile = Annotated[Path, typer.Argument(exists=True, dir_okay=False, readable=True)]


@contextmanager
def _refusals() -> Generator[None, None, None]:
    """Report a refused write, by citata or by the database, without a traceback, and exit with code 2."""
    try:
        yield
    except load.LoadRefused as e:
        typer.echo(f"refused: {e}", err=True)
        for p in e.problems:
            typer.echo(f"  - {p}", err=True)
        raise typer.Exit(2) from None
    except psycopg.DatabaseError as e:  # constraints, the schema's own triggers, a schema already there, bad text
        typer.echo(f"refused by the database: {e.diag.message_primary or e}", err=True)
        if e.diag.message_detail:
            typer.echo(f"  {e.diag.message_detail}", err=True)
        raise typer.Exit(2) from None
    except UnknownProfile as e:
        typer.echo(f"refused: {e.args[0]}", err=True)
        raise typer.Exit(2) from None
    except (db.SchemaOutOfDate, db.SearchIndexExists) as e:
        typer.echo(f"refused: {e}", err=True)
        raise typer.Exit(2) from None
    except (provenance.LedgerError, provenance.FetchError) as e:
        typer.echo(f"refused: {e}", err=True)
        raise typer.Exit(2) from None
    except (objstore.ObjectError, OSError) as e:  # the object store: a damaged copy, no space, no permission
        typer.echo(f"refused by the object store: {e}", err=True)
        raise typer.Exit(2) from None


@contextmanager
def _ledger(required: bool = False, create: bool = False) -> Generator[ArtifactStore | None, None, None]:
    """The ingestion ledger where CITATA_LEDGER names its directory; None where it does not, unless required."""
    if not (required or provenance.configured()):
        yield None
        return
    store = provenance.open_ledger(create=create)
    try:
        yield store
    finally:
        store.close()


@app.command()
def init(
    bm25: Annotated[
        bool, typer.Option(help="Also create the BM25 ranking for bm25:<name> corpora (needs pg_textsearch).")
    ] = False,
    pg_search: Annotated[bool, typer.Option(help="Also create the ParadeDB BM25 index (needs pg_search).")] = False,
) -> None:
    """Create the kb schema, and, where CITATA_LEDGER is set, the ingestion ledger's schema with its guards."""
    with _refusals(), connect() as conn:
        install_schema(conn, pg_search=pg_search, bm25=bm25)
        with _ledger(create=True) as ledger:
            if ledger is not None:
                provenance.install_guards(ledger)


@app.command()
def upgrade(
    check: Annotated[
        bool, typer.Option(help="Only list the upgrades the database lacks; exit 1 if there are any.")
    ] = False,
) -> None:
    """Bring the database's schema up to this version of citata: apply the upgrades it lacks, in order, each in
    its own transaction. Take a backup first. The servers refuse to start until this has run."""
    with _refusals(), connect() as conn:
        if check:
            todo = db.pending(conn)
            typer.echo("\n".join(todo) if todo else "up to date")
            raise typer.Exit(1 if todo else 0)
        done = db.upgrade(conn)
    typer.echo("applied: " + ", ".join(done) if done else "up to date")


class SearchKind(enum.StrEnum):
    bm25 = "bm25"
    pg_search = "pg_search"


@app.command("add-search")
def add_search(kind: SearchKind) -> None:
    """Add an optional search index to a database made without it: bm25 (pg_textsearch, for bm25:<name> corpora)
    or pg_search (ParadeDB, for pdb:<name>). The server must have the extension. Then change a corpus's tokenizer
    and run citata reindex."""
    with _refusals(), connect() as conn:
        db.add_search(conn, kind.value)
    typer.echo(f"added {kind.value}")


@corpus_app.command("add")
def corpus_add(
    key: str,
    title: Annotated[str, typer.Option()],
    language: Annotated[str, typer.Option(help="Language code, such as zh or en.")],
    tokenizer: Annotated[str, typer.Option(help="cjk_bigram, pg:<config>, bm25:<name> or pdb:<name>.")],
    profile: Annotated[
        str, typer.Option(help="Splitter profile: legal_zh, clauses_zh, decimal, headings or sections.")
    ],
    read_rule: Annotated[str, typer.Option(help="Who may read it: 'all', or the key of one group.")] = "all",
    confirmation: Annotated[
        bool, typer.Option(help="Versions wait for a librarian to confirm them before they are live.")
    ] = True,
    effective_dates: Annotated[
        bool, typer.Option(help="Versions have dates in force; turn off for papers and guides.")
    ] = True,
) -> None:
    """Add a corpus."""
    with _refusals(), connect() as conn:
        load.add_corpus(conn, key, title, language, tokenizer, profile, read_rule, confirmation, effective_dates)


@app.command()
def check(
    file: ExistingFile,
    profile: Annotated[str, typer.Option()],
    show: Annotated[bool, typer.Option(help="List the provisions.")] = False,
) -> None:
    """Split a file and run its profile's checks, writing nothing."""
    with _refusals():
        r = split(load.read_text(file)[1], profile)
    if show:
        for s in r.provisions:
            typer.echo(f"{s.path}\t{s.heading_path}\t{s.body[:40]!r}")
    typer.echo(f"{len(r.provisions)} provisions; " + ("passed every check" if r.ok else f"{len(r.problems)} problems"))
    for p in r.problems:
        typer.echo(f"  - {p}")
    if not r.ok:
        raise typer.Exit(1)


@app.command()
def convert(
    file: ExistingFile,
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Where to write the text; default: FILE with .txt (.md with --headings)."),
    ] = None,
    root: Annotated[
        str | None,
        typer.Option(
            help="HTML only: the id or tag name of the element that holds the text (default: <main>, else <body>)."
        ),
    ] = None,
    headings: Annotated[
        bool,
        typer.Option(
            "--headings",
            help="HTML and PDF: mark headings with Markdown's # by outline level, for the headings profile.",
        ),
    ] = False,
) -> None:
    r"""Convert a Word (.docx), PDF or HTML file to text, one paragraph per line, for a person to proofread and load.

    Needs the convert extra (pip install 'citata\[convert]'). Lists what the conversion could not do (pages with no
    text layer, Word's automatic numbering). Never overwrites a file."""
    from citata import convert as conversion

    out = output or file.with_suffix(".md" if headings else ".txt")
    if out.exists():
        typer.echo(f"refused: {out} exists", err=True)
        raise typer.Exit(2)
    try:
        c = conversion.convert(file, root, headings)
    except ImportError as e:
        typer.echo(f"refused: conversion needs the convert extra (pip install 'citata[convert]'): {e}", err=True)
        raise typer.Exit(2) from None
    except conversion.ConversionError as e:  # not a format it converts, or a damaged file
        typer.echo(f"refused: {e}", err=True)
        raise typer.Exit(2) from None
    if not c.text.strip():  # a scan: nothing to proofread, and an empty file would stand in the way of the next try
        for w in c.warnings:
            typer.echo(f"warning: {w}", err=True)
        typer.echo(f"refused: no text in {file.name}; nothing written", err=True)
        raise typer.Exit(2)
    try:
        with open(out, "x", encoding="utf-8") as f:
            f.write(c.text)
    except OSError as e:  # created meanwhile, no permission, no space
        typer.echo(f"refused: cannot write {out}: {e}", err=True)
        raise typer.Exit(2) from None
    for w in c.warnings:
        typer.echo(f"warning: {w}", err=True)
    typer.echo(f"wrote {out}: {c.text.count(chr(10))} lines")


@app.command("load")
def load_cmd(
    file: ExistingFile,
    corpus: Annotated[str, typer.Option()],
    work: Annotated[str, typer.Option(help="Citation key of the work.")],
    title: Annotated[str, typer.Option(help="As this version gives it; an amendment may rename a work.")],
    version_date: DateOpt,
    effective_from: OptDateOpt = None,
    promulgated_on: OptDateOpt = None,
    source_url: Annotated[str | None, typer.Option()] = None,
    issuer: Annotated[str | None, typer.Option()] = None,
    doc_type: Annotated[str | None, typer.Option()] = None,
    doc_number: Annotated[str | None, typer.Option(help="The issuer's number of this version.")] = None,
    sources: Annotated[
        list[str] | None,
        typer.Option(
            "--from",
            help="The original this text was made from: a ledger record (id@v=N, as `citata fetch` prints it) or a "
            "file (Word, PDF, HTML or text; one fetched with `citata fetch` is found by its bytes). Converted again "
            "and recorded, so a hand correction is the difference. Repeat for the inputs of --built-with.",
        ),
    ] = None,
    built_with: Annotated[
        str | None, typer.Option(help="The script that built this text from the --from files (a file or id@v=N).")
    ] = None,
    convert_root: Annotated[
        str | None, typer.Option(help="As `citata convert --root`, for the --from original.")
    ] = None,
    convert_headings: Annotated[
        bool, typer.Option("--convert-headings", help="As `citata convert --headings`, for the --from original.")
    ] = False,
    note: Annotated[
        str | None, typer.Option(help="Why the text was corrected or built so, kept with the step.")
    ] = None,
    by: Annotated[str | None, typer.Option(help="Who loads it; default: CITATA_PERSON, else the login.")] = None,
) -> None:
    """Load one version of a work. Refused unless the file passes its profile's checks. Where CITATA_LEDGER is set,
    where the text came from is recorded in the ingestion ledger first (see `citata trace`)."""
    for s in [*(sources or []), *([built_with] if built_with else [])]:
        if not provenance.is_ref(s) and not Path(s).is_file():
            typer.echo(f"refused: {s} is neither a ledger record (id@v=N) nor a file", err=True)
            raise typer.Exit(2)
    stated = bool(sources or built_with or note)
    origin = provenance.Origin(list(sources or []), built_with, convert_root, convert_headings, note)
    with _refusals(), connect() as conn, _ledger(required=stated) as ledger:
        vid, r = load.load_version(
            conn,
            corpus,
            work,
            title,
            file,
            version_date,
            effective_from=effective_from,
            promulgated_on=promulgated_on,
            source_url=source_url,
            issuer=issuer,
            doc_type=doc_type,
            doc_number=doc_number,
            by=_person(by),
            origin=origin if stated else None,
            ledger=ledger,
        )
    for w in r.warnings:
        typer.echo(f"warning: {w}", err=True)
    typer.echo(json.dumps({"version_id": vid, "provisions": len(r.provisions), "warnings": r.warnings}))


@app.command()
def confirm(
    work: str,
    version_date: DateArg,
    by: Annotated[str, typer.Option(help="Who confirms (the librarian).")],
    effective_from: OptDateOpt = None,
    title: Annotated[str | None, typer.Option(help="Corrects the title it was loaded with.")] = None,
    doc_number: Annotated[
        str | None, typer.Option(help="Corrects or adds the issuer's number; empty removes it.")
    ] = None,
) -> None:
    """Confirm a version; the version it replaces ends."""
    with _refusals(), connect() as conn:
        load.confirm(conn, work, version_date, by, effective_from, title=title, doc_number=doc_number)


@app.command()
def end(
    work: str,
    version_date: DateArg,
    on: DateOpt,
    reason: Annotated[Reason, typer.Option()],
) -> None:
    """Record the end of a confirmed version."""
    with _refusals(), connect() as conn:
        load.end_version(conn, work, version_date, on, reason.value)


@app.command()
def relate(kind: RelationKind, source: str, target: str) -> None:
    """Link two works or provisions by citation key."""
    with _refusals(), connect() as conn:
        load.add_relation(conn, kind.value, source, target)


@app.command()
def synonym(
    corpus: str,
    term: str,
    equivalent: str,
    by: Annotated[str, typer.Option()],
) -> None:
    """Add a pair of equivalent search terms."""
    with _refusals(), connect() as conn:
        load.add_synonym(conn, corpus, term, equivalent, by)


@app.command()
def synonyms(
    corpus: str,
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    by: Annotated[str, typer.Option()],
) -> None:
    """Add a list of equivalent search terms from a file: one group per line, terms separated by tabs, # for
    comments. Pairs already there are skipped. Synonyms are read at query time, so no reindex is needed."""
    with _refusals(), connect() as conn:
        try:
            text = file.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as e:
            raise load.LoadRefused(f"{file.name} is not UTF-8") from e
        n = load.add_synonyms(conn, corpus, load.read_synonyms(text), by)
    typer.echo(f"{n} pairs added")


@app.command()
def names(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    by: Annotated[str, typer.Option()],
) -> None:
    """Add names that provisions are known by but do not contain (such as crime names) from a file: work, path,
    name and source, separated by tabs, one name a line. A search for a name finds its provision."""
    with _refusals(), connect() as conn:
        try:
            text = file.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as e:
            raise load.LoadRefused(f"{file.name} is not UTF-8") from e
        n = load.add_names(conn, load.read_names(text), by)
    typer.echo(f"{n} names added")


@app.command()
def reindex(corpus: Annotated[str | None, typer.Option(help="Only this corpus.")] = None) -> None:
    """Rebuild the full-text index."""
    with _refusals(), connect() as conn:
        n = load.reindex(conn, corpus)
    typer.echo(f"{n} provisions indexed")


@app.command()
def verify(
    remove_orphans: Annotated[
        bool, typer.Option(help="Delete orphaned and temporary files older than the grace period.")
    ] = False,
    grace_minutes: Annotated[int, typer.Option(min=0, help="Leave files younger than this alone.")] = 60,
    ledger_check: Annotated[
        bool,
        typer.Option(
            "--ledger",
            help="Also check each version's ingestion ledger record: present, the same bytes, pinned.",
        ),
    ] = False,
    repin: Annotated[
        bool, typer.Option(help="With --ledger, pin a loaded text, or a step it was made from, whose pin is missing.")
    ] = False,
) -> None:
    """Check every file in the object store against its hash and against the database."""
    from citata.verify import verify as run_verify

    ledger_problems: list[str] = []
    repinned: list[str] = []
    with _refusals(), connect() as conn:
        r = run_verify(conn, remove_orphans=remove_orphans, grace=dt.timedelta(minutes=grace_minutes))
        if ledger_check:
            with _ledger(required=True) as ledger:
                assert ledger is not None
                ledger_problems, repinned = provenance.check_loaded(conn, ledger, repin=repin)
    typer.echo(f"{r.objects} files stored, {r.references} references")
    for h, ref in r.missing:
        typer.echo(f"  missing: {h} ({ref})")
    for h in r.damaged:
        typer.echo(f"  damaged: {h}")
    for h in r.orphans:
        typer.echo(f"  orphan: {h}" + (" (removed)" if h in r.removed else ""))
    for p in r.leftovers:
        typer.echo(f"  temporary file: {p}" + (" (removed)" if str(p) in r.removed else ""))
    typer.echo("store matches the database" if r.ok else f"{len(r.missing)} missing, {len(r.damaged)} damaged")
    for p in ledger_problems:
        typer.echo(f"  ledger: {p}")
    for p in repinned:
        typer.echo(f"  ledger: {p} was not pinned; pinned now")
    if ledger_check:
        typer.echo("ledger matches the database" if not ledger_problems else f"{len(ledger_problems)} ledger problems")
    if not r.ok or ledger_problems:
        raise typer.Exit(1)


def split_groups(groups: str) -> tuple[str, ...]:
    """'staff, legal' as ('staff', 'legal'), as the read API reads its groups header."""
    return tuple(g.strip() for g in groups.split(",") if g.strip())


def _person(by: str | None) -> str | None:
    return by or os.environ.get("CITATA_PERSON") or None


@app.command()
def fetch(
    url: str,
    output: Annotated[
        Path | None, typer.Option("--output", "-o", help="Where to write the file; default: its name, here.")
    ] = None,
    by: Annotated[str | None, typer.Option(help="Who fetches it; default: CITATA_PERSON, else the login.")] = None,
) -> None:
    """Download an original and record it in the ingestion ledger with where it came from (URL, redirects, time, the
    server's headers, who). Prints its ledger record (id@v=N): load the text made from it with
    `citata load ... --from id@v=N` (or --from FILE). Never overwrites a file."""
    with _refusals(), connect() as conn, _ledger(required=True) as ledger:
        assert ledger is not None
        who = _person(by) or conn.info.user
        ref, got = provenance.fetch(ledger, url, who)
        out = output or Path(provenance.file_name(got))
        if not provenance.save(got, out):
            typer.echo(f"refused: {out} exists with other content (recorded as {ref})", err=True)
            raise typer.Exit(2)
    typer.echo(json.dumps({"ledger": str(ref), "file": str(out), "sha256": ref.sha256, "final_url": got.final_url}))


@app.command()
def trace(
    ref: Annotated[str, typer.Argument(help="A version, KEY@YYYY-MM-DD, or a ledger record, id@v=N.")],
    diff: Annotated[bool, typer.Option("--diff", help="Also print each hand edit as a diff.")] = False,
) -> None:
    """Where a text came from, as JSON: the steps that made it (download, conversion, hand edits, a script), each
    with who, when, its tool and settings and its bytes' SHA-256, back to the URLs the originals were fetched from."""
    with _refusals(), connect() as conn, _ledger(required=True) as ledger:
        assert ledger is not None
        head: dict = {}
        if provenance.is_ref(ref):
            lref = ref
        else:
            key, _, day = ref.rpartition("@")
            try:
                version_date = _date(day)
            except ValueError:
                typer.echo(
                    f"refused: {ref} is neither a version (KEY@YYYY-MM-DD) nor a ledger record (id@v=N)", err=True
                )
                raise typer.Exit(2) from None
            v = load._version(conn, key, version_date)
            if v["ledger_ref"] is None:
                typer.echo(f"refused: {ref} was loaded without a ledger record", err=True)
                raise typer.Exit(2)
            lref = v["ledger_ref"]
            head = {"version": ref, "loaded_by": v["loaded_by"], "source_hash": v["source_hash"]}
        t = provenance.trace(ledger, lref)
        typer.echo(
            json.dumps({**head, "origin": provenance.origin_summary(t), "trace": t}, ensure_ascii=False, indent=2)
        )
        if diff:
            for d in provenance.edits(ledger, t):
                typer.echo(d)


@app.command()
def mcp(
    person: Annotated[str, typer.Option()],
    as_of: DateOpt,
    groups: Annotated[str, typer.Option(help="Comma-separated groups.")] = "",
    session: Annotated[str | None, typer.Option(help="Session id for the access log.")] = None,
    expand: Annotated[bool, typer.Option(help="Offer the expand_question prototype too.")] = False,
) -> None:
    """Run the MCP tool server on stdio."""
    from citata.mcp_server import run
    from citata.service import Session

    with _refusals(), connect() as conn:
        db.check_current(conn)
    run(Session(person=person, as_of=as_of, groups=split_groups(groups), session_id=session), expand=expand)


@app.command()
def serve(
    host: Annotated[str, typer.Option()] = "127.0.0.1",
    port: Annotated[int, typer.Option()] = 8000,
    workers: Annotated[int, typer.Option(min=1, help="Processes; each has its own pool of CITATA_DB_POOL.")] = 1,
    without_proxy_secret: Annotated[
        bool, typer.Option(help="Listen beyond this machine without CITATA_PROXY_SECRET (the network must ensure it).")
    ] = False,
) -> None:
    """Run the read API, the search page and the MCP endpoint (/mcp) for agents on other machines.

    Who is asking comes from the signing-in proxy's headers. On an address other than this machine's, the server
    refuses to start unless CITATA_PROXY_SECRET is set (the proxy sends it with every request), so that no one who
    reaches the port directly can name a person."""
    import ipaddress

    import uvicorn

    try:
        local = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = False
    if not local and not os.environ.get("CITATA_PROXY_SECRET") and not without_proxy_secret:
        typer.echo(
            f"refused: {host} is reachable from other machines, and without CITATA_PROXY_SECRET anyone who reaches "
            "it can name any person; set it (and have the proxy send it), or pass --without-proxy-secret",
            err=True,
        )
        raise typer.Exit(2)

    uvicorn.run("citata.web:app", factory=True, host=host, port=port, workers=workers, timeout_graceful_shutdown=30)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
