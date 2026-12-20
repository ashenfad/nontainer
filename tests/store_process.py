"""Connect independent test processes to the same disk or PostgreSQL store."""

import hashlib
import os
from contextlib import closing, contextmanager
from pathlib import Path

from nontainer import Store


def store_table(kvgit_path):
    return "t_" + hashlib.sha1(str(kvgit_path).encode()).hexdigest()[:24]


def child_store(path):
    return open_store(
        path, os.environ.get("NONTAINER_CHILD_DSN"), store_table(Path(path) / "kvgit")
    )


@contextmanager
def open_store(path, dsn, table):
    if dsn is None:
        with Store(path) as store:
            yield store
        return

    from kvgit.kv.postgres import Postgres

    with (
        closing(Postgres(dsn, table=table, max_size=2)) as kv,
        Store(path, kv=kv) as store,
    ):
        yield store
