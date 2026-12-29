"""Offline tests. pytest-socket denies all network connections by default."""

from dataclasses import replace
from datetime import UTC, datetime
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from icalendar import Event
from pyicloud.services.reminders.models.domain import Reminder, RemindersList
from requests import Response
import pytest

import pyicloud
import adapters as a
import dav_reader
import bridge


REQUEST = {
    "kind": "calendar", "account": "offline@example.invalid",
    "password": "demo-only-test-fake", "china": False,
    "start": "2026-12-01", "end": "2027-01-01",
}


def query(zone="Asia/Shanghai"):
    return replace(a.parse(REQUEST), zone=ZoneInfo(zone))


def event(lines):
    return Event.from_ical("BEGIN:VEVENT\nSUMMARY:日程\n" + lines + "\nEND:VEVENT")


def days(body):
    return list(a.event_days(event(body), "工作", query()))


def test_all_day_exclusive_end_and_bounds():
    rows = days("DTSTART;VALUE=DATE:20261130\nDTEND;VALUE=DATE:20261203")
    assert [r["date"] for r in rows] == ["2026-12-01", "2026-12-02"]
    assert all(not r["time"] and not r["end"] for r in rows)
    assert not days("DTSTART;VALUE=DATE:20270101")
    assert len(days("DTSTART;VALUE=DATE:20261203")) == 1


def test_datetime_utc_cross_day_and_floating():
    rows = days("DTSTART:20261201T153000Z\nDURATION:PT120M")
    assert [(r["date"], r["time"], r["end"]) for r in rows] == [
        ("2026-12-01", "23:30", ""), ("2026-12-02", "00:00", "01:30")
    ]
    assert days("DTSTART:20261201T120000")[0]["time"] == "12:00"
    assert not days("DTSTART:20261201T120000\nSTATUS:CANCELLED")
    assert len(days("DTSTART:20261201T200000\nDTEND:20261202T000000")) == 1


def test_reminders_fields_and_all_day_in_negative_zone():
    task = Reminder(id="r1", list_id="l1", title="待办", completed=True)
    assert a.reminder_item(task, "生活", query()) == {
        "title": "待办", "done": True, "list": "生活", "date": "", "time": "", "end": "",
    }
    task.due_date = datetime(2026, 12, 1, tzinfo=UTC)
    assert a.reminder_item(task, "生活", query())["time"] == "08:00"
    assert a.reminder_item(task, "生活", query("America/New_York")) is None
    task.all_day = True
    row = a.reminder_item(task, "生活", query("America/New_York"))
    assert row["date"] == "2026-12-01" and not row["time"]
    task.deleted = True
    assert a.reminder_item(task, "生活", query()) is None


def test_dav_discovery_and_search(monkeypatch):
    client = MagicMock()
    source = MagicMock()
    client.principal().calendars.return_value = [source]
    source.get_supported_components.return_value = ["VEVENT"]
    source.get_display_name.return_value = "工作"
    source.search.return_value = [
        SimpleNamespace(icalendar_component=event("DTSTART;VALUE=DATE:20261224"))
    ]
    reader = MagicMock()
    reader.return_value.__enter__.return_value = client
    monkeypatch.setattr(dav_reader, "CalendarReader", reader)
    result = a.read(dict(REQUEST, china=True), lambda: pytest.fail("No 2FA for CalDAV"))
    assert result["items"][0]["list"] == "工作"
    assert reader.call_args.kwargs["url"] == "https://caldav.icloud.com.cn"
    assert source.search.call_args.kwargs["expand"]
    assert client.session.trust_env is False


def test_dav_destination_filter_and_read_only():
    host = "https://caldav.icloud.com"
    with dav_reader.CalendarReader(url=host, enable_rfc6764=False) as reader:
        reader._prepare_request("https://p12-caldav.icloud.com/", "REPORT", "", None)
        for url in ("https://other.invalid/", "http://caldav.icloud.com/", host + ":8080"):
            with pytest.raises(a.Unsupported):
                reader._prepare_request(url, "PROPFIND", "", None)
        with pytest.raises(a.Unsupported):
            reader._prepare_request(host, "PUT", "", None)


def test_memory_only_session_with_real_pyicloud_class(tmp_path, monkeypatch):
    api = pyicloud.PyiCloudService(REQUEST["account"], "fake", cookie_directory=str(tmp_path),
                            authenticate=False, china_mainland=True)
    response = Response()
    response._content = b"{}"
    response.status_code = 200
    response.headers["X-Apple-Session-Token"] = "fake"
    with api.session:
        a.memory_only(api)
        monkeypatch.setattr(api.session, "send", lambda *_args, **_kwargs: response)
        api.session.get("https://example.invalid/")
        assert api.is_china_mainland and api.session.verify and not api.session.trust_env
        assert not list(tmp_path.iterdir())


def test_unreviewed_version_does_not_start_login(monkeypatch):
    monkeypatch.setattr(a, "version", lambda _: "unreviewed")
    ctor = MagicMock()
    monkeypatch.setattr(pyicloud, "PyiCloudService", ctor)
    result = a.read(dict(REQUEST, kind="reminder", password="fake"), lambda: "")
    assert result == {"status": "error", "error": "unsupported"}
    ctor.assert_not_called()


