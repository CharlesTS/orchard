"""Windows DPAPI + SQLite integration. No real vault, network, or user content."""

from contextlib import ExitStack, closing
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from zoneinfo import ZoneInfo

import pytest

import adapters
import bridge
import cache
import vault

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")

LOGIN = {"vault": "save", "account": "demo@example.invalid", "china": True, "password": "demo-only-test-fake"}
READ = dict(kind="calendar", account=LOGIN["account"], china=True, workspace=True, cache=True,
            start="2026-01-01", end="2026-04-21", password=LOGIN["password"], sync=True)
WRITE = dict(READ, confirmed=True, change={"op": "delete"})
LOAD = dict(cache="load", account=READ["account"], china=True, start="2026-03-01", end="2026-04-01")
EMPTY = {"status": "cache", "calendar": None, "reminder": None}
CLEAR = {"vault": "clear"}


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(cache, "get_localzone", lambda: ZoneInfo("Asia/Shanghai"))
    return tmp_path / "Orchard" / cache.FILENAME


def call(request):
    output = BytesIO()
    bridge.run(BytesIO(json.dumps(request).encode() + b"\n"), output)
    return json.loads(output.getvalue())


def login(**changes):
    assert call(dict(LOGIN, **changes)) == {"status": "saved"}


def reply(title="脱敏测试"):
    return {"status": "ok", "target": "", "items": [
        {"title": title, "list": "测试清单", "date": "2026-03-17",
         "time": "09:00", "end": "11:00", "done": False},
    ]}


def save(request=READ, title="脱敏测试"):
    assert cache.finish(cache.begin(request), reply(title))


def test_authenticated_response_before_vault_save_and_encrypted_file(db, monkeypatch):
    monkeypatch.setattr(adapters, "read", lambda *_: reply())
    assert call(READ) == dict(reply(), cache_saved=True)
    assert call(LOAD) == EMPTY
    login()
    found = call(LOAD)
    cal = found["calendar"]
    assert cal["data"] == reply() and found["reminder"] is None
    assert (cal["start"], cal["end"]) == (READ["start"], READ["end"])
    assert isinstance(cal["timestamp"], int)
    for filename in db.parent.iterdir():
        raw = filename.read_bytes()
        assert not any(s.encode() in raw for s in (
            "脱敏测试", "测试清单", READ["start"], READ["account"], READ["password"], "Asia/Shanghai",
        ))
    with closing(sqlite3.connect(db)) as conn:
        blob, = conn.execute("SELECT payload FROM snapshots").fetchone()
        assert READ["password"].encode() not in vault._dpapi(blob, decrypt=True)


@pytest.mark.parametrize("overrides", [
    dict(account="different@example.invalid"), dict(china=False), dict(start="2025-12-31"),
    dict(end="2026-04-22"), dict(start="2026-01-01", end="2026-04-22"),
    dict(start="2026-03-33"), dict(start="2026-04-01"), dict(extra=1),
])
def test_noncovering_or_wrong_account(overrides):
    login()
    save()
    assert call(dict(LOAD, **overrides)) == EMPTY


def test_zone_and_account_isolation(monkeypatch):
    login()
    save()
    assert call(dict(LOAD, account=LOGIN["account"].upper()))["calendar"]
    assert cache.begin(dict(READ, account="other@example.invalid")) is None
    assert cache.begin(dict(READ, china=False)) is None
    monkeypatch.setattr(cache, "get_localzone", lambda: ZoneInfo("Europe/London"))
    assert call(LOAD) == EMPTY


def test_keep_four_distinct_ranges_per_service_and_select_latest(db):
    login()
    save(dict(READ, kind="reminder"), "rem")
    for i in range(1, 6):
        save(dict(READ, start=f"2026-01-{i:02}"), str(i))
    save(dict(READ, start="2026-01-03"), "replacement")
    assert call(LOAD)["calendar"]["data"] == reply("replacement")
    earlier = call(dict(LOAD, start="2026-01-01"))
    assert earlier["calendar"] is None and earlier["reminder"]["data"] == reply("rem")
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM snapshots").fetchone()[0] == 5


