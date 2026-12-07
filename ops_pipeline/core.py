"""Ingest immutable operational facts and reconcile prices, dated inventory and returns."""

from __future__ import annotations

import csv
import io
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import closing, contextmanager
from datetime import date
from itertools import groupby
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

INVENTORY_DDL = """CREATE TABLE inventory (
    sku TEXT NOT NULL, as_of TEXT NOT NULL,
    on_hand INTEGER NOT NULL CHECK(on_hand >= 0),
    reorder_point INTEGER NOT NULL CHECK(reorder_point >= 0),
    PRIMARY KEY(sku, as_of)
) STRICT, WITHOUT ROWID"""
RETURNS_DDL = """CREATE TABLE returns (
    return_id TEXT PRIMARY KEY, order_id TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK(quantity > 0)
) STRICT, WITHOUT ROWID"""
SCHEMAS = {
    1: TABLES,
    2: {**TABLES, "inventory": INVENTORY_DDL},
    3: {**TABLES, "returns": RETURNS_DDL},
    4: {**TABLES, "inventory": INVENTORY_DDL, "returns": RETURNS_DDL},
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


def _csv_records(path, name, fields):
    rows = csv.reader(io.StringIO(_text(path), newline=""), strict=True)
    header = next(rows, [])
    if len(header) != len(fields) or set(header) != set(fields):
        raise InputError(f"{name} CSV must contain each required column exactly once")
    for row in rows:
        if len(row) != len(header):
            raise InputError(f"{name} CSV field count at line {rows.line_num}")
        yield dict(zip(header, row))


def _orders(path):
    for item in _csv_records(path, "orders", FIELDS):
        yield (_id(item["order_id"]), _id(item["sku"]),
               _integer(item["quantity"], 1, csv_field=True),
               _integer(item["unit_cents"], csv_field=True))


def _inventory(path):
    fields = ("sku", "as_of", "on_hand", "reorder_point")
    for item in _csv_records(path, "inventory", fields):
        stamp = item["as_of"]
        try:
            canonical = date.fromisoformat(stamp).isoformat()
        except ValueError:
            canonical = None
        if canonical != stamp:
            raise InputError("inventory as_of must be a real date in YYYY-MM-DD form")
        key = (_id(item["sku"]), stamp)
        yield (key, _integer(item["on_hand"], csv_field=True),
               _integer(item["reorder_point"], csv_field=True))


def _returns(path):
    for item in _csv_records(path, "returns", ("return_id", "order_id", "quantity")):
        yield (_id(item["return_id"]), _id(item["order_id"]),
               _integer(item["quantity"], 1, csv_field=True))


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
        return 1
    if app != APP_ID or version not in SCHEMAS or objects != SCHEMAS[version]:
        raise InputError("unrecognized warehouse schema or version")
    return version


def _merge(conn, records, select, insert):
    for key, values in records.items():
        key_fields = key if isinstance(key, tuple) else (key,)
        existing = conn.execute(select, key_fields).fetchone()
        if existing is None:
            conn.execute(insert, (*key_fields, *values))
        elif existing != values:
            raise InputError(f"immutable key conflict for {key}")


def _guard_sidecars(db, feeds):
    for suffix in ("-wal", "-shm", "-journal"):
        path = db.with_name(db.name + suffix)
        try:
            info = path.lstat()
            if suffix in ("-wal", "-shm"):
                raise InputError("WAL sidecar present; preserving the warehouse and sidecars")
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise InputError("unexpected SQLite sidecar or file alias")
            if any(os.path.samestat(info, feed) for feed in feeds):
                raise InputError("a source collides with a SQLite sidecar")
            if not db.is_file():
                raise InputError("existing SQLite sidecar at a fresh warehouse path")
        except FileNotFoundError:
            pass  # An active transaction can remove its journal between checks.


def _identify(path):
    # Opening and closing a second file descriptor here could release POSIX
    # locks held by another SQLite connection in this process. Read only the
    # fixed prefix in a separate isolated interpreter on every existing DB open.
    command = ("import sys; "
               "f = open(sys.argv[1], 'rb'); "
               "sys.stdout.buffer.write(f.read(72)); f.close()")
    probe = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", command, str(path)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=10)
    header = probe.stdout
    if (probe.returncode != 0 or len(header) != 72 or header[:16] != b"SQLite format 3\0"
            or header[18:20] != b"\x01\x01" or int.from_bytes(header[68:72], "big") != APP_ID):
        raise InputError("expected a rollback-journal operations warehouse")


def ingest(db, orders, prices, inventory=None, returns=None) -> dict:
    """Commit every supplied feed in one transaction or roll back the whole batch."""
    try:
        order_rows = _unique(_orders(orders))
        inventory_rows = None if inventory is None else _unique(_inventory(inventory))
        return_rows = None if returns is None else _unique(_returns(returns))
    except csv.Error as exc:
        raise InputError("invalid feed CSV") from exc
    try:
        price_rows = _unique(_prices(prices))
    except InputError:
        raise
    except (ValueError, RecursionError) as exc:
        raise InputError("invalid prices JSON") from exc
    db = Path(db).absolute()
    if db.is_symlink() or db.name.endswith(("-journal", "-wal", "-shm")):
        raise InputError("choose a database file distinct from links and SQLite sidecars")
    feeds = [Path(path).stat() for path in (orders, prices, inventory, returns) if path is not None]
    if db.exists() and any(os.path.samestat(db.stat(), feed) for feed in feeds):
        raise InputError("a feed collides with the database")
    _guard_sidecars(db, feeds)
    if not db.exists():
        with tempfile.TemporaryDirectory(prefix=".ops-create-", dir=db.parent) as tmp:
            fresh = Path(tmp) / "warehouse"
            fresh.touch(mode=0o600)
            result = _write(fresh, order_rows, price_rows, inventory_rows, return_rows, initialize=True)
            try:
                os.link(fresh, db)
            except FileExistsError:
                pass  # A concurrent creator won. Merge against its published contents.
            else:
                return result
    if not db.is_file():
        raise InputError("expected a regular warehouse file")
    _identify(db)
    return _write(db, order_rows, price_rows, inventory_rows, return_rows)


def _write(db, order_rows, price_rows, inventory_rows, return_rows, *, initialize=False):
    uri = db.as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as conn, conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("BEGIN IMMEDIATE")
        version = _schema(conn, initialize=initialize)
        # Versions encode the enabled relations: 1 + inventory (1) + returns (2).
        target = version
        if inventory_rows is not None and "inventory" not in SCHEMAS[version]:
            conn.execute(INVENTORY_DDL)
            target += 1
        if return_rows is not None and "returns" not in SCHEMAS[version]:
            conn.execute(RETURNS_DDL)
            target += 2
        if target != version:
            conn.execute(f"PRAGMA user_version={target}")
        _merge(conn, price_rows, "SELECT unit_cents FROM prices WHERE sku=?",
               "INSERT INTO prices VALUES (?, ?)")
        _merge(conn, order_rows, "SELECT sku,quantity,unit_cents FROM orders WHERE order_id=?",
               "INSERT INTO orders VALUES (?, ?, ?, ?)")
        counts = {"orders": conn.execute("SELECT count(*) FROM orders").fetchone()[0],
                  "prices": conn.execute("SELECT count(*) FROM prices").fetchone()[0]}
        if inventory_rows is not None:
            _merge(conn, inventory_rows,
                   "SELECT on_hand,reorder_point FROM inventory WHERE sku=? AND as_of=?",
                   "INSERT INTO inventory VALUES (?, ?, ?, ?)")
            counts["inventory_snapshots"] = conn.execute("SELECT count(*) FROM inventory").fetchone()[0]
        if return_rows is not None:
            _merge(conn, return_rows, "SELECT order_id,quantity FROM returns WHERE return_id=?",
                   "INSERT INTO returns VALUES (?, ?, ?)")
            counts["returns"] = conn.execute("SELECT count(*) FROM returns").fetchone()[0]
        return counts


def _read_action(action, table, column, db_name, source):
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and db_name == "main" and table in SCHEMAS[4] and source is None:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@contextmanager
def _snapshot(db):
    """Pin the schema version and all report queries to the same read transaction."""
    path = Path(db).absolute()
    if path.is_symlink() or not path.is_file():
        raise InputError("expected an existing regular warehouse file")
    _guard_sidecars(path, ())
    _identify(path)
    uri = path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        version = _schema(conn)
        conn.set_authorizer(_read_action)
        yield conn, version


@contextmanager
def reader(db):
    """Open an existing warehouse in one read snapshot with an SQL read allowlist."""
    with _snapshot(db) as (conn, _):
        yield conn


def _inventory_report(conn):
    # ISO calendar dates sort chronologically. The composite key supports both probes.
    query = """
        SELECT i.sku, i.as_of, i.on_hand, i.reorder_point
        FROM inventory AS i
        WHERE NOT EXISTS (
            SELECT 1 FROM inventory AS newer WHERE newer.sku = i.sku AND newer.as_of > i.as_of
        )
        UNION ALL
        SELECT DISTINCT o.sku, NULL, NULL, NULL
        FROM orders AS o WHERE NOT EXISTS (SELECT 1 FROM inventory AS i WHERE i.sku = o.sku)
        ORDER BY 1
    """
    tracked = units = 0
    alerts = []
    for sku, as_of, on_hand, reorder_point in conn.execute(query):
        if as_of is None:
            code = "MISSING_INVENTORY"
        else:
            tracked += 1
            units += on_hand
            if on_hand == 0:
                code = "OUT_OF_STOCK"
            elif on_hand < reorder_point:
                code = "LOW_STOCK"
            else:
                continue
        alerts.append({"sku": sku, "as_of": as_of, "code": code,
                       "on_hand": on_hand, "reorder_point": reorder_point})
    return {"kpis": {"tracked_skus": tracked, "on_hand_units": units, "exceptions": len(alerts)},
            "alerts": alerts}


def _returns_report(conn, units, gross):
    query = """
        SELECT r.order_id, o.quantity, o.unit_cents, r.quantity
        FROM returns AS r LEFT JOIN orders AS o ON o.order_id = r.order_id
        ORDER BY r.order_id, r.return_id
    """
    recognized_units = recognized_cents = 0
    alerts = []
    # Use Python integers for the entire group. A sum of valid SQLite integers
    # can exceed SQLite's integer range even when the order itself is valid.
    groups = groupby(conn.execute(query), key=lambda row: row[:3])
    for (order_id, ordered, observed), events in groups:
        returned = sum(row[3] for row in events)
        if ordered is None:
            code = "RETURN_ORDER_MISSING"
        elif returned > ordered:
            code = "RETURN_EXCEEDS_ORDER"
        else:
            recognized_units += returned
            recognized_cents += returned * observed
            continue
        alerts.append({"order_id": order_id, "code": code,
                       "returned_units": returned, "ordered_units": ordered})
    return {"kpis": {"recognized_return_units": recognized_units,
                     "recognized_return_cents": recognized_cents,
                     "net_units": units - recognized_units,
                     "net_cents": gross - recognized_cents,
                     "exception_orders": len(alerts)}, "alerts": alerts}


def report(db) -> dict:
    """Reconcile every order against the available reference SKU at read time."""
    query = """
        SELECT o.order_id, o.quantity, o.unit_cents, p.unit_cents
        FROM orders AS o LEFT JOIN prices AS p ON o.sku = p.sku
        ORDER BY o.order_id
    """
    orders = units = gross = 0
    alerts = []
    with _snapshot(db) as (conn, version):
        for order_id, quantity, observed, expected in conn.execute(query):
            orders += 1
            units += quantity
            gross += quantity * observed
            if expected != observed:
                code = "MISSING_PRICE" if expected is None else "PRICE_MISMATCH"
                alerts.append({"order_id": order_id, "code": code,
                               "observed_cents": observed, "expected_cents": expected})
        report = {"kpis": {"orders": orders, "units": units, "gross_cents": gross,
                           "anomalies": len(alerts)}, "alerts": alerts}
        if "inventory" in SCHEMAS[version]:
            report["inventory"] = _inventory_report(conn)
        if "returns" in SCHEMAS[version]:
            report["returns"] = _returns_report(conn, units, gross)
        return report
