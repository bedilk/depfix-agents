"""The job queue on real Postgres: migrations, and SKIP LOCKED claiming.

Runs only when DEPFIX_TEST_POSTGRES_URL points at a disposable database
(CI provides one); the database is migrated to head and its hosted tables
are emptied.
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.postgres

URL = os.environ.get("DEPFIX_TEST_POSTGRES_URL", "")


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch):
    if not URL:
        pytest.skip("DEPFIX_TEST_POSTGRES_URL not set")
    from sqlalchemy import text

    from depfix.config import get_settings
    from depfix.storage import db as db_module

    monkeypatch.setenv("DATABASE_URL", URL)
    get_settings.cache_clear()
    monkeypatch.setattr(db_module, "_engine", None)
    monkeypatch.setattr(db_module, "_session_factory", None)
    db_module.init_schema()
    with db_module.get_engine().begin() as conn:
        conn.execute(
            text("TRUNCATE job, app_repo, app_installation, webhook_delivery, package_watch")
        )
    yield
    db_module.get_engine().dispose()
    get_settings.cache_clear()


def test_concurrent_claims_take_different_jobs(pg: None) -> None:
    from depfix.hosted import store
    from depfix.storage import session_scope
    from depfix.storage.db import _session_factory  # noqa: F401 - engine is live

    with session_scope() as session:
        store.upsert_installation(session, 1)
        store.add_repos(session, 1, ["a/one", "a/two"])
        store.enqueue(session, installation_id=1, repo="a/one")
        store.enqueue(session, installation_id=1, repo="a/two")

    from depfix.storage import db as db_module

    factory = db_module._session_factory
    assert factory is not None
    s1, s2 = factory(), factory()
    try:
        first = store.claim(s1, "w1")  # holds its row lock until commit
        second = store.claim(s2, "w2")
        assert first is not None and second is not None
        assert first.repo_full_name != second.repo_full_name
        s1.commit()
        s2.commit()
        s3 = factory()
        assert store.claim(s3, "w3") is None
        s3.close()
    finally:
        s1.close()
        s2.close()
