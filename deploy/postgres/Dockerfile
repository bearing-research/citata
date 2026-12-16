# PostgreSQL 18 with pg_textsearch (Tiger Data, PostgreSQL licence): BM25 ranking for bm25:<name> corpora
# (src/citata/schema/bm25.sql). Every licence in this image is permissive. Built from the release's source; only the
# extension's files are copied onto the official image.
ARG PG_MAJOR=18
FROM postgres:${PG_MAJOR} AS build
ARG PG_MAJOR
ARG PG_TEXTSEARCH_VERSION=1.6.1
ARG PG_TEXTSEARCH_SHA256=ab8d12cf67ae5b838deed415b2e3a1fd2fae8e627d2ef4dcdf43d6be3f5445b3
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential ca-certificates curl \
      postgresql-server-dev-${PG_MAJOR} \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN curl -fsSL -o pg_textsearch.tar.gz \
      "https://github.com/timescale/pg_textsearch/archive/refs/tags/v${PG_TEXTSEARCH_VERSION}.tar.gz" \
 && sha256sum pg_textsearch.tar.gz \
 && echo "${PG_TEXTSEARCH_SHA256}  pg_textsearch.tar.gz" | sha256sum -c - \
 && tar -xzf pg_textsearch.tar.gz --strip-components=1 \
 && make -j"$(nproc)" PG_CONFIG=/usr/lib/postgresql/${PG_MAJOR}/bin/pg_config \
 && make install DESTDIR=/out PG_CONFIG=/usr/lib/postgresql/${PG_MAJOR}/bin/pg_config

FROM postgres:${PG_MAJOR}
COPY --from=build /out/ /
# The extension must be loaded at start. The line goes into the sample that initdb copies, so a new data directory
# has it; deploy/compose.yaml also passes it on the command line, for a data directory made by another image.
RUN echo "shared_preload_libraries = 'pg_textsearch'" >> /usr/share/postgresql/postgresql.conf.sample
