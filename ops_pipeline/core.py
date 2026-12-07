"""Read two immutable-key feeds and reconcile observed order prices in USD cents."""

from __future__ import annotations

import csv
import io
import json
import os
import re
import sqlite3
import stat
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

MAX_INPUT_BYTES = 4 * 1024 * 1024
MAX_INTEGER = 2**63 - 1
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
INTEGER = re.compile(r"(?:0|[1-9][0-9]{0,18})")
FIELDS = ("order_id", "sku", "quantity", "unit_cents")
APP_ID = 0x4F505331
TABLES = {
    "prices": """CREATE TABLE prices (
        sku TEXT PRIMARY KEY, unit_cents INTEGER NOT NULL CHECK(unit_cents >= 0)
    ) STRICT, WITHOUT ROWID""",
    "orders": """CREATE TABLE orders (
        order_id TEXT PRIMARY KEY, sku TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK(quantity > 0),
        unit_cents INTEGER NOT NULL CHECK(unit_cents >= 0)
    ) STRICT, WITHOUT ROWID""",
}


class InputError(ValueError):
    """A source or warehouse fails the current contract."""


def _text(path: Path) -> str:
    path = Path(path)
    if not path.is_file():
        raise InputError("feed must be a regular file")
    with path.open("rb") as source:
        data = source.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise InputError("feed exceeds the 4 MiB per-file limit")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise InputError("feed must be UTF-8") from exc


def _id(value) -> str:
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise InputError("expected a 1–64 character ASCII identifier")
    return value


def _integer(value, minimum=0, *, csv_field=False) -> int:
    if csv_field:
        if not INTEGER.fullmatch(value):
            raise InputError("expected a canonical unsigned decimal integer")
        value = int(value)
    if type(value) is not int or not minimum <= value <= MAX_INTEGER:
        raise InputError("integer outside the supported range")
    return value


def _orders(path):
    rows = csv.reader(io.StringIO(_text(path), newline=""), strict=True)
    header = next(rows, [])
    if len(header) != len(FIELDS) or set(header) != set(FIELDS):
        raise InputError("orders CSV must contain each required column exactly once")
    for row in rows:
        if len(row) != len(header):
            raise InputError(f"orders CSV field count at line {rows.line_num}")
        item = dict(zip(header, row))
        yield (_id(item["order_id"]), _id(item["sku"]),
               _integer(item["quantity"], 1, csv_field=True),
               _integer(item["unit_cents"], csv_field=True))


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InputError("duplicate JSON object member")
    return result


def _prices(path):
    data = json.loads(_text(path), object_pairs_hook=_object)
    if not isinstance(data, list):
        raise InputError("prices JSON must be an array")
    for item in data:
        if not isinstance(item, dict) or item.keys() != {"sku", "unit_cents"}:
            raise InputError("price record must contain exactly sku and unit_cents")
        yield (_id(item["sku"]), _integer(item["unit_cents"]))


def _unique(rows):
    unique = {}
    for key, *payload in rows:
        values = tuple(payload)
        if unique.setdefault(key, values) != values:
            raise InputError(f"conflicting records for {key}")
    return unique


def _schema(conn, *, initialize=False):
    app, = conn.execute("PRAGMA application_id").fetchone()
    version, = conn.execute("PRAGMA user_version").fetchone()
    objects = dict(conn.execute("SELECT name, sql FROM sqlite_schema"))
    if initialize and not objects and app == version == 0:
        for ddl in TABLES.values():
            conn.execute(ddl)
        conn.execute(f"PRAGMA application_id={APP_ID}")
        conn.execute("PRAGMA user_version=1")
    elif app != APP_ID or version != 1 or objects != TABLES:
        raise InputError("unrecognized warehouse schema or version")


def _merge(conn, records, select, insert):
    for key, values in records.items():
        existing = conn.execute(select, (key,)).fetchone()
        if existing is None:
            conn.execute(insert, (key, *values))
        elif existing != values:
            raise InputError(f"immutable key conflict for {key}")


