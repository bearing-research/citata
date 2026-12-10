"""Command line: set up the database, load and confirm documents, run the servers.

citata init [--pg-search]                     create the kb schema in the database named by CITATA_DSN
citata corpus add KEY --title ... --language zh --tokenizer cjk_bigram --profile legal_zh [--read-rule all]
citata check FILE --profile legal_zh          split a file and run the profile's checks; writes nothing
citata load FILE --corpus KEY --work KEY --title ... --version-date YYYY-MM-DD [--effective-from ...]
citata confirm WORK VERSION_DATE --by NAME [--effective-from ...]
citata end WORK VERSION_DATE --on YYYY-MM-DD --reason amended|repealed
citata relate KIND FROM TO                    KIND: amends, repeals, interprets, implements, cites
citata synonym CORPUS TERM EQUIVALENT --by NAME
citata reindex [--corpus KEY]
citata mcp --person NAME --as-of YYYY-MM-DD [--groups a,b] [--session ID]
citata serve [--host 127.0.0.1] [--port 8000]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

from citata import load
from citata.db import connect, install_schema
from citata.split import split


def _date(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="citata", description="Knowledge base of precisely cited text")
    sub = ap.add_subparsers(dest="cmd", required=True)

    ini = sub.add_parser("init", help="create the kb schema")
    ini.add_argument("--pg-search", action="store_true", help="also the ParadeDB BM25 index (needs pg_search)")

    c = sub.add_parser("corpus", help="add a corpus").add_subparsers(dest="action", required=True).add_parser("add")
    c.add_argument("key")
    c.add_argument("--title", required=True)
    c.add_argument("--language", required=True)
    c.add_argument("--tokenizer", required=True)
    c.add_argument("--profile", required=True)
    c.add_argument("--read-rule", default="all")
    c.add_argument("--no-confirmation", action="store_true", help="versions are live without a librarian")
    c.add_argument("--no-effective-dates", action="store_true", help="material with no 'in force' notion")

    k = sub.add_parser("check", help="split a file and run the checks, writing nothing")
    k.add_argument("file", type=Path)
    k.add_argument("--profile", required=True)
    k.add_argument("--show", action="store_true", help="list the provisions")

    ld = sub.add_parser("load", help="load one version of a work")
    ld.add_argument("file", type=Path)
    ld.add_argument("--corpus", required=True)
    ld.add_argument("--work", required=True, help="citation key of the work")
    ld.add_argument("--title", required=True)
    ld.add_argument("--version-date", type=_date, required=True)
    ld.add_argument("--effective-from", type=_date)
    ld.add_argument("--promulgated-on", type=_date)
    ld.add_argument("--source-url")
    ld.add_argument("--issuer")
    ld.add_argument("--doc-type")
    ld.add_argument("--doc-number")

    cf = sub.add_parser("confirm", help="confirm a version (the librarian)")
    cf.add_argument("work")
    cf.add_argument("version_date", type=_date)
    cf.add_argument("--by", required=True)
    cf.add_argument("--effective-from", type=_date)

    en = sub.add_parser("end", help="record the end of a confirmed version")
    en.add_argument("work")
    en.add_argument("version_date", type=_date)
    en.add_argument("--on", type=_date, required=True)
    en.add_argument("--reason", choices=("amended", "repealed"), required=True)

    rl = sub.add_parser("relate", help="link two works or provisions")
    rl.add_argument("kind", choices=("amends", "repeals", "interprets", "implements", "cites"))
    rl.add_argument("source")
    rl.add_argument("target")

    sy = sub.add_parser("synonym", help="add a pair of equivalent search terms")
    sy.add_argument("corpus")
    sy.add_argument("term")
    sy.add_argument("equivalent")
    sy.add_argument("--by", required=True)

    ri = sub.add_parser("reindex", help="rebuild the full-text index")
    ri.add_argument("--corpus")

    m = sub.add_parser("mcp", help="run the MCP tool server on stdio")
    m.add_argument("--person", required=True)
    m.add_argument("--as-of", type=_date, required=True)
    m.add_argument("--groups", default="")
    m.add_argument("--session")

    sv = sub.add_parser("serve", help="run the read API and search page")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)

    a = ap.parse_args(argv)
    try:
        return _run(a)
    except load.LoadRefused as e:
        print(f"refused: {e}", file=sys.stderr)
        for p in e.problems:
            print(f"  - {p}", file=sys.stderr)
        return 2


def _run(a) -> int:
    if a.cmd == "check":
        r = split(load.read_text(a.file)[1], a.profile)
        if a.show:
            for s in r.provisions:
                print(f"{s.path}\t{s.heading_path}\t{s.body[:40]!r}")
        print(f"{len(r.provisions)} provisions; " + ("passed every check" if r.ok else f"{len(r.problems)} problems"))
        for p in r.problems:
            print(f"  - {p}")
        return 0 if r.ok else 1
    if a.cmd == "mcp":
        from citata.mcp_server import run
        from citata.service import Session

        run(
            Session(
                person=a.person, as_of=a.as_of, groups=tuple(g for g in a.groups.split(",") if g), session_id=a.session
            )
        )
        return 0
    if a.cmd == "serve":
        import uvicorn

        from citata.web import app

        uvicorn.run(app(), host=a.host, port=a.port)
        return 0

    with connect() as conn:
        if a.cmd == "init":
            install_schema(conn, pg_search=a.pg_search)
        elif a.cmd == "corpus":
            load.add_corpus(
                conn,
                a.key,
                a.title,
                a.language,
                a.tokenizer,
                a.profile,
                a.read_rule,
                not a.no_confirmation,
                not a.no_effective_dates,
            )
        elif a.cmd == "load":
            vid, r = load.load_version(
                conn,
                a.corpus,
                a.work,
                a.title,
                a.file,
                a.version_date,
                effective_from=a.effective_from,
                promulgated_on=a.promulgated_on,
                source_url=a.source_url,
                issuer=a.issuer,
                doc_type=a.doc_type,
                doc_number=a.doc_number,
            )
            print(json.dumps({"version_id": vid, "provisions": len(r.provisions)}))
        elif a.cmd == "confirm":
            load.confirm(conn, a.work, a.version_date, a.by, a.effective_from)
        elif a.cmd == "end":
            load.end_version(conn, a.work, a.version_date, a.on, a.reason)
        elif a.cmd == "relate":
            load.add_relation(conn, a.kind, a.source, a.target)
        elif a.cmd == "synonym":
            load.add_synonym(conn, a.corpus, a.term, a.equivalent, a.by)
        elif a.cmd == "reindex":
            print(f"{load.reindex(conn, a.corpus)} provisions indexed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
