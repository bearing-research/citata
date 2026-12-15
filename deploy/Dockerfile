# The citata service: read API, search page and MCP endpoint (citata serve), and the command line for loads.
# Built from the root of the citata repository (compose.yaml sets the context):
#   docker compose -f deploy/compose.yaml build
# uv's own image: Python 3.14 and uv, nothing to install first.
FROM ghcr.io/astral-sh/uv:0.12-python3.14-trixie-slim
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_CACHE=1 UV_PYTHON_DOWNLOADS=never PYTHONUNBUFFERED=1
WORKDIR /src
# git: uv fetches vestigo from its main branch (uv.lock pins the commit)
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
COPY . /src
# citata alone (not the trial app), with the convert extra so `citata convert` runs in this image too
RUN uv sync --frozen --no-dev --package citata --extra convert
ENV PATH=/src/.venv/bin:$PATH
RUN useradd --system --uid 10001 app && mkdir /objects /ledger && chown app /objects /ledger
USER app
EXPOSE 8000
CMD ["sh", "-c", "exec citata serve --host 0.0.0.0 --port 8000 --workers ${CITATA_WORKERS:-2}"]