def _guard_sidecars(db, feeds):
    for suffix in ("-journal", "-wal", "-shm"):
        path = db.with_name(db.name + suffix)
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise InputError("unexpected SQLite sidecar or file alias")
            if any(os.path.samestat(info, feed) for feed in feeds):
                raise InputError("a source collides with a SQLite sidecar")
            if not db.is_file():
                raise InputError("existing SQLite sidecar at a fresh warehouse path")
        except FileNotFoundError:
            pass  # An active transaction can remove its journal between checks.


def ingest(db, orders, prices) -> dict:
    """Commit a valid batch once, including both relations, or roll it all back."""
    try:
        order_rows = _unique(_orders(orders))
    except csv.Error as exc:
        raise InputError("invalid orders CSV") from exc
    try:
        price_rows = _unique(_prices(prices))
    except InputError:
        raise
    except (ValueError, RecursionError) as exc:
        raise InputError("invalid prices JSON") from exc
    db = Path(db).absolute()
    if db.is_symlink() or db.name.endswith(("-journal", "-wal", "-shm")):
        raise InputError("choose a database file distinct from links and SQLite sidecars")
    feeds = [Path(path).stat() for path in (orders, prices)]
    if db.exists() and any(os.path.samestat(db.stat(), feed) for feed in feeds):
        raise InputError("a feed collides with the database")
    _guard_sidecars(db, feeds)
    if not db.exists():
        with tempfile.TemporaryDirectory(prefix=".ops-create-", dir=db.parent) as tmp:
            fresh = Path(tmp) / "warehouse"
            fresh.touch(mode=0o600)
            result = _write(fresh, order_rows, price_rows, initialize=True)
            try:
                os.link(fresh, db)
            except FileExistsError:
                pass  # A concurrent creator won. Merge against its published contents.
            else:
                return result
    if not db.is_file():
        raise InputError("expected a regular warehouse file")
    # Immutable is only a preliminary identity check. It avoids SQLite recovery
    # or WAL sidecar creation when an unrelated file is supplied by mistake.
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as probe:
        _schema(probe)
    return _write(db, order_rows, price_rows)


def _write(db, order_rows, price_rows, *, initialize=False):
    uri = db.as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as conn, conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("BEGIN IMMEDIATE")
        _schema(conn, initialize=initialize)
        _merge(conn, price_rows, "SELECT unit_cents FROM prices WHERE sku=?",
               "INSERT INTO prices VALUES (?, ?)")
        _merge(conn, order_rows, "SELECT sku,quantity,unit_cents FROM orders WHERE order_id=?",
               "INSERT INTO orders VALUES (?, ?, ?, ?)")
        return {"orders": conn.execute("SELECT count(*) FROM orders").fetchone()[0],
                "prices": conn.execute("SELECT count(*) FROM prices").fetchone()[0]}


def _read_action(action, table, column, db_name, source):
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and db_name == "main" and table in TABLES and source is None:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@contextmanager
def reader(db):
    """Open an existing warehouse in one read snapshot, with an SQL read allowlist."""
    path = Path(db).absolute()
    if path.is_symlink() or not path.is_file():
        raise InputError("expected an existing regular warehouse file")
    _guard_sidecars(path, ())
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as probe:
        _schema(probe)
    uri = path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        _schema(conn)
        conn.set_authorizer(_read_action)
        yield conn


def report(db) -> dict:
    """Reconcile every order against the available reference SKU at read time."""
    query = """
        SELECT o.order_id, o.quantity, o.unit_cents, p.unit_cents
        FROM orders AS o LEFT JOIN prices AS p ON o.sku = p.sku
        ORDER BY o.order_id
    """
    orders = units = gross = 0
    alerts = []
    with reader(db) as conn:
        for order_id, quantity, observed, expected in conn.execute(query):
            orders += 1
            units += quantity
            gross += quantity * observed
            if expected != observed:
                code = "MISSING_PRICE" if expected is None else "PRICE_MISMATCH"
                alerts.append({"order_id": order_id, "code": code,
                               "observed_cents": observed, "expected_cents": expected})
    return {"kpis": {"orders": orders, "units": units, "gross_cents": gross,
                     "anomalies": len(alerts)}, "alerts": alerts}
