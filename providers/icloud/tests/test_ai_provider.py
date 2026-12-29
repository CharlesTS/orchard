"""Offline contract checks. Only synthetic prompts, URLs, secrets and DPAPI files."""

from io import BytesIO
import json
import sys
from unittest.mock import MagicMock

import pytest
import requests

import ai_provider as ai
import bridge
import vault


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="current-user DPAPI")
SECRET = "fixture-private-bearer-token"
SAVE = dict(ai="save", endpoint="https://fixture.invalid/v1", model="test-model", key=SECRET)
TEST = dict(SAVE, ai="test")
PLAN = dict(ai="plan", endpoint=SAVE["endpoint"], model=SAVE["model"], now="2026-12-27T17:30:00+08:00", zone="Asia/Shanghai",
            prompt="明天上午 9 点到 10 点读书")
EVENT = dict(title="读书", reminder=False, date="2026-12-28", time="09:00", end="10:00",
             notes="第一章\n第二章", priority=0, category="学习")
REMINDER = dict(EVENT, reminder=True, priority=5, end="", date="", time="")
EMPTY = dict(status="ok", configured=False, endpoint="", model="")


def error(code):
    return dict(status="error", error=code)


@pytest.fixture(autouse=True)
def directory(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    return tmp_path / "Orchard"


@pytest.fixture
def post(monkeypatch):
    send = MagicMock()
    monkeypatch.setattr(requests.Session, "post", send)
    return send


def reply(post, content="OK", status=200, *, message=None, reason="stop"):
    message = message or dict(content=content)
    raw = json.dumps(dict(choices=[dict(message=message, finish_reason=reason)])).encode()
    response = post.return_value.__enter__.return_value
    response.status_code = status
    response.iter_content.return_value = [raw[:8], raw[8:]]
    return response


def pipe(*commands):
    output = BytesIO()
    bridge.run(BytesIO(b"".join(json.dumps(q).encode() + b"\n" for q in commands)), output)
    assert SECRET.encode() not in output.getvalue()
    return list(map(json.loads, output.getvalue().splitlines()))


def test_encrypted_independent_settings_and_idempotent_clear(post, directory, capsys):
    assert pipe({"ai": "load"}) == [EMPTY]
    assert ai.command(PLAN) == error("config")
    assert ai.command(dict(TEST, key="")) == error("key")
    assert vault.command(dict(vault="save", account="example@fixture.invalid", china=True,
                              password="mock-only-test-code")) == {"status": "saved"}
    old = (directory / "icloud.dpapi").read_bytes()
    config = dict(status="ok", configured=True, model=SAVE["model"], endpoint=SAVE["endpoint"])
    assert pipe(SAVE, TEST) == [config]  # one private request per invocation
    assert pipe({"ai": "load"}) == [config]
    sealed = (directory / "ai.dpapi").read_bytes()
    assert all(SAVE[field].encode() not in sealed for field in ("endpoint", "model", "key"))
    assert ai.command(dict(SAVE, model="alternate", key="")) == dict(config, model="alternate")
    for _ in range(2):
        assert pipe({"ai": "clear"}) == [EMPTY]
        assert not (directory / "ai.dpapi").exists()
    assert (directory / "icloud.dpapi").read_bytes() == old
    assert capsys.readouterr() == ("", "")
    post.assert_not_called()


def test_corrupted_settings_fail_closed_then_can_be_cleared(post, directory):
    assert ai.command(SAVE)["configured"]
    (directory / "ai.dpapi").write_bytes(b"invalid")
    assert ai.command({"ai": "load"}) == ai.command(PLAN) == error("storage")
    assert ai.command({"ai": "clear"}) == EMPTY
    post.assert_not_called()


@pytest.mark.parametrize("url", [
    "", "http://fixture.invalid", "https://", "https://host:100000", "https://u:p@host",
    "https://user@host", "https://host?token=bad", "https://bad#secret",
    "https://good.invalid\\@bad.invalid", "https://bad.invalid\n/path",
])
def test_malformed_or_non_https_endpoint(post, url):
    assert ai.command(dict(TEST, endpoint=url)) == error("endpoint")
    post.assert_not_called()


@pytest.mark.parametrize("field,value,code", [
    ("key", "x\nAuthorization:test", "key"), ("model", " ", "config"),
    ("endpoint", "https://fixture.invalid/" + SECRET, "key"),
    ("model", SECRET, "key"), ("key", None, "config"),
])
def test_secret_never_in_public_fields(post, field, value, code):
    assert ai.command({**SAVE, field: value}) == error(code)
    post.assert_not_called()


def test_changed_destination_never_receives_an_open_planners_input(post):
    assert ai.command(SAVE)["configured"]
    for change in (dict(endpoint="https://other.invalid/v1"), dict(model="different")):
        assert ai.command(PLAN | change) == error("changed")
    post.assert_not_called()


def test_stored_key_never_replayed_to_another_url(post):
    assert ai.command(SAVE)["configured"]
    for url in ("https://other.invalid/v1", SAVE["endpoint"] + "/other"):
        assert ai.command(dict(TEST, endpoint=url, key="")) == error("key")
        assert ai.command(dict(SAVE, endpoint=url, key="")) == error("key")
    post.assert_not_called()
    reply(post)
    assert ai.command(dict(TEST, key="", model="alternate")) == {"status": "ok"}
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer " + SECRET
    assert ai.command({"ai": "load"})["model"] == SAVE["model"]


@pytest.mark.parametrize("endpoint", ["https://fixture.invalid/v1/",
                                      "https://fixture.invalid/v1/chat/completions"])
def test_temporary_connection_probe_not_saved(monkeypatch, endpoint):
    def send(session, url, **kwargs):
        assert not session.trust_env
        assert url == "https://fixture.invalid/v1/chat/completions"
        assert kwargs["verify"] is True and not kwargs["allow_redirects"]
        assert kwargs["timeout"] == (5, 10) and kwargs["stream"] is True
        assert kwargs["json"] == dict(model=TEST["model"], max_tokens=16,
                                      messages=[{"role": "user", "content": "Reply only OK."}])
        fake = MagicMock()
        reply(fake, message=dict(reasoning_content="thinking"), reason="length")
        return fake.return_value

    monkeypatch.setattr(requests.Session, "post", send)
    assert pipe(dict(TEST, endpoint=endpoint)) == [{"status": "ok"}]
    assert ai.command({"ai": "load"}) == EMPTY


@pytest.mark.parametrize("status,code", [(302, "failed"), (401, "auth"), (403, "auth"),
                                         (408, "timeout"), (429, "limit"), (500, "failed"),
                                         (504, "timeout")])
def test_never_redirect_or_return_status_body(post, status, code):
    response = reply(post, content=SECRET, status=status)
    assert pipe(TEST) == [error(code)]
    response.iter_content.assert_not_called()
    post.assert_called_once()


@pytest.mark.parametrize("exc,code", [(requests.ReadTimeout, "timeout"),
                                      (requests.ConnectTimeout, "timeout"),
                                      (requests.ConnectionError, "network"),
                                      (requests.exceptions.SSLError, "network")])
def test_no_retries_or_exception_details(post, exc, code, capsys):
    post.side_effect = exc(SECRET)
    assert pipe(TEST) == [error(code)]
    post.assert_called_once()
    assert capsys.readouterr() == ("", "")


def test_minimal_plan_uses_only_user_prompt_and_clock(post, directory):
    assert ai.command(SAVE)["configured"]
    (directory / "icloud.dpapi").write_bytes(b"forbidden")
    (directory / "orchard.sqlite3").write_bytes(b"forbidden")
    proposal = dict(items=[EVENT, REMINDER])
    reply(post, "```json\n" + json.dumps(proposal) + "\n```")
    assert pipe(PLAN) == [dict(status="ok", **proposal)]
    post.assert_called_once()
    payload = post.call_args.kwargs["json"]
    assert payload.keys() == {"model", "messages", "max_tokens"}
    assert SECRET not in json.dumps(payload) and "forbidden" not in json.dumps(payload)
    system, user = payload["messages"]
    assert PLAN["zone"] in system["content"] and "2026-12-27T17:30+08:00" in system["content"]
    assert user == {"role": "user", "content": PLAN["prompt"]}
    reply(post, json.dumps({"question": "请确认日期"}))
    assert pipe(PLAN) == [dict(status="ok", question="请确认日期")]


@pytest.mark.parametrize("extra", [
    {"prompt": ""}, {"prompt": "x" * 3001}, {"now": "2026-12-01"}, {"zone": "\ninvalid"},
    {"items": [EVENT]}, {"account": "fixture"}, {"password": "fake"}, {"key": SECRET},
])
def test_reject_extra_private_input_or_missing_context(post, extra):
    assert ai.command(SAVE)["configured"]
    assert ai.command(PLAN | extra) == error("config")
    post.assert_not_called()


@pytest.mark.parametrize("invalid", [
    [], {}, {"items": []}, {"items": [EVENT] * 7}, {"question": ""}, {"question": SECRET},
    {"items": [dict(EVENT, title=SECRET)]}, {"items": [dict(EVENT, date="2026-02-30")]},
    {"items": [dict(EVENT, time="25:00")]}, {"items": [dict(EVENT, end="08:00")]},
    {"items": [dict(EVENT, reminder=1)]}, {"items": [dict(EVENT, priority=True)]},
    {"items": [dict(EVENT, op="delete")]}, {"items": [dict(REMINDER, time="10:00")]},
    {"items": [dict(EVENT, date="")]}, {"items": [dict(REMINDER, end="12:00")]},
    {"items": [EVENT], "question": "ambiguous"}, {"items": [dict(EVENT, title="  ")]},
])
def test_invalid_model_result_discarded_atomically(post, invalid):
    assert ai.command(SAVE)["configured"]
    reply(post, json.dumps(invalid))
    assert pipe(PLAN) == [error("response")]


def test_invalid_envelope_tools_or_size(post):
    assert ai.command(SAVE)["configured"]
    for raw in (b"{}", b"not json", b"x" * (ai._MAX_RESPONSE + 1)):
        reply(post).iter_content.return_value = [raw]
        assert ai.command(PLAN) == error("response")
    reply(post, message=dict(tool_calls=[{}], content="OK"))
    assert ai.command(TEST) == error("response")
    reply(post, json.dumps(dict(items=[EVENT])), reason="length")
    assert ai.command(PLAN) == error("response")


def test_no_ambiguous_draft_or_escaped_secret_echo(post):
    assert ai.command(SAVE)["configured"]
    reply(post, '{"question":"A","question":"B"}')
    assert ai.command(PLAN) == error("response")
    reply(post, json.dumps({"question": SECRET}).replace("-", r"\u002d"))
    assert pipe(PLAN) == [error("response")]
