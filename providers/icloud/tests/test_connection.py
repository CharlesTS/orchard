"""No account access. Exercise the same stdin/stdout handshake as the desktop."""
from io import BytesIO
import json
import sys
from unittest.mock import MagicMock

import pytest
from pyicloud.cookie_jar import PyiCloudCookieJar

import pyicloud
import adapters as a
import bridge
import reminder_sync

LOGIN = dict(kind="reminder", account="offline@example.invalid", password="fake",
             china=True, persistent=True, sync=True, start="2026-12-01", end="2027-01-01")
REFRESH = dict(LOGIN, password="")
CODE = {"code": "123456"}
REMEMBER = dict(LOGIN, remember=True, workspace=True)
RESTORE = dict(REMEMBER, resume=True, password="")
NEXT = dict(RESTORE, resume=False, start="2027-01-01", end="2027-02-01")
CHANGE = dict(op="create", target="list", title="demo", date="", time="", end="", id="", version="")


@pytest.fixture(autouse=True)
def isolate_vault(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))


@pytest.fixture
def api(monkeypatch):
    service = MagicMock()
    service.requires_2fa = True
    service.requires_2sa = False
    service.two_factor_delivery_method = "trusted_device"
    service._two_factor_code_requested = True
    service._can_request_sms_2fa_code.return_value = False
    service.reminders.lists.return_value = []
    service.validate_2fa_code.side_effect = lambda code: (
        code == CODE["code"] and not setattr(service, "requires_2fa", False)
    )
    monkeypatch.setattr(pyicloud, "PyiCloudService", MagicMock(return_value=service))
    return service


def pipe(*requests):
    target = BytesIO()
    bridge.run(BytesIO(b"".join(json.dumps(req).encode() + b"\n" for req in requests)), target)
    return list(map(json.loads, target.getvalue().splitlines()))


def test_same_connection_one_auth_even_after_multiple_refreshes(api):
    prompt, first, second, third = pipe(LOGIN, CODE, REFRESH, REFRESH)
    assert prompt == {"status": "2fa", "method": "trusted_device", "can_sms": False}
    assert first == second == third and first["status"] == "ok"
    api.authenticate.assert_called_once()
    api.request_2fa_code.assert_not_called()
    api.validate_2fa_code.assert_called_once()
    assert api.reminders.lists.call_count == 3
    assert api._password_raw is None
    api.session.__exit__.assert_called_once()


def test_sms_change_needs_explicit_request(api):
    api._can_request_sms_2fa_code.return_value = True
    first, sms, result = pipe(LOGIN, {"request_sms": True}, CODE)
    assert first["can_sms"]
    assert sms == {"status": "2fa", "method": "sms", "can_sms": False}
    assert result["status"] == "ok"
    api._request_sms_2fa_code.assert_called_once()


@pytest.mark.parametrize("method", ["sms", "unknown", "private-string"])
def test_no_repeat_or_untrusted_output(api, method):
    api.two_factor_delivery_method = method
    prompt, result = pipe(LOGIN, {"request_sms": True})
    assert prompt["method"] == ("sms" if method == "sms" else "unknown")
    assert result["error"] == "auth"
    api._request_sms_2fa_code.assert_not_called()


def test_not_in_flight_does_not_claim_delivery(api):
    api._two_factor_code_requested = False
    assert pipe(LOGIN, CODE)[0]["method"] == "unknown"


@pytest.mark.parametrize("field,value", [
    ("account", "other@example.invalid"), ("password", "fake"), ("china", False),
    ("kind", "calendar"), ("workspace", True), ("resume", True),
    ("persistent", False), ("sync", False),
])
def test_session_cannot_change_scope(api, field, value):
    assert pipe(LOGIN, CODE, {**REFRESH, field: value})[-1]["error"] == "unsupported"
    api.reminders.lists.assert_called_once()


def test_auth_expiry_ends_child_without_retry(api):
    api.reminders.lists.side_effect = [[], a.AuthenticationError()]
    results = pipe(LOGIN, CODE, REFRESH, REFRESH)
    assert len(results) == 3 and results[-1] == {"status": "error", "error": "auth"}
    api.authenticate.assert_called_once()


def test_cannot_start_session_with_write(api):
    assert pipe(dict(LOGIN, change={}, confirmed=True))[0]["error"] == "unsupported"
    api.authenticate.assert_not_called()


def test_ownership_stays_in_provider_and_unverified_write_is_unknown(api, monkeypatch):
    sync = MagicMock(return_value={"status": "ok", "items": [], "target": "list"})
    monkeypatch.setattr(reminder_sync, "sync", sync)
    change = dict(op="create", target="list", title="demo", date="", time="", end="", id="", version="")
    result = pipe(LOGIN, CODE, dict(REFRESH, confirmed=True, change=change, owned={"other": "tag"}))
    assert result[-1] == {"status": "error", "error": "unknown"}
    assert sync.call_args.args[0].password == ""
    assert sync.call_args.args[3] == {}
    assert sync.call_args.kwargs["service"] is api.reminders
    api.authenticate.assert_called_once()