@pytest.mark.parametrize("shift", [-1, cache.RETENTION, cache.RETENTION + 5])
def test_expired_or_future_data_pruned(db, monkeypatch, shift):
    login()
    save()
    stamp = call(LOAD)["calendar"]["timestamp"]
    monkeypatch.setattr(cache.time, "time", lambda: stamp + shift)
    assert call(LOAD) == EMPTY
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM snapshots").fetchone()[0] == 0


def test_verified_write_clears_other_ranges_and_service_stays_intact(monkeypatch):
    login()
    save()
    save(dict(READ, kind="reminder"))
    updated = dict(reply("updated"), verified=True)
    monkeypatch.setattr(adapters, "read", lambda *_: updated.copy())
    assert call(dict(WRITE, start="2026-02-01"))["cache_saved"]
    assert call(LOAD)["calendar"]["data"] == updated
    previous = call(dict(LOAD, start="2026-01-01"))
    assert previous["calendar"] is None and previous["reminder"]["data"] == reply()


@pytest.mark.parametrize("error", ["conflict", "unknown", "unverified"])
def test_write_failure_invalidates_data_and_blocks_late_reader(monkeypatch, error):
    login()
    save()
    late = cache.begin(READ)
    remote = reply() if error == "unverified" else {"status": "error", "error": error}
    monkeypatch.setattr(adapters, "read", lambda *_: remote)
    assert call(WRITE)["error"] == ("unknown" if error == "unverified" else error)
    assert not cache.finish(late, reply("late"))
    assert call(LOAD) == EMPTY


def test_interrupted_write_discards_old_data_before_network_io():
    login()
    save()
    assert cache.begin(WRITE)
    assert call(LOAD) == EMPTY


def test_logout_prevents_previous_pipe_from_restoring_cache(db):
    login()
    save()
    old = cache.begin(READ)
    assert call(CLEAR) == {"status": "saved"}
    assert not list(db.parent.iterdir())
    assert not cache.finish(old, reply())
    login()
    save(title="fresh")
    assert cache.begin(READ, old.login) is None
    assert not cache.finish(old, reply())
    assert call(LOAD)["calendar"]["data"] == reply("fresh")
    assert call(CLEAR) == {"status": "saved"}
    login(account="other@example.invalid")
    assert call(dict(LOAD, account="other@example.invalid")) == EMPTY


def test_parallel_services_commit_without_overwriting_each_other():
    login()
    # Only local fixtures and IPC. Both children inherit the isolated LOCALAPPDATA.
    script = """
import cache, json, sys
from zoneinfo import ZoneInfo
cache.get_localzone = lambda: ZoneInfo("Asia/Shanghai")
req = json.loads(sys.stdin.readline())
ticket = cache.begin(req)
print('ready', flush=True)
result = json.loads(sys.stdin.readline())
assert cache.finish(ticket, result)
"""
    with ExitStack() as stack:
        children = [stack.enter_context(subprocess.Popen(
            [sys.executable, "-B", "-c", script], cwd=Path(cache.__file__).parent,
            text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )) for _ in cache.SERVICES]
        for kind, child in zip(cache.SERVICES, children):
            child.stdin.write(json.dumps(dict(READ, kind=kind, password="")) + "\n")
            child.stdin.flush()
        assert all(child.stdout.readline().strip() == "ready" for child in children)
        for child in children:
            child.stdin.write(json.dumps(reply()) + "\n")
            child.stdin.flush()
        assert all(child.wait(timeout=15) == 0 for child in children)
    result = call(LOAD)
    assert all(result[kind]["data"] == reply() for kind in cache.SERVICES)


def test_cache_errors_do_not_override_remote_results(db, monkeypatch):
    login()
    monkeypatch.setattr(adapters, "read", lambda *_: reply())
    with vault._locked_path():
        assert call(READ) == dict(reply(), cache_saved=False)
    assert call(READ)["cache_saved"]
    db.write_bytes(b"damaged")
    assert call(LOAD) == EMPTY
    assert call(READ) == dict(reply(), cache_saved=False)
    assert call(CLEAR) == {"status": "saved"}
    assert not db.exists()


