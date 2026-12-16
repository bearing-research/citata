# PostgreSQL 18 with pg_textsearch (Tiger Data, PostgreSQL licence): BM25 ranking for bm25:<name> corpora
# (src/citata/schema/bm25.sql), and two Chinese word splitters it can rank with as text search configurations:
# zhparser (PostgreSQL licence, on SCWS, BSD) and pg_jieba (BSD-3-Clause, on cppjieba, MIT). Every licence in this
# image is permissive. Each is built from a pinned source; only their files are copied onto the official image.
ARG PG_MAJOR=18
FROM postgres:${PG_MAJOR} AS build
ARG PG_MAJOR
RUN apt-get update \
 && apt-get install -y --no-install-recommends autoconf automake build-essential ca-certificates cmake curl git libtool \
      postgresql-server-dev-${PG_MAJOR} \
 && rm -rf /var/lib/apt/lists/*
ENV PG_CONFIG=/usr/lib/postgresql/${PG_MAJOR}/bin/pg_config

# pg_textsearch: the release's source archive, checked against its SHA-256
ARG PG_TEXTSEARCH_VERSION=1.6.1
ARG PG_TEXTSEARCH_SHA256=ab8d12cf67ae5b838deed415b2e3a1fd2fae8e627d2ef4dcdf43d6be3f5445b3
WORKDIR /src/pg_textsearch
RUN curl -fsSL -o src.tar.gz \
      "https://github.com/timescale/pg_textsearch/archive/refs/tags/v${PG_TEXTSEARCH_VERSION}.tar.gz" \
 && sha256sum src.tar.gz \
 && echo "${PG_TEXTSEARCH_SHA256}  src.tar.gz" | sha256sum -c - \
 && tar -xzf src.tar.gz --strip-components=1 \
 && make -j"$(nproc)" \
 && make install DESTDIR=/out

# SCWS (the word splitter zhparser calls) and zhparser, each at a pinned commit (git checks the commit's hash)
ARG SCWS_COMMIT=69a4546db3ff04d98bb339159661b3f46b265a58
ARG ZHPARSER_COMMIT=HEAD
WORKDIR /src
RUN git clone -q https://github.com/hightman/scws.git scws && cd scws && git checkout -q "${SCWS_COMMIT}" \
 && git rev-parse HEAD \
 && ./acprep && ./configure --prefix=/usr/local \
 && make -j"$(nproc)" && make install && make install DESTDIR=/out
RUN git clone -q https://github.com/amutu/zhparser.git zhparser && cd zhparser && git checkout -q "${ZHPARSER_COMMIT}" \
 && git rev-parse HEAD \
 && make SCWS_HOME=/usr/local -j"$(nproc)" && make SCWS_HOME=/usr/local install DESTDIR=/out

# pg_jieba with its cppjieba and limonp submodules, at a pinned commit
ARG PG_JIEBA_COMMIT=HEAD
RUN git clone -q https://github.com/jaiminpan/pg_jieba.git pg_jieba && cd pg_jieba \
 && git checkout -q "${PG_JIEBA_COMMIT}" && git submodule update -q --init --recursive \
 && git rev-parse HEAD && git submodule status --recursive \
 && mkdir build && cd build \
 && cmake -DPostgreSQL_TYPE_INCLUDE_DIR=/usr/include/postgresql/${PG_MAJOR}/server .. \
 && make -j"$(nproc)" && make install DESTDIR=/out

FROM postgres:${PG_MAJOR}
COPY --from=build /out/ /
RUN ldconfig
# pg_textsearch must be loaded at start. The line goes into the sample that initdb copies, so a new data directory
# has it; deploy/compose.yaml also passes it on the command line, for a data directory made by another image.
RUN echo "shared_preload_libraries = 'pg_textsearch'" >> /usr/share/postgresql/postgresql.conf.sample
