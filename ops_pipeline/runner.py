"""Run hash-pinned local feed batches once or at a bounded fixed delay."""

from contextlib import contextmanager
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import time

from . import core

FEEDS = {"orders": "orders.csv", "prices": "prices.json",
         "inventory": "inventory.csv", "returns": "returns.csv"}
MANIFEST_LIMIT = 64 * 1024
SHA256 = re.compile(r"[0-9a-f]{64}")
OPERATION_ERRORS = (ValueError, OSError, sqlite3.Error, csv.Error, RecursionError, subprocess.TimeoutExpired)


@contextmanager
def _directory(path):
    # Open each directory component without following symlinks. Child opens are
    # relative to this descriptor even if the publisher later renames a directory.
    path = Path(path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor or ".", flags)
    try:
        parts = path.parts[1:] if path.anchor else path.parts
        for part in parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _identity(info):
    return (info.st_dev, info.st_ino)


def _read_at(directory, name, limit, excluded):
    before = os.stat(name, dir_fd=directory, follow_symlinks=False)
    identity = _identity(before)
    if not stat.S_ISREG(before.st_mode) or identity in excluded:
        raise core.InputError(f"expected a distinct regular input file: {name}")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
        after = os.fstat(stream.fileno())
        if not stat.S_ISREG(after.st_mode) or _identity(after) != identity:
            raise core.InputError(f"input was replaced during capture: {name}")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise core.InputError(f"{name} exceeds the {limit}-byte limit")
    excluded.add(identity)
    return data


def _manifest(data):
    try:
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=core._object)
    except (ValueError, RecursionError) as exc:
        raise core.InputError("invalid manifest JSON") from exc
    if not isinstance(obj, dict) or obj.keys() != {"version", "batch_id", "sha256"}:
        raise core.InputError("manifest must contain exactly version, batch_id and sha256")
    if type(obj["version"]) is not int or obj["version"] != 1:
        raise core.InputError("unsupported manifest version")
    batch_id = core._id(obj["batch_id"])
    hashes = obj["sha256"]
    if not isinstance(hashes, dict) or hashes.keys() != FEEDS.keys():
        raise core.InputError("manifest must identify all four feed hashes")
    if any(not isinstance(x, str) or not SHA256.fullmatch(x) for x in hashes.values()):
        raise core.InputError("expected lowercase SHA-256 digests in manifest")
    return batch_id, hashes


def run_batch(db, batch_dir):
    """Verify exactly the captured feed bytes before giving them to the writer."""
    db = Path(db)
    if not db.name or db.name.endswith(("-journal", "-wal", "-shm")):
        raise core.InputError("choose a dedicated warehouse path")
    reserved = {db.name + suffix for suffix in ("", "-journal", "-wal", "-shm")}
    with _directory(batch_dir) as sources, _directory(db.parent) as parent:
        if os.path.samestat(os.fstat(sources), os.fstat(parent)) and reserved.intersection(
                {"manifest.json", *FEEDS.values()}):
            raise core.InputError("warehouse namespace overlaps the batch inputs")
        excluded = set()
        for name in reserved:
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                raise core.InputError("unexpected file type in warehouse namespace")
            excluded.add(_identity(info))
        manifest = _read_at(sources, "manifest.json", MANIFEST_LIMIT, excluded)
        batch_id, hashes = _manifest(manifest)
        feeds = {}
        for name, filename in FEEDS.items():
            data = _read_at(sources, filename, core.MAX_INPUT_BYTES, excluded)
            if hashlib.sha256(data).hexdigest() != hashes[name]:
                raise core.InputError(f"SHA-256 mismatch for {filename}")
            feeds[name] = data
        return core.ingest_batch(db, batch_id, feeds)


def schedule(db, batch_dir, ticks, interval_seconds):
    """Start immediately, wait only between ticks and return the final tick's status."""
    if type(ticks) is not int or not 1 <= ticks <= 60:
        raise core.InputError("ticks must be an integer from 1 to 60")
    if type(interval_seconds) is not int or not 1 <= interval_seconds <= 3600:
        raise core.InputError("interval-seconds must be an integer from 1 to 3600")
    for tick in range(1, ticks + 1):
        try:
            receipt = run_batch(db, batch_dir)
            event = {"tick": tick, "status": "ok", "receipt": receipt}
        except OPERATION_ERRORS as exc:
            event = {"tick": tick, "status": "error", "error": str(exc)}
        print(json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=False), flush=True)
        if tick < ticks:
            time.sleep(interval_seconds)
    return int(event["status"] == "error")