def test_change_window_by_read_only_and_retain_workspace(api, monkeypatch):
    sync = MagicMock(return_value={"status": "ok", "items": [], "target": "list", "verified": True})
    monkeypatch.setattr(reminder_sync, "sync", sync)
    next_write = dict(NEXT, confirmed=True, change=CHANGE)
    _, _, denied, changed, wrong_scope, allowed = pipe(
        dict(LOGIN, workspace=True), CODE, next_write, NEXT, dict(NEXT, workspace=False), next_write,
    )
    assert denied["error"] == wrong_scope["error"] == "unsupported"
    assert changed["status"] == allowed["status"] == "ok"
    queries = [call.args[0] for call in sync.call_args_list]
    assert [q.start.isoformat() for q in queries] == [LOGIN["start"], NEXT["start"], NEXT["start"]]
    assert all(q.workspace and not q.password for q in queries)
    api.authenticate.assert_called_once()


def test_failed_page_does_not_authorize_new_range(api):
    api.reminders.lists.side_effect = [[], TimeoutError()]
    _, _, failed, denied, too_long = pipe(
        dict(LOGIN, workspace=True), CODE, NEXT, dict(NEXT, confirmed=True, change=CHANGE),
        dict(NEXT, end="2028-02-01"),
    )
    assert failed["error"] == "network" and denied["error"] == "unsupported"
    assert too_long["error"] == "limit"
    assert api.reminders.lists.call_count == 2


def _trusted(api):
    api.is_trusted_session = True
    api.session.data = {"client_id": "fixture", "session_token": "test-token",
                        "mid": "discard", "password": LOGIN["password"], "code": CODE["code"]}
    cookies = api.session.cookies = PyiCloudCookieJar()
    cookies.set("X-APPLE-WEBAUTH-TOKEN", "test-cookie", domain=".icloud.com.cn")
    cookies.set("X-APPLE-WEBAUTH-FMIP", "discard", domain=".icloud.com.cn")
    cookies.set("X-APPLE-WEBAUTH-USER", "discard", domain=".invalid")
    cookies.set("X-APPLE-WEBAUTH-VALIDATE", "discard", domain=".icloud.com.cn", expires=1)


def test_save_only_authenticated_session_once_and_filter_secrets(api, monkeypatch):
    _trusted(api)
    save = MagicMock()
    monkeypatch.setattr(a.vault, "save_session", save)
    _, login, refreshed = pipe(REMEMBER, CODE, NEXT)
    assert login["saved"] is True and "saved" not in refreshed
    save.assert_called_once()
    account, china, payload = save.call_args.args
    assert (account, china) == (LOGIN["account"], LOGIN["china"])
    assert payload["data"] == {"client_id": "fixture", "session_token": "test-token"}
    assert [row["value"] for row in payload["cookies"]] == ["test-cookie"]
    for text in ("discard", LOGIN["password"], CODE["code"]):
        assert text not in json.dumps(payload)
    assert "test-cookie" not in json.dumps(login)
    assert "test-token" not in json.dumps(login)


def test_failed_save_does_not_drop_connection(api, monkeypatch):
    _trusted(api)
    save = MagicMock(side_effect=a.vault.VaultError())
    monkeypatch.setattr(a.vault, "save_session", save)
    _, login, refreshed = pipe(REMEMBER, CODE, NEXT)
    assert login["saved"] is False and refreshed["status"] == "ok"
    save.assert_called_once()


def test_legacy_sign_in_does_not_persist_on_later_refresh(api, monkeypatch):
    _trusted(api)
    save = MagicMock()
    monkeypatch.setattr(a.vault, "save_session", save)
    _, first, second = pipe(LOGIN, CODE, dict(REFRESH, remember=True))
    assert first["status"] == second["status"] == "ok"
    assert "saved" not in first and "saved" not in second
    save.assert_not_called()


@pytest.mark.parametrize("request_data", [
    dict(RESTORE, password="not-empty"),
    dict(RESTORE, persistent=False, password="not-empty"),
])
def test_malformed_resume_never_sends_challenge(api, request_data):
    assert pipe(request_data) == [{"status": "error", "error": "auth"}]
    api.authenticate.assert_not_called()


def test_failed_snapshot_does_not_store_secrets(api, monkeypatch):
    _trusted(api)
    save = MagicMock()
    monkeypatch.setattr(a.vault, "save_session", save)
    api.reminders.lists.side_effect = TimeoutError()
    assert pipe(REMEMBER, CODE)[-1]["error"] == "network"
    save.assert_not_called()