@pytest.mark.parametrize(("status", "code"), [(421, "auth"), (429, "limit"), (500, "failed")])
def test_session_error_mapping(monkeypatch, status, code):
    def fail(*_):
        raise pyicloud.exceptions.PyiCloudAPIResponseException("private", status)

    monkeypatch.setattr(a, "reminders", fail)
    result = a.read(dict(REQUEST, kind="reminder", password="fake"), lambda: "")
    assert result == {"status": "error", "error": code}


def test_reminder_handshake_and_scope(monkeypatch):
    api = MagicMock()
    api.requires_2fa = True
    api.requires_2sa = False
    api.validate_2fa_code.side_effect = lambda code: setattr(api, "requires_2fa", False) or code == "123456"
    group = RemindersList(id="l1", title="清单")
    api.reminders.lists.return_value = [group]
    task = Reminder(id="r1", list_id="l1", title="提醒")
    api.reminders.list_reminders.return_value.reminders = [task]
    ctor = MagicMock(return_value=api)
    monkeypatch.setattr(pyicloud, "PyiCloudService", ctor)
    request = dict(REQUEST, kind="reminder", password="fake")
    first = json.dumps(request).encode() + b"\n"
    target = BytesIO()
    bridge.run(BytesIO(first + b'{"code":"123456"}\n'), target)
    challenge, result = map(json.loads, target.getvalue().splitlines())
    assert challenge == {"status": "2fa"}
    assert result["items"][0]["title"] == "提醒"
    assert api.reminders.list_reminders.call_args.kwargs["list_id"] == group
    assert api.reminders.list_reminders.call_args.kwargs["download_assets"] is False
    assert not ctor.call_args.kwargs["authenticate"]
    assert not Path(ctor.call_args.kwargs["cookie_directory"]).exists()
    api.requires_2fa = True
    assert a.read(request, lambda: "000000") == {"status": "error", "error": "auth"}


def test_limit_rejects_incomplete_set(monkeypatch):
    monkeypatch.setattr(a, "MAX_ITEMS", 1)
    monkeypatch.setattr(a, "calendar", lambda _: [{"title": "one"}, {"title": "two"}])
    assert a.read(REQUEST, lambda: "") == {"status": "error", "error": "limit"}


@pytest.mark.parametrize(("change", "code"), [
    ({"password": "not-an-app-password"}, "auth"),
    ({"kind": "write"}, "unsupported"),
    ({"china": "yes"}, "unsupported"),
    ({"end": "2027-03-01"}, "limit"),
    ({"start": "2027-01-01"}, "limit"),
])
def test_invalid_request(change, code):
    assert a.read(dict(REQUEST, **change), lambda: "") == {"status": "error", "error": code}


@pytest.mark.parametrize(("exc", "code"), [
    (TimeoutError, "network"), (a.AuthenticationError, "auth"), (ValueError, "failed"),
])
def test_no_partial_results_or_exception_content(monkeypatch, exc, code):
    def fail(query):
        yield {"title": "private"}
        raise exc(query.password)

    monkeypatch.setattr(a, "calendar", fail)
    target = BytesIO()
    bridge.run(BytesIO(json.dumps(REQUEST).encode() + b"\n"), target)
    assert json.loads(target.getvalue()) == {"status": "error", "error": code}


def test_response_limit(monkeypatch):
    monkeypatch.setattr(bridge, "MAX_REPLY", 64)
    target = BytesIO()
    bridge.send(target, {"value": "超" * 30})
    assert json.loads(target.getvalue()) == {"status": "error", "error": "limit"}


def test_standalone_procedure_offline():
    result = subprocess.run(
        [sys.executable, "-B", bridge.__file__], input=b"{}\n",
        capture_output=True, timeout=45, check=True,
    )
    assert result.stderr == b""
    assert json.loads(result.stdout) == {"status": "error", "error": "unsupported"}
def test_calendar_process_does_not_load_reminder_stack():
    subprocess.run([sys.executable, "-B", "-c",
                    "import sys, calendar_sync; assert 'pyicloud' not in sys.modules"],
                   cwd=Path(a.__file__).parent, timeout=30, check=True)


def test_workspace_prefetch_and_edit_protocol(monkeypatch):
    import calendar_sync
    change = dict(op="edit", target="scope", id="object", version="etag",
                  title="会议", date="2027-02-12", time="09:00", end="10:00",
                  notes="一\n二", priority="")
    request = dict(REQUEST, end="2027-03-12", workspace=True, sync=True, confirmed=True,
                   change=change)
    sync = MagicMock(return_value={"status": "ok"})
    monkeypatch.setattr(calendar_sync, "sync", sync)
    assert a.read(request, None) == {"status": "ok"}
    assert sync.call_args.args == (a.parse(request), change)
    for bad in (dict(request, workspace=False), dict(request, confirmed=False),
                dict(request, end="2027-04-01"), dict(request, change=dict(change, priority=0)),
                dict(request, change={k:v for k,v in change.items() if k not in ("priority","notes")})):
        assert a.read(bad, None)["status"] == "error"
    assert sync.call_count == 1
