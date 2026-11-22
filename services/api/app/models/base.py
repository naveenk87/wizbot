"""Declarative base shared by every SQLAlchemy model.

Purpose:
    Gives all tables one MetaData with a naming convention, so constraint and index names are
    stable and Alembic migrations are deterministic.

How it is used:
    Models in app.models subclass Base. migrations/env.py uses Base.metadata as the target for
    `make migration` (Alembic autogenerate).

Contents:
    NAMING_CONVENTION: name templates for index, unique, check, foreign and primary keys.
    Base: the DeclarativeBase every model inherits from.
"""

from __future__ import annotations

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

# Stable constraint names, so Alembic migrations are deterministic.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Base class for every model; its metadata applies NAMING_CONVENTION."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)