@pytest.mark.parametrize("broken", ["missing", "expired", "untrusted", "challenge", "version", "damaged"])
def test_restore_errors_close_pipe_without_password_or_prompt(api, monkeypatch, broken):
    _trusted(api)
    save = MagicMock()
    monkeypatch.setattr(a.vault, "save_session", save)
    assert a._save_session(a.parse(REMEMBER), api)
    payload = save.call_args.args[2]
    if broken == "version":
        payload["version"] = "other"
    if broken == "damaged":
        payload["cookies"] = None
    api.get_auth_status.return_value = dict(
        authenticated=broken != "expired", trusted_session=broken != "untrusted",
        requires_2fa=broken == "challenge", requires_2sa=False,
    )
    api.requires_2fa = False
    monkeypatch.setattr(a.vault, "load_session", lambda *_: {} if broken == "missing" else payload)
    assert pipe(RESTORE, NEXT) == [{"status": "error", "error": "auth"}]
    api.authenticate.assert_not_called()
    api.validate_2fa_code.assert_not_called()
    api.reminders.lists.assert_not_called()
    save.assert_called_once()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_cold_start_real_pyicloud_and_dpapi(monkeypatch, tmp_path):
    # Use the pinned client and real local DPAPI only, never a live iCloud host.
    service = MagicMock()
    service.lists.return_value = []
    with a.TemporaryDirectory(dir=tmp_path) as folder:
        api = pyicloud.PyiCloudService(LOGIN["account"], "fake", china_mainland=True,
                                cookie_directory=folder, authenticate=False)
        api.data = {"hsaTrustedBrowser": True}
        api.session.data["session_token"] = "test-token"
        api.session.cookies.set("X-APPLE-WEBAUTH-TOKEN", "test-cookie", domain=".icloud.com.cn")
        assert a._save_session(a.parse(REMEMBER), api)
        api.session.close()
    assert all(b"test-token" not in f.read_bytes() for f in tmp_path.rglob("*") if f.is_file())

    def validate(client):
        assert client.session.data["session_token"] == "test-token"
        assert client.session.cookies.get("X-APPLE-WEBAUTH-TOKEN") == "test-cookie"
        assert client.params["clientId"] == api.params["clientId"]
        assert not client.session.trust_env and client.session.verify
        return {"hsaTrustedBrowser": True, "dsInfo": {"dsid": "fixture"}}

    auth = MagicMock(side_effect=AssertionError("interactive login"))
    save = MagicMock()
    monkeypatch.setattr(a.vault, "save_session", save)
    monkeypatch.setattr(pyicloud.PyiCloudService, "authenticate", auth)
    monkeypatch.setattr(pyicloud.PyiCloudService, "_validate_token", validate)
    monkeypatch.setattr(pyicloud.PyiCloudService, "_check_pcs_consent", lambda *_: {"isICDRSDisabled": False})
    monkeypatch.setattr(pyicloud.PyiCloudService, "get_webservice_url", lambda *_: "https://offline.invalid")
    monkeypatch.setattr("pyicloud.base.RemindersService", lambda **_: service)
    login, refreshed = pipe(RESTORE, NEXT)
    assert login["status"] == refreshed["status"] == "ok"
    auth.assert_not_called()
    save.assert_not_called()
    assert service.lists.call_count == 2
    monkeypatch.setattr(pyicloud.PyiCloudService, "_check_pcs_consent", lambda *_: {
        "isICDRSDisabled": True, "isDeviceConsentedForPCS": False,
    })
    assert pipe(RESTORE) == [{"status": "error", "error": "auth"}]
    assert pipe(dict(RESTORE, china=False)) == [{"status": "error", "error": "auth"}]
    assert pipe(dict(RESTORE, account="other@example.invalid")) == [{"status": "error", "error": "auth"}]


def test_vault_command_dispatched_once_then_exit(monkeypatch):
    command = MagicMock(return_value={"status": "saved"})
    monkeypatch.setattr(a.vault, "command", command)
    assert pipe({"vault": "clear"}, LOGIN) == [{"status": "saved"}]
    command.assert_called_once_with({"vault": "clear"})
def test_resume_transport_failure_is_retryable_without_authentication(api, monkeypatch):
    _trusted(api)
    saved = MagicMock()
    monkeypatch.setattr(a.vault, "save_session", saved)
    assert a._save_session(a.parse(REMEMBER), api)
    monkeypatch.setattr(a.vault, "load_session", lambda *_: saved.call_args.args[2])
    api.get_auth_status.side_effect = TimeoutError()
    assert pipe(RESTORE) == [{"status": "error", "error": "network"}]
    api.authenticate.assert_not_called()
    api.request_2fa_code.assert_not_called()
CALDAV = dict(REMEMBER, kind="calendar", password="mock-only-test-code")


def test_calendar_session_spans_multiple_queries_and_closes(monkeypatch):
    import calendar_sync
    worker = MagicMock()
    worker.sync.side_effect = [
        dict(status="ok", target="", items=[], sync_mode=mode)
        for mode in ("full", "unchanged", "full")
    ]
    ctor = MagicMock(return_value=worker)
    monkeypatch.setattr(calendar_sync, "CalendarSession", ctor)
    reads = pipe(CALDAV, CALDAV, dict(CALDAV, start="2027-03-01", end="2027-04-01"))
    assert [r["sync_mode"] for r in reads] == ["full", "unchanged", "full"]
    ctor.assert_called_once_with()
    worker.close.assert_called_once_with()
    assert worker.sync.call_count == 3
    assert worker.sync.call_args.args[0].start.isoformat() == "2027-03-01"


