"""Each API test starts with empty tables, even when an earlier test left rows behind.

Purpose:
    Proves the autouse clean_database fixture in tests/api/conftest.py works: rows and
    sequences from one test never leak into the next.

How it is used:
    Run with `make test-api`. scratch_table creates a throwaway table for this module only.

Contents:
    The same test runs twice; each run finds the table empty and gets id 1 for its insert.
"""

import psycopg
import pytest
from sqlalchemy import text

from tests.support.db import libpq_url

pytestmark = pytest.mark.usefixtures("scratch_table")


@pytest.fixture(scope="module")
def scratch_table(test_database_url):
    """Create a scratch table for this module, and drop it afterwards."""
    with psycopg.connect(libpq_url(test_database_url), autocommit=True) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS scratch (id serial PRIMARY KEY, note text)")
    yield
    with psycopg.connect(libpq_url(test_database_url), autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS scratch")


@pytest.mark.parametrize("run", [1, 2])
async def test_table_is_empty_at_start_and_ids_restart(db_session, run):
    count = await db_session.scalar(text("SELECT count(*) FROM scratch"))
    assert count == 0

    new_id = await db_session.scalar(text("INSERT INTO scratch (note) VALUES ('x') RETURNING id"))
    await db_session.commit()
    assert new_id == 1
