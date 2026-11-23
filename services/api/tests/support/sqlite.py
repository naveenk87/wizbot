"""Helpers for unit tests that use the SQLite fixtures in tests/conftest.py.

Purpose:
    Reading rows back from the per-test SQLite database the same way in every store test.

How it is used:
    Imported by tests/test_message_store.py, tests/test_message_status.py and tests/test_media.py
    alongside the `database_url` and `sessionmaker` fixtures.

Contents:
    rows(sessionmaker, model, *order_by): every row of a model, in a new session.
    as_utc(value): a SQLite timestamp as an aware UTC datetime.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select


async def rows(sessionmaker, model, *order_by):
    """Every row of `model`, read in a new session, in `order_by` order if given."""
    async with sessionmaker() as session:
        return list((await session.scalars(select(model).order_by(*order_by))).all())


def as_utc(value: datetime) -> datetime:
    """`value` as an aware UTC datetime."""
    # SQLite hands timestamps back without a timezone; they were stored as UTC.
    return value if value.tzinfo else value.replace(tzinfo=UTC)
