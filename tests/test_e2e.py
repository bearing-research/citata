"""End to end: the installed `citata` command, run as separate processes, as an operator and a client would.

Loads the test texts through the command line, then talks to `citata serve` over HTTP and to `citata mcp` over
stdio with the MCP SDK's own client. Nothing is called in-process."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx2
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from citata.db import connect

pytestmark = pytest.mark.e2e

CITATA = Path(sys.executable).with_name("citata")


def cli(env: dict[str, str], *args: str | Path) -> str:
    r = subprocess.run([str(CITATA), *map(str, args)], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, f"citata {' '.join(map(str, args))}\n{r.stdout}\n{r.stderr}"
    return r.stdout


@pytest.fixture(scope="module")
def env(make_db, texts, tmp_path_factory) -> dict[str, str]:
    """A database loaded through the command line: the test regulation in two versions and the test paper."""
    e = {k: v for k, v in os.environ.items() if not k.startswith("CITATA_DEV_")}
    e |= {"CITATA_DSN": make_db(), "CITATA_OBJECTS": str(tmp_path_factory.mktemp("e2e-objects"))}
    # A deprecation in the processes themselves fails the run, as in the in-process tests (pyproject.toml).
    e["PYTHONWARNINGS"] = "error::DeprecationWarning,error::PendingDeprecationWarning,error::FutureWarning"
    cli(e, "init")
    law = ("--language", "zh", "--tokenizer", "cjk_bigram", "--profile", "legal_zh")
    cli(e, "corpus", "add", "law", "--title", "Test regulations", *law)
    paper = ("--language", "en", "--tokenizer", "pg:english", "--profile", "headings")
    cli(e, "corpus", "add", "paper", "--title", "Test papers", *paper, "--no-confirmation", "--no-effective-dates")
    work = ("--corpus", "law", "--work", "DAM", "--title", "示例档案管理办法")
    cli(e, "load", texts / "law_v1.txt", *work, "--version-date", "2024-12-01", "--effective-from", "2025-01-01")
    cli(e, "confirm", "DAM", "2024-12-01", "--by", "librarian")
    cli(e, "load", texts / "law_v2.txt", *work, "--version-date", "2026-05-01")
    cli(e, "confirm", "DAM", "2026-05-01", "--by", "librarian", "--effective-from", "2026-07-01")
    cli(
        e,
        "load",
        texts / "paper.md",
        "--corpus",
        "paper",
        "--work",
        "OB2025",
        "--title",
        "A paper",
        "--version-date",
        "2025-01-01",
    )
    assert "store matches the database" in cli(e, "verify")
    return e


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(env):
    port = _free_port()
    proc = subprocess.Popen(
        [str(CITATA), "serve", "--port", str(port)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while True:
        try:
            if httpx2.get(f"{base}/openapi.json", timeout=1).status_code == 200:
                break
        except httpx2.TransportError:
            pass
        if proc.poll() is not None or time.monotonic() > deadline:
            proc.kill()
            out, _ = proc.communicate(timeout=10)
            pytest.fail(f"citata serve did not start:\n{out.decode()}")
        time.sleep(0.2)
    try:
        with httpx2.Client(base_url=base, headers={"X-Remote-User": "e2e"}, timeout=10) as client:
            yield client
    finally:
        proc.terminate()
        proc.communicate(timeout=10)  # waits, and closes the pipe


def test_http(server, texts):
    assert httpx2.get(f"{server.base_url}/api/corpora").status_code == 401  # no signed-in person
    corpora = server.get("/api/corpora").json()["corpora"]
    assert {c["corpus_key"] for c in corpora} == {"law", "paper"}

    r = server.get("/api/search", params={"q": "移交档案管理人员", "as_of": "2026-08-01"}).json()
    assert r["hits"][0]["citation"] == "DAM@2026-05-01#第四条"
    r = server.get("/api/search", params={"q": "移交档案管理人员", "as_of": "2025-08-01"}).json()
    assert r["hits"][0]["citation"].startswith("DAM@2024-12-01#")

    p = server.get("/api/provision", params={"ref": "DAM@2024-12-01#第四条"}).json()
    assert "三十日内" in p["text"] and p["version"]["source_type"] == "text/plain"
    src = server.get("/api/source", params={"ref": "DAM@2024-12-01"})
    assert src.content == (texts / "law_v1.txt").read_bytes()
    assert src.headers["etag"] == f'"{p["version"]["source_hash"]}"'

    page = server.get("/p", params={"ref": "DAM@2024-12-01#第四条"}).text
    assert "三十日内" in page and "<script" not in page


def _data(result) -> dict:
    return result.structured_content or json.loads(result.content[0].text)


def test_mcp_over_stdio(env):
    params = StdioServerParameters(
        command=str(CITATA), args=["mcp", "--person", "e2e-agent", "--as-of", "2025-06-30", "--session", "e2e"], env=env
    )

    async def go():
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            search = await session.call_tool("search_provisions", {"query": "移交档案管理人员"})
            get = await session.call_tool("read_provision", {"ref": "DAM#第四条"})
            missing = await session.call_tool("read_provision", {"ref": "DAM#第九十条"})
            return tools, search, get, missing

    tools, search, get, missing = asyncio.run(go())
    assert tools == {
        "search_provisions",
        "read_provision",
        "list_versions",
        "list_related",
        "check_quotes",
        "list_contents",
    }
    assert not search.is_error and not get.is_error
    assert _data(search)["hits"][0]["citation"].startswith("DAM@2024-12-01#")
    assert _data(get)["citation"] == "DAM@2024-12-01#第四条"
    assert missing.is_error and "第九十条" in missing.content[0].text

    with connect(env["CITATA_DSN"]) as conn:
        log = conn.execute("SELECT action FROM kb.access_log WHERE session_id = 'e2e' ORDER BY 1").fetchall()
    assert {r["action"] for r in log} >= {"search", "get"}


def test_mcp_over_http(server, env):
    """An agent on another machine: the MCP SDK's HTTP client against `citata serve`, the person from the proxy's
    header and the date and session from the harness's."""
    headers = {"X-Remote-User": "e2e-remote", "X-Citata-As-Of": "2025-06-30", "X-Citata-Session": "e2e-http"}

    async def go():
        async with (
            httpx2.AsyncClient(headers=headers, timeout=30) as http,
            streamable_http_client(f"{server.base_url}/mcp", http_client=http) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            get = await session.call_tool("read_provision", {"ref": "DAM#第四条"})
            return tools, get

    tools, get = asyncio.run(go())
    assert tools == {
        "search_provisions",
        "read_provision",
        "list_versions",
        "list_related",
        "check_quotes",
        "list_contents",
    }
    assert not get.is_error and _data(get)["citation"] == "DAM@2024-12-01#第四条"
    with connect(env["CITATA_DSN"]) as conn:
        log = conn.execute("SELECT person FROM kb.access_log WHERE session_id = 'e2e-http'").fetchall()
    assert {r["person"] for r in log} == {"e2e-remote"}


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
def test_installed_wheel_creates_the_schema(make_db, tmp_path):
    """`citata init` from a built wheel, not a checkout: the SQL must ship inside the package."""
    root = Path(__file__).parents[1]
    subprocess.run(["uv", "build", "--wheel", "-q", "-o", str(tmp_path / "dist")], cwd=root, check=True, timeout=300)
    wheel = next((tmp_path / "dist").glob("citata-*.whl"))
    venv = tmp_path / "venv"
    subprocess.run(["uv", "venv", "-q", "--python", sys.executable, str(venv)], check=True, timeout=120)
    py = venv / "bin" / "python"
    # The locked dependencies first: vestigo comes from its main branch (uv.lock), which a wheel's metadata cannot name.
    locked = tmp_path / "locked.txt"
    subprocess.run(
        ["uv", "export", "-q", "--frozen", "--no-hashes", "--no-dev", "--no-emit-project", "-o", str(locked)],
        cwd=root,
        check=True,
        timeout=120,
    )
    subprocess.run(
        ["uv", "pip", "install", "-q", "--python", str(py), "-r", str(locked), str(wheel)], check=True, timeout=300
    )
    dsn = make_db()
    env = {**os.environ, "CITATA_DSN": dsn}
    r = subprocess.run([str(venv / "bin" / "citata"), "init"], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    with connect(dsn) as conn:
        assert conn.execute("SELECT to_regclass('kb.provision') AS t").fetchone() == {"t": "kb.provision"}