@pytest.mark.parametrize("mutation", [
    dict(china=False), dict(account="other@example.invalid"), dict(password="demo-only-test-fake"),
    dict(persistent=False), dict(kind="reminder"), dict(workspace=False), dict(sync=False),
    dict(resume=True), dict(change=CHANGE, confirmed=False),
])
def test_calendar_session_rejects_scope_change_and_unconfirmed_write(monkeypatch, mutation):
    import calendar_sync
    worker = MagicMock()
    worker.sync.return_value = dict(status="ok", target="", items=[])
    monkeypatch.setattr(calendar_sync, "CalendarSession", lambda: worker)
    reply = pipe(CALDAV, dict(CALDAV, **mutation), CALDAV)
    assert reply == [worker.sync.return_value, {"status":"error", "error":"unsupported"}]
    worker.sync.assert_called_once()
    worker.close.assert_called_once()


def test_calendar_timeout_after_dispatch_no_replay(monkeypatch):
    import calendar_sync
    worker = MagicMock()
    worker.sync.side_effect = [dict(status="ok", target="", items=[]), TimeoutError()]
    monkeypatch.setattr(calendar_sync, "CalendarSession", lambda: worker)
    write = dict(CALDAV, change=CHANGE, confirmed=True)
    replies = pipe(CALDAV, write, write)
    assert len(replies) == 2 and replies[-1]["status"] == "error"
    assert worker.sync.call_count == 2
    worker.close.assert_called_once()


def test_diagnostics_separate_human_wait_and_reset_each_request(api):
    login, refresh = dict(LOGIN, timings=True), dict(REFRESH, timings=True)
    challenge, first, second = pipe(login, CODE, refresh)
    assert challenge["status"] == "2fa"
    assert first["status"] == second["status"] == "ok"
    assert "challenge" in first["timings"] and "challenge" not in second["timings"]
    for item in [first, second]:
        assert all(type(value) in (int, bool) for value in item["timings"].values())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_rotated_credentials_survive_restart_and_stale_workers_cannot_recreate(api):
    _trusted(api)
    api.session.data.update(trust_token="trusted-1", account_country="CHN")
    q = a.parse(REMEMBER)
    from contextlib import ExitStack
    with ExitStack() as stack:
        session = a.ReminderSession(stack)
        assert a.read(REMEMBER, lambda *_: CODE, session)["saved"]
        original = a.vault.load_session(q.account, q.china)
        assert a.vault.command(dict(vault="save", account=q.account, china=q.china,
                                    password="mock-only-test-code"))["status"] == "saved"
        for i in range(2, 6):
            api.session.data.update(session_token=f"token-{i}", trust_token=f"trusted-{i}")
            api.session.cookies.set("X-APPLE-WEBAUTH-TOKEN", f"cookie-{i}", domain=".icloud.com.cn")
            result = a.read(NEXT, lambda *_: pytest.fail("prompt on refresh"), session)
            assert result["status"] == "ok" and "session_warning" not in result
            saved = a.vault.load_session(q.account, q.china)
            assert saved["data"]["session_token"] == f"token-{i}"
            assert saved["cookies"][0]["value"] == f"cookie-{i}"
            assert "trusted-" not in json.dumps(result)
        assert not a.vault.rotate_session(q.account, q.china, original, original)
        assert a.vault.command({"vault": "load"})["password"] == "mock-only-test-code"
    api.session.data.clear()
    api.session.data["client_id"] = "fixture"
    api.session.cookies.clear()
    api.get_auth_status.return_value = dict(authenticated=True, trusted_session=True,
                                            requires_2fa=False, requires_2sa=False)
    assert all(x["status"] == "ok" for x in pipe(RESTORE, NEXT, NEXT))
    assert api.session.data["trust_token"] == "trusted-5"
    assert api.session.cookies.get("X-APPLE-WEBAUTH-TOKEN") == "cookie-5"
    api.authenticate.assert_called_once()
    api.validate_2fa_code.assert_called_once()
    a.vault.command({"vault": "clear"})
    assert not a.vault.rotate_session(q.account, q.china, saved, original)
    assert not a.vault.load_session(q.account, q.china)


@pytest.mark.parametrize("code,expected", [(503, "network"), (429, "limit"), (421, "auth")])
def test_real_probe_does_not_mislabel_temporary_errors(monkeypatch, tmp_path, code, expected):
    from pyicloud.exceptions import PyiCloudAPIResponseException
    api = pyicloud.PyiCloudService(LOGIN["account"], "", china_mainland=True,
                                   cookie_directory=str(tmp_path), authenticate=False)
    api.data = {"hsaTrustedBrowser": True}
    api.session.data["session_token"] = "fake-token"
    api.session.cookies.set("X-APPLE-WEBAUTH-TOKEN", "test-cookie", domain=".icloud.com.cn")
    payload = a._snapshot_session(a.parse(REMEMBER), api)
    api.session.close()
    monkeypatch.setattr(a.vault, "load_session", lambda *_: payload)
    probe = MagicMock(side_effect=PyiCloudAPIResponseException("masked", code))
    monkeypatch.setattr(pyicloud.PyiCloudService, "_validate_token", probe)
    unexpected = MagicMock(side_effect=AssertionError("unexpected interactive login"))
    monkeypatch.setattr(pyicloud.PyiCloudService, "authenticate", unexpected)
    assert pipe(RESTORE) == [{"status": "error", "error": expected}]
    unexpected.assert_not_called()
    probe.assert_called_once()


