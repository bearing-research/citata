"""The knowledge base, read through citata's own Service as the tester (citata's access log shows their code).
Nothing here writes to the citata database except citata's access log."""

from __future__ import annotations

import datetime as dt
from collections.abc import Generator
from contextlib import contextmanager

from citata.service import NotFound, Service, Session
from psycopg_pool import ConnectionPool

__all__ = ["KB", "NotFound"]


class KB:
    """citata's Service over a pool of connections to its database (the app opens and closes the pool)."""

    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    @contextmanager
    def service(self, person: str, as_of: dt.date) -> Generator[Service]:
        with self.pool.connection() as conn:
            yield Service(conn, Session(person=person, as_of=as_of))

    def search(self, person: str, as_of: dt.date, query: str, limit: int = 10) -> dict:
        with self.service(person, as_of) as svc:
            return svc.kb_search(query, None, None, limit)

    def get(self, person: str, as_of: dt.date, ref: str) -> dict:
        """Raises NotFound when the reference does not resolve to one provision."""
        with self.service(person, as_of) as svc:
            return svc.kb_get(ref)

    def languages(self) -> list[str]:
        """The languages of the corpora everyone may read (no group), for choosing the app's language."""
        with self.service("trial-app", dt.date.today()) as svc:
            return [c["language"] for c in svc.corpora()]

    def contents(self, person: str, as_of: dt.date) -> dict:
        """Each readable corpus with the documents in force on as_of."""
        with self.service(person, as_of) as svc:
            return svc.contents()

    def check(self, person: str, as_of: dt.date, ref: str, quote: str | None) -> dict:
        with self.service(person, as_of) as svc:
            return svc.check_quote(ref, quote, None)
