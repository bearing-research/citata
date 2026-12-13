# Built from the root of the citata repository (compose.yaml sets the context):
#   docker compose -f trial/deploy/compose.yaml build
FROM python:3.14-slim
RUN pip install --no-cache-dir uv==0.11.32
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1
WORKDIR /src
COPY . /src
# --extra convert: citata convert (Word, PDF, HTML) is used to load documents in the container (deploy/README.md)
RUN uv sync --frozen --no-dev --all-packages --extra convert && rm -rf /root/.cache
ENV PATH=/src/.venv/bin:$PATH
RUN useradd --system --uid 10001 app && mkdir /objects && chown app /objects
USER app
EXPOSE 8000
CMD ["citata-trial", "serve", "--host", "0.0.0.0", "--port", "8000"]