@pytest.mark.parametrize("failure", ["expired", "challenge", "success"])
def test_trusted_exchange_once_never_asks_for_password_or_code(api, monkeypatch, failure):
    from pyicloud.exceptions import PyiCloudFailedLoginException
    _trusted(api)
    api.session.data.update(trust_token="fixture-trust", account_country="CHN")
    payload = a._snapshot_session(a.parse(REMEMBER), api)
    monkeypatch.setattr(a.vault, "load_session", lambda *_: payload)
    api.requires_2fa = False
    api.get_auth_status.return_value = dict(authenticated=False, trusted_session=False,
                                            requires_2fa=failure == "challenge", requires_2sa=False)
    if failure == "expired":
        api._authenticate_with_token.side_effect = PyiCloudFailedLoginException("expired")
    result = pipe(RESTORE, NEXT)
    if failure == "success":
        assert len(result) == 2 and all(r["status"] == "ok" for r in result)
    else:
        assert result == [{"status": "error", "error": "auth"}]
    assert api._authenticate_with_token.call_count == int(failure != "challenge")
    api.authenticate.assert_not_called()
    api.request_2fa_code.assert_not_called()
    api.validate_2fa_code.assert_not_called()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
@pytest.mark.parametrize("recover", [True, False])
def test_live_read_rejection_only_renews_once_and_never_retries_writes(api, recover):
    from pyicloud.services.reminders.exceptions import RemindersAuthError
    _trusted(api)
    api.session.data["trust_token"] = "trust-fixture"
    auth = RemindersAuthError("fixture")
    api.reminders.lists.side_effect = [[], auth, [] if recover else auth, []]
    results = pipe(REMEMBER, CODE, NEXT, NEXT)
    assert results[1]["saved"]
    api._authenticate_with_token.assert_called_once_with(require_trust=True)
    api.authenticate.assert_called_once()
    if recover:
        assert results[2]["status"] == results[3]["status"] == "ok"
    else:
        assert results[2:] == [{"status": "error", "error": "auth"}]
    assert a.vault.command({"vault": "load"})["reminder"]

@pytest.mark.parametrize("web_ok", [True, False])
def test_cold_start_rejected_cloudkit_grant_budget(api, monkeypatch, web_ok):
    from pyicloud.services.reminders.exceptions import RemindersAuthError
    _trusted(api)
    api.requires_2fa = False
    api.session.data["trust_token"] = "trust-fixture"
    payload = a._snapshot_session(a.parse(REMEMBER), api)
    monkeypatch.setattr(a.vault, "load_session", lambda *_: payload)
    api.get_auth_status.return_value = dict(authenticated=web_ok, trusted_session=web_ok,
                                            requires_2fa=False, requires_2sa=False)
    api.reminders.lists.side_effect = [RemindersAuthError("test"), []]
    result, = pipe(RESTORE)
    if web_ok:
        assert result["status"] == "ok"
        assert api.reminders.lists.call_count == 2
    else:
        assert result == {"status": "error", "error": "auth"}
        api.reminders.lists.assert_called_once()
    api._authenticate_with_token.assert_called_once_with(require_trust=True)
    api.authenticate.assert_not_called()
    api.request_2fa_code.assert_not_called()


