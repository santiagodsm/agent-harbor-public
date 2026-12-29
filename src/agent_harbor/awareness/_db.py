"""Tiny helpers: awareness functions take either a sqlite3 connection (inside a transaction the
caller holds) or the coordinator's Database (then they open their own transaction)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime


def write[T](c, fn: Callable[[sqlite3.Connection], T]) -> T:
    if isinstance(c, sqlite3.Connection):
        return fn(c)
    with c.tx() as conn:
        return fn(conn)


def rows(c, sql: str, args: tuple = ()) -> list:
    if isinstance(c, sqlite3.Connection):
        return c.execute(sql, args).fetchall()
    return c.query(sql, args)


def now_iso(c=None) -> str:
    if c is not None and hasattr(c, "now"):
        return c.now()
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
