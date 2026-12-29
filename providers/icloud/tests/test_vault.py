"""Current-user DPAPI smoke tests. All writes are confined to pytest's sandbox."""

import json
import os

import pytest

import vault


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")

ACCOUNT = "offline@example.invalid"
SAVE = {"vault": "save", "account": ACCOUNT, "china": True, "password": "demo-only-test-fake"}
LOAD = {"vault": "load"}
CLEAR = {"vault": "clear"}
EMPTY = {"status": "vault", "account": "", "china": False, "password": "", "reminder": False}
ERROR = {"status": "error", "error": "vault"}
SAVED = {"status": "saved"}
SESSION = {
    "version": "2026.12.4",
    "data": {"session_token": "fake-session-只用于测试"},
    "cookies": [{"name": "example", "value": "mock-cookie-for-offline-test"}],
}


@pytest.fixture(autouse=True)
def path(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    return tmp_path / "Orchard" / "icloud.dpapi"


def test_empty_and_idempotent_logout(path):
    assert vault.command(LOAD) == EMPTY
    assert vault.load_session(ACCOUNT, True) == {}
    assert vault.command(CLEAR) == SAVED
    assert not path.exists()


@pytest.mark.parametrize("calendar_first", [False, True])
def test_one_encrypted_record_both_orders(path, calendar_first, capsys):
    if calendar_first:
        assert vault.command(SAVE) == SAVED
        assert vault.load_session(ACCOUNT, True) == {}
        assert vault.command(LOAD)["reminder"] is False
    vault.save_session(ACCOUNT, True, SESSION)
    if not calendar_first:
        assert vault.command(LOAD) == dict(EMPTY, account=ACCOUNT, china=True, reminder=True)
        assert vault.command(SAVE) == SAVED
    assert vault.command(LOAD) == dict(EMPTY, account=ACCOUNT, china=True,
                                       password=SAVE["password"], reminder=True)
    assert vault.load_session(ACCOUNT.upper(), True) == SESSION
    assert list(path.parent.iterdir()) == [path]
    data = path.read_bytes()
    for secret in (ACCOUNT, SAVE["password"], SESSION["data"]["session_token"],
                   SESSION["cookies"][0]["value"]):
        assert secret.encode() not in data
    assert vault.command(SAVE) == SAVED
    assert path.read_bytes() != data
    assert vault.load_session(ACCOUNT, True) == SESSION
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("account,china", [("other@example.invalid", True), (ACCOUNT, False)])
def test_isolation_and_switch_only_after_clear(path, account, china):
    assert vault.command(SAVE) == SAVED
    vault.save_session(ACCOUNT, True, SESSION)
    previous = path.read_bytes()
    assert vault.command(dict(SAVE, account=account, china=china)) == ERROR
    with pytest.raises(vault.VaultError):
        vault.load_session(account, china)
    with pytest.raises(vault.VaultError):
        vault.save_session(account, china, SESSION)
    assert path.read_bytes() == previous
    path.with_suffix(".tmp").write_bytes(previous)
    assert vault.command(CLEAR) == SAVED
    assert not list(path.parent.iterdir())
    assert vault.command(LOAD) == EMPTY
    assert vault.command(dict(SAVE, account=account, china=china)) == SAVED
    assert vault.load_session(account, china) == {}


def test_failed_replace_preserves_both_fields(path, monkeypatch):
    assert vault.command(SAVE) == SAVED
    vault.save_session(ACCOUNT, True, SESSION)
    previous = path.read_bytes()

    def fail(src, dst):
        assert src.parent == dst.parent == path.parent
        assert ACCOUNT.encode() not in src.read_bytes()
        raise PermissionError("fake sensitive text")

    monkeypatch.setattr(vault.os, "replace", fail)
    assert vault.command(dict(SAVE, password="test-demo-only-fake")) == ERROR
    with pytest.raises(vault.VaultError) as exc:
        vault.save_session(ACCOUNT, True, {"data": {}})
    assert not str(exc.value)
    assert path.read_bytes() == previous
    assert list(path.parent.iterdir()) == [path]
    assert vault.load_session(ACCOUNT, True) == SESSION


def test_damaged_state_fails_closed_but_can_be_cleared(path):
    assert vault.command(SAVE) == SAVED
    damaged = path.read_bytes()[:-16]
    path.write_bytes(damaged)
    assert vault.command(LOAD) == vault.command(SAVE) == ERROR
    with pytest.raises(vault.VaultError):
        vault.load_session(ACCOUNT, True)
    with pytest.raises(vault.VaultError):
        vault.save_session(ACCOUNT, True, SESSION)
    assert path.read_bytes() == damaged
    assert vault.command(CLEAR) == SAVED
    assert vault.command(LOAD) == EMPTY


def test_invalid_format_and_lock_contention(path):
    with vault._locked_path():
        assert vault.command(SAVE) == ERROR
        assert vault.command(CLEAR) == ERROR
    assert vault.command(SAVE) == SAVED
    path.write_bytes(vault._dpapi(json.dumps({"format": "unknown"}).encode(), decrypt=False))
    assert vault.command(LOAD) == ERROR
    assert vault.command(CLEAR) == SAVED


@pytest.mark.parametrize("request_data", [
    {}, {"vault": "other"}, dict(SAVE, account=""), dict(SAVE, china=1),
    dict(SAVE, password="not-an-app-specific-password"), dict(SAVE, code="000000"),
    dict(SAVE, password=None), dict(CLEAR, account=ACCOUNT), dict(LOAD, china=False),
])
def test_reject_bad_requests_without_disclosure(path, request_data):
    assert vault.command(request_data) == ERROR
    assert not path.exists()


@pytest.mark.parametrize("payload", [None, {"password": "fake"}, {"code": "000000"},
                                     {"data": object()}, {"data": float("nan")}])
def test_reject_login_input_or_invalid_session(path, payload):
    with pytest.raises(vault.VaultError):
        vault.save_session(ACCOUNT, True, payload)
    assert not path.exists()


def test_missing_localappdata_has_no_fallback(monkeypatch):
    monkeypatch.delenv("LOCALAPPDATA")
    assert vault.command(LOAD) == vault.command(SAVE) == vault.command(CLEAR) == ERROR
    with pytest.raises(vault.VaultError):
        vault.load_session(ACCOUNT, True)