def test_renewal_limit_is_not_password_expiry(api, monkeypatch):
    from pyicloud import exceptions
    _trusted(api)
    api.requires_2fa = False
    api.session.data["trust_token"] = "fixture"
    payload = a._snapshot_session(a.parse(REMEMBER), api)
    monkeypatch.setattr(a.vault, "load_session", lambda *_: payload)
    api.get_auth_status.return_value = dict(authenticated=False, trusted_session=False,
                                            requires_2fa=False, requires_2sa=False)
    def throttled(**kwargs):
        raise exceptions.PyiCloudFailedLoginException("fixture") from (
            exceptions.PyiCloudAPIResponseException("fixture", 429))
    api._authenticate_with_token.side_effect = throttled
    assert pipe(RESTORE) == [{"status": "error", "error": "limit"}]
    api.authenticate.assert_not_called()
    api.request_2fa_code.assert_not_called()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_pinned_client_renews_expired_cookie_then_restarts_without_challenge(tmp_path, monkeypatch):
    """Drive the actual PyiCloud token exchange, session headers and DPAPI."""
    import requests
    query = a.parse(REMEMBER)
    payload = dict(version=a.PYICLOUD, data=dict(client_id="fixture", session_token="fake-old",
                   trust_token="fake-trust", account_country="CHN"), cookies=[
        dict(name="X-APPLE-WEBAUTH-TOKEN", value="fake-expired", domain=".icloud.com.cn",
             domain_specified=True, path="/", expires=1)])
    a.vault.save_session(query.account, query.china, payload)
    endpoints = []

    def request(session, method, url, **kwargs):
        assert method.lower() == "post" and session.verify and not session.trust_env
        endpoints.append(url.rsplit("/", 1)[1])
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        response._content = b'{"hsaTrustedBrowser":true,"dsInfo":{"dsid":"test"}}'
        if endpoints == ["accountLogin"]:
            assert kwargs["json"] == dict(accountCountryCode="CHN", dsWebAuthToken="fake-old",
                                          extended_login=True, trustToken="fake-trust")
            session.cookies.set("X-APPLE-WEBAUTH-TOKEN", "fake-new", domain=".icloud.com.cn")
            response.headers["X-Apple-Session-Token"] = "fake-rotated"
            response.headers["X-Apple-TwoSV-Trust-Token"] = "fake-rotated-trust"
        else:
            assert endpoints == ["accountLogin", "validate"]
            assert session.cookies.get("X-APPLE-WEBAUTH-TOKEN") == "fake-new"
            assert session.data["session_token"] == "fake-rotated"
            assert session.data["trust_token"] == "fake-rotated-trust"
        return response

    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(pyicloud.PyiCloudService, "_check_pcs_consent", lambda *_: {"isICDRSDisabled": False})
    monkeypatch.setattr(pyicloud.PyiCloudService, "get_webservice_url", lambda *_: "https://offline.invalid")
    mock = MagicMock()
    mock.lists.return_value = []
    monkeypatch.setattr("pyicloud.base.RemindersService", lambda **_: mock)
    for _ in range(2):
        responses = pipe(RESTORE, NEXT)
        assert len(responses) == 2 and all(r["status"] == "ok" for r in responses)
        assert "fake-" not in json.dumps(responses)
    assert endpoints == ["accountLogin", "validate"]
    assert mock.lists.call_count == 4
    assert all(b"fake-rotated" not in f.read_bytes() for f in tmp_path.rglob("*") if f.is_file())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_trusted_pair_survives_without_short_cookie(api):
    _trusted(api)
    api.session.data.update(trust_token="fixture-trust")
    api.session.cookies.clear()
    login = pipe(dict(REMEMBER, timings=True), CODE)[1]
    assert login["saved"] and login["timings"]["session_saved"] == 1
    assert a.vault.load_session(LOGIN["account"], True)["cookies"] == []
    api.get_auth_status.return_value = dict(authenticated=False, trusted_session=False,
                                            requires_2fa=False, requires_2sa=False)
    restored, = pipe(dict(RESTORE, timings=True))
    assert restored["status"] == "ok" and restored["timings"]["session_renewed"] == 1
    api._authenticate_with_token.assert_called_once_with(require_trust=True)
    api.authenticate.assert_called_once()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_restart_real_bridge_session_and_token_rotation_across_processes(tmp_path):
    """Real child processes, Windows DPAPI and PyiCloud HTTP dispatch, never a live account."""
    import os
    from pathlib import Path
    import subprocess

    script = r"""
import sys
def offline(event, _args):
    if event.startswith("socket."):
        raise OSError("offline")
sys.addaudithook(offline)
import json, os, requests, pyicloud, bridge
from pyicloud import base
from unittest.mock import MagicMock
phase = sys.argv[1]
endpoints = []
def auth(api):
    assert phase == "login"
    api.data = {"hsaTrustedBrowser": True, "dsInfo":{"dsid":"test"}}
    api.session.data.update(session_token="fake-session", trust_token="fake-trust", account_country="CHN")
    api.session.cookies.set("X-APPLE-WEBAUTH-TOKEN","fake-cookie",domain=".icloud.com.cn")
def request(session, method, url, **kwargs):
    assert phase != "login" and session.verify and not session.trust_env
    assert url.startswith("https://setup.icloud.com.cn/setup/ws/1/")
    endpoint = url.rsplit("/",1)[-1]
    endpoints.append(endpoint)
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/json"
    response._content = b'{"hsaTrustedBrowser":true,"dsInfo":{"dsid":"test"}}'
    if endpoint == "validate":
        if phase == "reject_cookie":
            response.status_code = 450
            response.headers["X-Apple-Session-Token"] = "fake-rejected"
            response.headers["X-Apple-TwoSV-Trust-Token"] = "fake-rejected-trust"
        elif phase == "offline":
            response.status_code = 503
        elif phase == "expired":
            response.status_code = 421
        else:
            assert session.data["session_token"] == "fake-replaced"
            assert session.cookies.get("X-APPLE-WEBAUTH-TOKEN") == "fake-fresh"
    elif endpoint == "accountLogin":
        if phase == "expired":
            response.status_code = 401
        else:
            assert phase == "reject_cookie" and kwargs["json"]["trustToken"] == "fake-trust"
            assert kwargs["json"]["dsWebAuthToken"] == "fake-session"
            response.headers["X-Apple-Session-Token"] = "fake-replaced"
            session.cookies.set("X-APPLE-WEBAUTH-TOKEN","fake-fresh",domain=".icloud.com.cn")
    else:
        raise AssertionError("unexpected request")
    return response
pyicloud.PyiCloudService.authenticate = auth
pyicloud.PyiCloudService._check_pcs_consent = lambda *_: {"isICDRSDisabled": False}
pyicloud.PyiCloudService.get_webservice_url = lambda *_: "https://offline.invalid"
requests.Session.request = request
service = MagicMock()
service.lists.return_value = []
if phase == "reject_cookie":
    service.lists.side_effect = TimeoutError()
base.RemindersService = lambda **_: service
bridge.run(sys.stdin.buffer,sys.stdout.buffer)
assert endpoints == {"login":[], "reject_cookie":["validate","accountLogin"],
                     "offline":["validate"],"restart":["validate"],
                     "expired":["validate","accountLogin"]}[phase]
"""

    def run(phase, *reqs):
        p = subprocess.run(
            [sys.executable, "-E", "-s", "-B", "-X", "utf8", "-c", script, phase],
            input=b"".join(json.dumps(dict(r, timings=True)).encode() + b"\n" for r in reqs),
            cwd=Path(__file__).resolve().parents[1], env=dict(os.environ, LOCALAPPDATA=str(tmp_path)),
            check=True, capture_output=True, timeout=35)
        assert not p.stderr and b"fake" not in p.stdout and b"offline@example" not in p.stdout
        return [json.loads(line) for line in p.stdout.splitlines()]

    first, = run("login", REMEMBER)
    assert first["saved"]
    vault_file = tmp_path / "Orchard" / "icloud.dpapi"
    original = vault_file.read_bytes()
    failed, = run("reject_cookie", RESTORE)
    assert failed["error"] == "network"
    assert failed["timings"]["session_renewed"] == failed["timings"]["session_rotated"] == 1
    rotated = vault_file.read_bytes()
    assert original != rotated and b"fake" not in original + rotated
    unavailable, = run("offline", RESTORE)
    assert unavailable["error"] == "network" and vault_file.read_bytes() == rotated
    resumed, refreshed = run("restart", RESTORE, NEXT)
    assert resumed["status"] == refreshed["status"] == "ok"
    assert resumed["timings"]["session_restored"] == 1
    expired, = run("expired", RESTORE)
    assert expired["error"] == "auth" and expired["timings"]["session_rejected"] == 1
    assert a.vault.command({"vault": "load"})["reminder"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
@pytest.mark.parametrize("scenario", ["consent", "grant", "unavailable", "rotated", "denied"])
def test_recover_during_service_binding(monkeypatch, tmp_path, scenario):
    import requests
    query = a.parse(REMEMBER)
    payload = dict(version=a.PYICLOUD, data=dict(client_id="fixture", session_token="fake-old",
                   trust_token="fake-trust", account_country="CHN"), cookies=[
        dict(name="X-APPLE-WEBAUTH-TOKEN", value="fake-cookie", domain=".icloud.com.cn",
             domain_specified=True, path="/", expires=None)])
    a.vault.save_session(query.account, query.china, payload)
    endpoints = []

    def request(session, method, url, **kwargs):
        endpoint = url.rsplit("/", 1)[-1]
        endpoints.append(endpoint)
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        response._content = b'{"hsaTrustedBrowser":true,"dsInfo":{"dsid":"test"}}'
        if scenario == "denied" and endpoint == "validate":
            response.status_code = 403
        if endpoint == "requestWebAccessState":
            if scenario == "rotated":
                response.headers["X-Apple-Session-Token"] = "fixture-next"
                response._content = b'{"isICDRSDisabled":false}'
            elif scenario == "consent":
                response._content = b'{"isICDRSDisabled":true,"isDeviceConsentedForPCS":false}'
            elif endpoints.count(endpoint) == 1:
                response.status_code = 421
            else:
                response._content = b'{"isICDRSDisabled":false}'
        if endpoint == "accountLogin" and scenario == "unavailable":
            response.status_code = 503
        return response

    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(pyicloud.PyiCloudService, "get_webservice_url", lambda *_: "https://offline.invalid")
    service = MagicMock()
    service.lists.return_value = []
    if scenario == "rotated":
        service.lists.side_effect = TimeoutError()
    monkeypatch.setattr("pyicloud.base.RemindersService", lambda **_: service)
    result, = pipe(dict(RESTORE, timings=True))
    if scenario == "denied":
        assert endpoints == ["validate"]
        assert a.vault.load_session(query.account, True) == payload
        assert result["error"] == "access"
        return
    assert endpoints[:2] == ["validate", "requestWebAccessState"]
    if scenario == "rotated":
        assert result["error"] == "network"
        assert a.vault.load_session(query.account, True)["data"]["session_token"] == "fixture-next"
        return
    if scenario == "grant":
        assert result["status"] == "ok" and result["timings"]["session_renewed"] == 1
        assert endpoints[2:] == ["accountLogin", "requestWebAccessState"]
    elif scenario == "consent":
        assert result["error"] == "consent" and result["timings"]["session_consent"] == 1
        assert len(endpoints) == 2
    else:
        assert result["error"] == "network" and endpoints[2:] == ["accountLogin"]
    assert a.vault.load_session(query.account, True) == payload


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
@pytest.mark.parametrize("case", [
    "partial", "mismatch", "challenge", "negative", "no_pair", "renew_challenge", "renew_untrusted",
    "negative_challenge", "negative_no_pair", "negative_mismatch", "negative_renew_challenge",
    "negative_renew_untrusted", "negative_grant_denied", "negative_auth_type", "negative_authentication_type",
    "negative_no_identity", "negative_rate_limit", "negative_expired", "negative_challenge_after_exchange",
    "challenge_421", "challenge_450", "negative_challenge_409",
])
def test_untrusted_validate_requires_fresh_positive_trust(monkeypatch, case):
    import requests
    query = a.parse(REMEMBER)
    data = dict(client_id="fixture", session_token="old", account_country="CHN")
    if case not in ("no_pair", "negative_no_pair"):
        data["trust_token"] = "synthetic"
    payload = dict(version=a.PYICLOUD, data=data, cookies=[
        dict(name="X-APPLE-WEBAUTH-TOKEN", value="fake-cookie", domain=".icloud.com.cn",
             domain_specified=True, path="/", expires=None)])
    a.vault.save_session(query.account, query.china, payload)
    calls = []

    def transport(session, method, url, **kwargs):
        assert url.startswith("https://setup.icloud.com.cn/")
        endpoint = url.rsplit("/", 1)[-1]
        calls.append(endpoint)
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        body = {"dsInfo": {"dsid": "test", "hsaVersion": 2}}
        if endpoint == "validate":
            response.headers["X-Apple-Session-Token"] = "unconfirmed"
            response.headers["X-Apple-TwoSV-Trust-Token"] = "unconfirmed-trust"
            if case.startswith("negative"):
                body["hsaTrustedBrowser"] = False
                body["hsaChallengeRequired"] = False
            if case in ("challenge", "negative_challenge"):
                body["hsaChallengeRequired"] = True
            if case in ("challenge_421", "challenge_450", "negative_challenge_409"):
                response.status_code = int(case.split("_")[-1])
                body["authType"] = "hsa2"
            if case == "negative_auth_type":
                body["authType"] = "hsa2"
            if case == "negative_authentication_type":
                body["authenticationType"] = "hsa2"
            if case == "negative_no_identity":
                del body["dsInfo"]["dsid"]
        else:
            assert endpoint == "accountLogin" and kwargs["json"]["dsWebAuthToken"] == "old"
            assert kwargs["json"]["trustToken"] == "synthetic"
            body["hsaTrustedBrowser"] = not case.endswith("renew_untrusted")
            if case.endswith("mismatch"):
                body["dsInfo"]["dsid"] = "other"
            if case.endswith("renew_challenge"):
                response.status_code = 409
                body = {"authType": "hsa2"}
            if case == "negative_challenge_after_exchange":
                body["hsaChallengeRequired"] = True
            if case == "negative_rate_limit":
                response.status_code = 429
            if case == "negative_expired":
                response.status_code = 401
            response.headers["X-Apple-Session-Token"] = "confirmed"
        response._content = json.dumps(body).encode()
        return response

    monkeypatch.setattr(requests.Session, "request", transport)
    forbidden = MagicMock(side_effect=AssertionError("interactive authentication on restore"))
    for method in ("authenticate", "request_2fa_code", "trust_session", "validate_2fa_code"):
        monkeypatch.setattr(pyicloud.PyiCloudService, method, forbidden)
    monkeypatch.setattr(pyicloud.PyiCloudService, "_check_pcs_consent", lambda *_: {"isICDRSDisabled": False})
    monkeypatch.setattr(pyicloud.PyiCloudService, "get_webservice_url", lambda *_: "https://offline.invalid")
    service = MagicMock()
    service.lists.return_value = []
    if case == "negative_grant_denied":
        from pyicloud.services.reminders.exceptions import RemindersAuthError
        service.lists.side_effect = RemindersAuthError("fixture")
    monkeypatch.setattr("pyicloud.base.RemindersService", lambda **_: service)
    result, = pipe(dict(RESTORE, remember=False, timings=True))
    forbidden.assert_not_called()
    no_exchange = case in {"challenge", "no_pair", "negative_no_pair", "negative_challenge",
                           "negative_auth_type", "negative_authentication_type", "negative_no_identity",
                           "challenge_421", "challenge_450", "negative_challenge_409"}
    assert calls == (["validate"] if no_exchange else ["validate", "accountLogin"])
    assert result["timings"].get("session_exchange", 0) == int(not no_exchange)
    saved = a.vault.load_session(query.account, True)
    if case in {"partial", "negative", "negative_grant_denied"}:
        if case == "negative_grant_denied":
            assert result["error"] == "access"
        else:
            assert result["status"] == "ok"
        assert result["timings"]["session_renewed"] == 1
        if case == "negative":
            assert result["timings"]["session_browser_rejected"] == 1
        service.lists.assert_called_once()
        assert saved["data"]["session_token"] == "confirmed"
    else:
        assert result["error"] == ("limit" if case == "negative_rate_limit" else "auth")
        assert saved == payload
        assert not result["timings"].get("session_renewed")
        service.lists.assert_not_called()
