"""Offline-only test shim copied into a disposable release tree. Never package it."""
from io import BytesIO
from datetime import date, timedelta
import json
import os
from pathlib import Path
import sys
from unittest.mock import MagicMock

root = Path(os.environ["LOCALAPPDATA"])
assert root.is_absolute() and (root / ".orchard-qa").is_file()
mode = os.environ["ORCHARD_RESTART_CASE"]


def no_network(event, args):
    if event.startswith("socket."):
        raise OSError("offline QA")


sys.addaudithook(no_network)
import pyicloud
import requests
import adapters
import qa_bridge
import vault

account = "fixture@example.invalid"
calls = []


def transport(session, method, url, **kwargs):
    endpoint = url.rsplit("/", 1)[-1]
    assert endpoint in ({"securitycode", "trust", "accountLogin"} if mode == "seed"
                        else {"validate", "accountLogin"})
    assert method.lower() == ("get" if endpoint == "trust" else "post")
    assert session.verify and not session.trust_env
    calls.append(endpoint)
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/json"
    response._content = b'{"hsaTrustedBrowser":true,"dsInfo":{"dsid":"test"}}'
    if mode == "seed":
        if endpoint == "securitycode":
            response.headers["X-Apple-Session-Token"] = "synthetic-start"
            response.headers["X-Apple-ID-Account-Country"] = "CHN"
        elif endpoint == "trust":
            response.headers["X-Apple-TwoSV-Trust-Token"] = "synthetic-trust"
        else:
            assert kwargs["json"]["trustToken"] == "synthetic-trust"
            session.cookies.set("X-APPLE-WEBAUTH-TOKEN", "expired", domain=".icloud.com.cn")
    elif mode == "renew":
        if endpoint == "validate":
            response.status_code = 450
            response.headers["X-Apple-Session-Token"] = "synthetic-rejected"
            return response
        assert endpoint == "accountLogin" and kwargs["json"]["dsWebAuthToken"] == "synthetic-start"
        session.cookies.set("X-APPLE-WEBAUTH-TOKEN", "synthetic-new", domain=".icloud.com.cn")
        response.headers["X-Apple-Session-Token"] = "synthetic-rotated"
        response.headers["X-Apple-TwoSV-Trust-Token"] = "synthetic-trusted"
    elif mode == "after_rotation":
        assert endpoint == "validate"
        assert session.data["session_token"] == "synthetic-next"
        assert session.data["trust_token"] == "synthetic-next-trust"
        assert session.cookies.get("X-APPLE-WEBAUTH-TOKEN") == "synthetic-next-cookie"
    else:
        assert session.data["session_token"] == "synthetic-rotated"
        assert session.cookies.get("X-APPLE-WEBAUTH-TOKEN") == "synthetic-new"
        if mode == "offline":
            response.status_code = 503
        elif mode == "expired":
            response.status_code = 421 if endpoint == "validate" else 401
        elif mode in ("partial", "challenge", "untrusted", "refused") and endpoint == "validate":
            body = dict(dsInfo=dict(dsid="test", hsaVersion=2), hsaChallengeRequired=mode == "challenge")
            if mode != "partial":
                body["hsaTrustedBrowser"] = False
            response._content = json.dumps(body).encode()
            response.headers["X-Apple-Session-Token"] = "synthetic-unconfirmed"
        elif mode in ("partial", "untrusted", "refused"):
            assert endpoint == "accountLogin"
            assert kwargs["json"]["dsWebAuthToken"] == "synthetic-rotated"
            assert kwargs["json"]["trustToken"] == "synthetic-trusted"
            if mode == "refused":
                response._content = b'{"hsaTrustedBrowser":false,"dsInfo":{"dsid":"test"}}'
                response.headers["X-Apple-Session-Token"] = "synthetic-rejected"
            elif mode == "untrusted":
                response.headers["X-Apple-Session-Token"] = "synthetic-next"
                response.headers["X-Apple-TwoSV-Trust-Token"] = "synthetic-next-trust"
                session.cookies.set("X-APPLE-WEBAUTH-TOKEN", "synthetic-next-cookie", domain=".icloud.com.cn")
        else:
            assert endpoint == "validate"
    return response


def forbidden(*args, **kwargs):
    (root / "forbidden").touch()
    raise AssertionError("interactive login attempted")


