"""SQLite dialect for the storefront container's private D1 binding.

Analytics uses single-statement writes or one atomic D1 batch. No application
transaction spans HTTP calls. The SQLite connection supplies dialect setup
only. Every application cursor goes to the private Worker entrypoint.
"""
import json
import os
import sqlite3
from datetime import date, datetime, timezone
from functools import lru_cache
from http.client import HTTPConnection, HTTPException

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from domains.orders import DatabaseConfigurationError


def _encode(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None).isoformat(" ", timespec="microseconds")
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError("Unsupported D1 parameter")


def _request(sql, rows):
    client = HTTPConnection("analytics.internal", timeout=8)
    try:
        client.request("POST", "/", json.dumps([sql, rows], default=_encode),
                       {"Content-Type": "application/json"})
        response = client.getresponse()
        if response.status != 200:
            raise sqlite3.OperationalError("Analytics binding unavailable")
        return json.loads(response.read())
    except (OSError, HTTPException, ValueError):
        raise sqlite3.OperationalError("Analytics transport failed") from None
    finally:
        client.close()


class _Cursor:
    description = None
    lastrowid = None
    rowcount = -1

    def execute(self, statement, parameters=()):
        if statement == "PRAGMA read_uncommitted":
            self.rows = iter([(0,)])
            return self
        return self.executemany(statement, [parameters])

    def executemany(self, statement, parameters):
        result = _request(statement, parameters)
        self.description = [(name, None, None, None, None, None, None)
                            for name in result["columns"]] or None
        self.rows = iter(result["rows"])
        return self

    def fetchone(self):
        return next(self.rows, None)

    def fetchall(self):
        return list(self.rows)

    def close(self):
        self.rows = iter(())


class _Connection(sqlite3.Connection):
    def cursor(self):
        return _Cursor()


@lru_cache
def analytics_engine():
    if os.environ.get("ANALYTICS_D1") != "1":
        raise DatabaseConfigurationError("Cloudflare analytics binding is required")
    engine = create_engine("sqlite://", creator=lambda: _Connection(":memory:"),
                           poolclass=NullPool, hide_parameters=True)
    engine.dialect.is_d1 = True
    return engine
