"""Short-lived, encrypted snapshots for the offline view. No credentials or requests."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
import sqlite3
import time

from tzlocal import get_localzone

import vault
import stages

SERVICES = ("calendar", "reminder")
RETENTION = 14 * 86400
PER_SERVICE = 4
FILENAME = "icloud-cache.sqlite3"
MAX_PAYLOAD = 4 * 1024 * 1024
MAX_FILE = 48 * 1024 * 1024
ERRORS = (vault.VaultError, sqlite3.Error, OSError, KeyError, TypeError, ValueError,
          OverflowError, RuntimeError)


def _files(folder: Path):
    for suffix in ("", "-journal", "-wal", "-shm"):
        path = folder / (FILENAME + suffix)
        if path.is_symlink() or path.is_junction():
            raise vault.VaultError
        yield path


def clear(folder: Path) -> None:
    """Caller holds the common vault lock. No other cache operation can be active."""
    for path in _files(folder):
        path.unlink(missing_ok=True)


@contextmanager
def _database(path: Path, *, create: bool = False):
    files = list(_files(path.parent))
    db_path = files[0]
    if not create and not db_path.exists():
        raise vault.VaultError
    if any(p.exists() and p.stat().st_size > MAX_FILE for p in files):
        raise vault.VaultError
    with closing(sqlite3.connect(db_path, timeout=0.2)) as db, db:
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_PAYLOAD + 1024)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA secure_delete=ON")
        db.execute("PRAGMA max_page_count=12288")
        db.execute("BEGIN IMMEDIATE")
        schema = db.execute("PRAGMA user_version").fetchone()[0]
        if schema == 0 and create:
            db.execute("CREATE TABLE generations (name TEXT PRIMARY KEY, token BLOB NOT NULL)")
            db.executemany("INSERT INTO generations VALUES (?, randomblob(16))",
                           [(name,) for name in (*SERVICES, "login")])
            db.execute("CREATE TABLE snapshots (id INTEGER PRIMARY KEY, kind TEXT, payload BLOB)")
            db.execute("PRAGMA user_version=1")
        elif schema != 1:
            raise vault.VaultError
        yield db


def _scope(req: dict) -> dict:
    account = vault._identity(req["account"], req["china"]).lower()
    start, end = date.fromisoformat(req["start"]), date.fromisoformat(req["end"])
    if (start.isoformat() != req["start"] or end.isoformat() != req["end"]
            or not 0 < (end - start).days <= 110):
        raise ValueError
    zone = getattr(get_localzone(), "key", None)
    if not zone:
        raise ValueError
    return dict(account=account, china=req["china"], zone=zone,
                start=req["start"], end=req["end"])


def _rows(db: sqlite3.Connection, now: int, kind: str | None = None):
    """Only eight encrypted rows exist. Keep dates, identity and zone out of SQL."""
    rows = db.execute(
        "SELECT id,kind,payload FROM snapshots WHERE ? IS NULL OR kind=? ORDER BY id DESC LIMIT ?",
        (kind, kind, 2 * PER_SERVICE + 1),
    ).fetchall()
    if len(rows) > 2 * PER_SERVICE:
        raise ValueError
    for key, service, blob in rows:
        try:
            entry = json.loads(vault._dpapi(blob, decrypt=True))
            if (entry["kind"] != service or service not in SERVICES
                    or not 0 <= now - entry["timestamp"] < RETENTION
                    or entry["data"]["status"] != "ok" or not isinstance(entry["data"]["items"], list)):
                raise ValueError
        except ERRORS:
            db.execute("DELETE FROM snapshots WHERE id=?", (key,))
            continue
        yield key, entry


def _invalidate(db: sqlite3.Connection, kind: str) -> None:
    db.execute("DELETE FROM snapshots WHERE kind=?", (kind,))
    db.execute("UPDATE generations SET token=randomblob(16) WHERE name=?", (kind,))


@dataclass
class Ticket:
    scope: dict
    kind: str
    login: bytes
    generation: bytes
    writing: bool
    reused: bool = False


def begin(req: dict, login: bytes | None = None) -> Ticket | None:
    """Take a generation before I/O so a slow read cannot revive pre-write data."""
    try:
        scope = _scope(req)
        kind = req["kind"]
        writing = req.get("change") is not None
        if kind not in SERVICES or (writing and req.get("confirmed") is not True):
            return None
        with vault._locked_path() as path:
            vault._bound(path, scope["account"], scope["china"])
            with _database(path, create=login is None) as db:
                tokens = dict(db.execute("SELECT name,token FROM generations"))
                if login is not None and tokens["login"] != login:
                    return None
                if writing:
                    # An abruptly killed process cannot tell us if the server committed.
                    _invalidate(db, kind)
                    tokens = dict(db.execute("SELECT name,token FROM generations"))
                return Ticket(scope, kind, tokens["login"], tokens[kind], writing)
    except ERRORS:
        return None


def restore(ticket: Ticket | None) -> dict | None:
    """Provider-private. Never put a checkpoint into the cache.load IPC response."""
    if not ticket or ticket.writing:
        return None
    try:
        scope = ticket.scope
        with vault._locked_path() as path:
            vault._bound(path, scope["account"], scope["china"])
            with _database(path) as db:
                tokens = dict(db.execute("SELECT name,token FROM generations"))
                if tokens["login"] != ticket.login or tokens[ticket.kind] != ticket.generation:
                    return None
                mismatch = False
                for _, entry in _rows(db, int(time.time()), ticket.kind):
                    if not all(entry[k] == v for k, v in scope.items()):
                        mismatch = True
                        continue
                    if (entry.get("revision") == 1 and entry.get("login") == ticket.login.hex()
                            and entry.get("generation") == ticket.generation.hex()
                            and isinstance(entry.get("checkpoint"), dict)):
                        return entry["checkpoint"]
                    stages.count("no_checkpoint")
                    return None
                stages.count("range_miss" if mismatch else "no_checkpoint")
    except ERRORS:
        stages.count("cache_error")
    return None


def _seal(record: dict) -> bytes:
    raw = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()
    return vault._dpapi(raw, decrypt=False)


def finish(ticket: Ticket | None, result: dict, checkpoint: dict | None = None) -> bool:
    if ticket is None:
        return False
    try:
        scope, kind = ticket.scope, ticket.kind
        with vault._locked_path() as path:
            vault._bound(path, scope["account"], scope["china"])
            with _database(path) as db:
                tokens = dict(db.execute("SELECT name,token FROM generations"))
                if tokens["login"] != ticket.login or tokens[kind] != ticket.generation:
                    return False
                if ticket.writing:
                    # Discard snapshots taken while the write was in flight, too.
                    _invalidate(db, kind)
                if (result.get("status") != "ok" or not isinstance(result.get("items"), list)
                        or (ticket.writing and result.get("verified") is not True)):
                    return False
                now = int(time.time())
                # Explicit allowlist. Never serialize the request, session or vault state.
                data = {k: result[k] for k in ("status", "items", "target", "targets", "sources", "blocked",
                                                "verified", "saved") if k in result}
                for key, entry in _rows(db, now, kind):
                    if all(entry[k] == v for k, v in scope.items()):
                        # Compare the complete projection and cursor. Even an empty
                        # change page can advance the token. Never slide the TTL.
                        if (not ticket.writing and result.get("sync_mode") == "unchanged"
                                and entry["data"] == data and entry.get("revision") == 1
                                and entry.get("login") == ticket.login.hex()
                                and entry.get("generation") == ticket.generation.hex()
                                and checkpoint and entry.get("checkpoint") == checkpoint):
                            ticket.reused = True
                            return True
                        db.execute("DELETE FROM snapshots WHERE id=?", (key,))
                record = {**scope, "kind": kind, "timestamp": now, "data": data}
                sealed = None
                if not ticket.writing and isinstance(checkpoint, dict):
                    try:
                        sealed = _seal(dict(record, revision=1, login=ticket.login.hex(),
                                            generation=ticket.generation.hex(), checkpoint=checkpoint))
                    except ERRORS:
                        # Larger projections can exceed DPAPI's payload budget.
                        stages.count("saved_without_cursor")
                if sealed is None:
                    sealed = _seal(record)
                db.execute("INSERT INTO snapshots(kind,payload) VALUES (?,?)", (kind, sealed))
                db.execute("DELETE FROM snapshots WHERE id IN (SELECT id FROM snapshots "
                           "WHERE kind=? ORDER BY id DESC LIMIT -1 OFFSET ?)", (kind, PER_SERVICE))
                return True
    except ERRORS:
        return False


def load(req: dict) -> dict:
    empty = {"status": "cache", "calendar": None, "reminder": None}
    if req.keys() != {"cache", "account", "china", "start", "end"} or req["cache"] != "load":
        return empty
    try:
        scope = _scope(req)
        reply = empty.copy()
        with vault._locked_path() as path:
            state = vault._read(path)
            if state["account"].lower() != scope["account"] or state["china"] != scope["china"]:
                return empty
            with _database(path) as db:
                for _, entry in _rows(db, int(time.time())):
                    kind = entry["kind"]
                    if (reply[kind] is None
                            and all(entry[k] == scope[k] for k in ("account", "china", "zone"))
                            and entry["start"] <= scope["start"] and scope["end"] <= entry["end"]):
                        reply[kind] = {k: entry[k] for k in ("start", "end", "timestamp", "data")}
        return reply
    except ERRORS:
        return empty