requests.Session.request = transport
pyicloud.PyiCloudService.authenticate = forbidden
pyicloud.PyiCloudService.request_2fa_code = forbidden
pyicloud.PyiCloudService._check_pcs_consent = lambda *_: {"isICDRSDisabled": False}
pyicloud.PyiCloudService.get_webservice_url = lambda *_: "https://offline.invalid"
service = MagicMock()
service.lists.return_value = []
if mode == "after_rotation":
    # The final independently launched EXE must receive an editable row, not
    # just a successful login with an empty response. No real network or data.
    from pyicloud.common.cloudkit import CKRecord
    from pyicloud.services.reminders._protocol import _encode_crdt_document
    from pyicloud.services.reminders.service import RemindersService
    mapper = RemindersService("https://offline.invalid", requests.Session(), {})._mapper
    group = CKRecord.model_validate(dict(
        recordName="List/qa", recordType="List", recordChangeTag="list-v1",
        fields=dict(Name=dict(type="STRING", value="QA"),
                    SortingStyle=dict(type="STRING", value="manual"),
                    ReminderIDsAsset=dict(type="ASSETID", value=dict(downloadedData="WyJwaG9uZSJd")))))
    task = CKRecord.model_validate(dict(
        recordName="Reminder/phone", recordType="Reminder", recordChangeTag="task-v1",
        fields=dict(List=dict(type="REFERENCE", value=dict(recordName="List/qa", action="VALIDATE")),
                    TitleDocument=dict(type="STRING", value=_encode_crdt_document("QA")),
                    UrgentPresentationAlarmsChecksum=dict(type="STRING", value="mock-checksum"),
                    Priority=dict(type="INT64", value=0), Completed=dict(type="INT64", value=0))))
    service.lists.return_value = [mapper.record_to_list(group)]
    service._raw.lookup.return_value.records = [group]
    service._raw.current_sync_token.return_value = None
    service.list_reminders.return_value.reminders = [mapper.record_to_reminder(task)]
pyicloud.base.RemindersService = lambda **_: service
if mode == "seed":
    # Only initial password negotiation is stubbed. The pinned verification,
    # trust, accountLogin, read, allowlist and DPAPI save run in the bridge.
    def synthetic_challenge(api):
        api._requires_mfa = True
        api._two_factor_code_requested = True
        api._two_factor_delivery_method = "trusted_device"

    pyicloud.PyiCloudService.authenticate = synthetic_challenge
    start = date.today()
    login = dict(kind="reminder", account=account, password="fixture-only", china=True,
                 persistent=True, sync=True, workspace=True, remember=True, timings=True,
                 start=start.isoformat(), end=(start + timedelta(days=7)).isoformat())
    out = BytesIO()
    qa_bridge.run(BytesIO((json.dumps(login) + '\n{"code":"123456"}\n').encode()), out)
    prompt, result = map(json.loads, out.getvalue().splitlines())
    assert prompt["status"] == "2fa" and result["status"] == "ok" and result["saved"]
    assert calls == ["securitycode", "trust", "accountLogin"]
    assert set(vault.load_session(account, True)["data"]) == {
        "client_id", "session_token", "account_country", "trust_token"}
    sys.exit(0)

receive = qa_bridge.receive
send = qa_bridge.send


def read(pipe):
    req = receive(pipe)
    assert req["kind"] == "reminder" and req["account"] == account and req["china"] is True
    assert not req["password"] and not req["change"] and req["resume"] is True
    return req


def report(pipe, reply):
    # The UI may dispose of a failed worker immediately after receiving the reply.
    code = reply.get("error", reply["status"])
    assert code in {"ok", "network", "auth", "limit", "failed", "vault", "unsupported"}
    assert vault.load_session(account, True)
    if mode == "after_rotation":
        source, = reply["sources"]
        row, = reply["items"]
        assert source["restriction"] == "order" and not reply.get("targets")
        assert row["urgent"] == 2 and "restriction" not in row
        assert row["ref"] == dict(id="Reminder/phone", version="task-v1", target=source["edit_target"])
    tmp = root / "out.tmp"
    tmp.write_text(json.dumps([code, calls]), "ascii")
    tmp.replace(root / (mode + ".json"))
    send(pipe, reply)


qa_bridge.receive = read
qa_bridge.send = report
out = sys.stdout.buffer
with open(os.devnull, "w") as sink:
    sys.stderr = sys.stdout = sink
    qa_bridge.run(sys.stdin.buffer, out)
