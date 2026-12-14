"""Command line: set up the database, add testers and invite links, export, serve."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated

import typer

from citata_trial import auth, export
from citata_trial.config import from_env
from citata_trial.db import connect, install

app = typer.Typer(no_args_is_help=True, add_completion=False)


def main() -> None:
    app()


@app.command()
def init() -> None:
    """Create or update the trial schema in TRIAL_DSN's database."""
    with connect(from_env().trial_dsn) as conn:
        install(conn)
    typer.echo("trial schema ready")


@app.command("add-tester")
def add_tester(name: str, admin: Annotated[bool, typer.Option(help="May add testers and export.")] = False) -> None:
    """Add a tester and print their invite link (send it to them yourself, e.g. over WeChat)."""
    s = from_env()
    with connect(s.trial_dsn) as conn:
        t = auth.add_tester(conn, name, admin)
        code = auth.invite(conn, t["tester_id"])
    typer.echo(f"{t['code']} {t['name']}: {s.base_url}/invite/{code}")


@app.command()
def invite(code: str) -> None:
    """A new invite link for a tester, by code (t01). Their earlier unused links stop working."""
    s = from_env()
    with connect(s.trial_dsn) as conn:
        row = conn.execute("SELECT tester_id FROM trial.tester WHERE code = %s", (code,)).fetchone()
        if row is None:
            typer.echo(f"no tester {code}", err=True)
            raise typer.Exit(2)
        link = auth.invite(conn, row["tester_id"])
    typer.echo(f"{s.base_url}/invite/{link}")


@app.command("export")
def export_files(out: Annotated[Path, typer.Argument(file_okay=False)]) -> None:
    """Write questions.tsv, gold.tsv, judgments.tsv, misses.tsv, answers.tsv and outcomes.tsv into a new directory."""
    if out.exists():
        typer.echo(f"refused: {out} exists", err=True)
        raise typer.Exit(2)
    with connect(from_env().trial_dsn) as conn:
        files = export.export(conn)
    out.mkdir(parents=True)
    for name, text in files.items():
        (out / name).write_text(text, encoding="utf-8")
    typer.echo(f"wrote {len(files)} files to {out}")


class NotHealth(logging.Filter):
    """Leaves the health check's requests (every 30 s) out of the access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args if isinstance(record.args, tuple) else ()
        return not (len(args) >= 3 and args[2] == "/healthz")


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Run the app (one process: answers run as tasks inside it)."""
    import uvicorn

    from citata_trial.web import create_app

    # on SIGTERM uvicorn first closes open requests (at most 10 s), then the app gives running answers
    # TRIAL_SHUTDOWN_GRACE; compose's stop_grace_period covers both
    logging.getLogger("uvicorn.access").addFilter(NotHealth())
    uvicorn.run(
        create_app(),
        host=host,
        port=port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        timeout_graceful_shutdown=10,
    )