def test_damaged_ciphertext_isolated_from_other_service(db):
    login()
    save()
    save(dict(READ, kind="reminder"))
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE snapshots SET payload=? WHERE kind='calendar'", (b"invalid",))
    response = call(LOAD)
    assert response["calendar"] is None and response["reminder"]["data"] == reply()


def test_cache_does_not_store_failed_queries_or_legacy_responses(db, monkeypatch):
    login()
    monkeypatch.setattr(adapters, "read", lambda *_: reply())
    assert call(dict(READ, workspace=False)) == reply()
    assert call(dict(READ, cache=False)) == reply()
    assert not db.exists()
    save()
    failure = {"status": "error", "error": "network"}
    monkeypatch.setattr(adapters, "read", lambda *_: failure)
    assert call(READ) == failure
    assert call(LOAD)["calendar"]["data"] == reply()


def test_size_caps_and_two_service_reply(monkeypatch):
    login()
    too_large = reply("z" * cache.MAX_PAYLOAD)
    assert not cache.finish(cache.begin(READ), too_large)
    monkeypatch.setattr(adapters, "read", lambda *_: too_large)
    assert call(READ) == {"status": "error", "error": "limit"}
    text = "x" * (cache.MAX_PAYLOAD // 2 + 500)
    save(READ, text)
    save(dict(READ, kind="reminder"), text)
    both = call(LOAD)
    assert all(both[kind]["data"] == reply(text) for kind in cache.SERVICES)


@pytest.mark.parametrize("kind", ["calendar", "reminder"])
def test_checkpoint_binding_and_privacy(db, kind):
    login()
    req = dict(READ, kind=kind)
    ticket = cache.begin(req)
    saved = {"token": "offline-only-marker"}
    assert cache.finish(ticket, reply(), saved)
    assert cache.restore(cache.begin(req)) == saved
    assert b"offline-only-marker" not in db.read_bytes()
    assert "offline-only-marker" not in json.dumps(call(LOAD))
    for change in (dict(start="2026-01-02"), dict(account="other@example.invalid"), dict(china=False)):
        assert cache.restore(cache.begin(dict(req, **change))) is None
    assert cache.restore(cache.begin(dict(WRITE, kind=kind))) is None
    assert not cache.finish(ticket, reply(), saved)
    assert cache.restore(cache.begin(req)) is None
    assert cache.finish(cache.begin(req), reply(), saved)
    call(CLEAR)
    login()
    assert cache.restore(cache.begin(req)) is None


def test_oversize_checkpoint_keeps_display_cache(db):
    login()
    assert cache.finish(cache.begin(READ), reply(), {"token": "x" * cache.MAX_PAYLOAD})
    assert cache.restore(cache.begin(READ)) is None
    assert call(LOAD)["calendar"]["data"] == reply()
def test_skip_unchanged_preserves_timestamp_and_advancing_cursor(db, monkeypatch):
    login()
    original = {"token": "fake-token-one"}
    result = dict(reply(), sync_mode="unchanged")
    assert cache.finish(cache.begin(READ), result, original)
    with monkeypatch.context() as patch:
        patch.setattr(cache, "_seal", lambda *_: pytest.fail("redundant encryption"))
        ticket = cache.begin(READ)
        assert cache.finish(ticket, result, original) and ticket.reused
    updated = {"token": "fake-token-two"}
    ticket = cache.begin(READ)
    assert cache.finish(ticket, result, updated) and not ticket.reused
    assert cache.restore(cache.begin(READ)) == updated
    ticket = cache.begin(READ)
    assert cache.finish(ticket, dict(reply("变化"), sync_mode="unchanged"), updated)
    assert not ticket.reused
    assert call(LOAD)["calendar"]["data"]["items"][0]["title"] == "变化"
