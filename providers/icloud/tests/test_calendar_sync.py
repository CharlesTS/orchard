"""Exercise discovery and HTTP requests with all transports disabled by pytest-socket."""

from dataclasses import replace
import json
from datetime import date, datetime, UTC
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from caldav.elements import dav
from icalendar import Calendar
import pytest
from requests import Response, Timeout

import adapters as a
import dav_reader
import calendar_sync as c


HOST = "https://p12-caldav.icloud.com"
URL = HOST + "/123/calendars/Work/"
QUERY = a.Query("calendar", "offline@example.invalid", "demo-only-test-fake", False,
                date(2026, 12, 1), date(2027, 1, 1), ZoneInfo("Asia/Shanghai"))


class Server:
    """In-memory calendar. Real iCalendar parsing, no account or sockets."""

    def __init__(self):
        self.docs = {}
        self.requests = []
        self.searches = 0
        self.etag = '"one"'
        self.props = {
            dav.Owner.tag: "/123/principal/",
            dav.ResourceType.tag: ["{DAV:}collection", "{urn:ietf:params:xml:ns:caldav}calendar"],
            dav.CurrentUserPrivilegeSet.tag: ["{DAV:}write"],
        }
        self.source = SimpleNamespace(
            url=URL, get_display_name=lambda: c.NAME,
            get_properties=lambda _: self.props,
            get_supported_components=lambda: ["VEVENT"],
            search=self.search,
        )
        self.sources = [self.source]
        self.principal = SimpleNamespace(
            url="https://caldav.icloud.com/123/principal/",
            calendars=lambda: self.sources,
        )
        self.fail = None

    def search(self, **kwargs):
        self.searches += 1
        assert kwargs["expand"] and not kwargs["split_expanded"]
        return [
            SimpleNamespace(icalendar_instance=Calendar.from_ical(data),
                            props={dav.GetEtag.tag: self.etag}, url=url)
            for url, data in self.docs.items()
        ]

    def send(self, request, **kwargs):
        assert kwargs["allow_redirects"] is False
        assert kwargs["verify"] and kwargs["timeout"] == 15
        self.requests.append(request)
        response = Response()
        response.status_code = 200
        if self.fail:
            return self.fail(request)
        if request.method == "PUT":
            self.docs[request.url] = request.body
            self.etag = f'"v{len(self.requests)}"'
            response.status_code = 204
        elif request.method == "DELETE":
            del self.docs[request.url]
            response.status_code = 204
        else:
            assert request.method == "GET"
            response.status_code = 200 if request.url in self.docs else 404
            response._content = self.docs.get(request.url, b"")
            response.headers["ETag"] = self.etag
        return response

    def create(self, **kw):
        target = c.sync(QUERY, None)["target"]
        change = dict(op="create", id="", version="", target=target, title="线下测试",
                      date="2026-12-12", time="", end="")
        return c.sync(QUERY, change | kw)


@pytest.fixture
def server(monkeypatch):
    state = Server()
    monkeypatch.setattr(dav_reader.CalendarReader, "principal", lambda _: state.principal)
    monkeypatch.setattr(c.requests.Session, "send", state.send)
    return state


def test_create_edit_delete_and_preserve_metadata(server):
    result = server.create()
    assert result["verified"] and result["status"] == "ok"
    item, = result["items"]
    assert item["date"] == "2026-12-12" and item["time"] == ""
    uid = item["ref"]["id"]
    url = URL + uid + ".ics"
    assert server.requests[0].url == url
    assert server.requests[0].headers["If-None-Match"] == "*"
    assert [r.method for r in server.requests] == ["PUT", "GET"]

    cal = Calendar.from_ical(server.docs[url])
    event = cal.subcomponents[0]
    event.add("description", "保留此备注")
    event.add("X-KEEP", "retained")
    event["SUMMARY"].params["LANGUAGE"] = "zh"
    server.docs[url] = cal.to_ical()
    change = dict(op="rename", title="修改", target=result["target"], **item["ref"])
    renamed = c.sync(QUERY, change)
    assert renamed["verified"]
    assert [r.method for r in server.requests[-3:]] == ["GET", "PUT", "GET"]
    assert all(r.headers["If-Match"] == change["version"] for r in server.requests[-3:-1])
    event = Calendar.from_ical(server.docs[url]).subcomponents[0]
    assert event["SUMMARY"] == "修改" and event["SUMMARY"].params["LANGUAGE"] == "zh"
    assert event["DESCRIPTION"] == "保留此备注" and event["X-KEEP"] == "retained"
    assert c.sync(QUERY, change)["error"] == "conflict"
    delete = dict(op="delete", target=result["target"], **renamed["items"][0]["ref"])
    deleted = c.sync(QUERY, delete)
    assert deleted["verified"] and not deleted["items"]
    assert [r.method for r in server.requests[-3:]] == ["GET", "DELETE", "GET"]
    assert server.requests[-2].headers["If-Match"] == delete["version"]


def test_timed_creation_converts_to_utc(server):
    result = server.create(time="01:30", end="02:30")
    item, = result["items"]
    assert item["time"] == "01:30" and item["end"] == "02:30"
    event = Calendar.from_ical(next(iter(server.docs.values()))).subcomponents[0]
    assert event.start == datetime(2026, 12, 11, 17, 30, tzinfo=UTC)


@pytest.mark.parametrize(("mode", "reason"), [
    ("missing", "missing"), ("duplicate", "duplicate"), ("owner", "shared"),
    ("shared", "shared"), ("denied", "permissions"), ("no_owner", "permissions"),
])
def test_discovery_blocks_unsafe_write_targets(server, mode, reason):
    if mode == "missing":
        server.sources.clear()
    if mode == "duplicate":
        server.sources.append(server.source)
    if mode == "owner":
        server.props[dav.Owner.tag] = "/999/principal/"
    if mode == "shared":
        server.props[dav.ResourceType.tag].append("{http://calendarserver.org/ns/}shared-owner")
    if mode == "denied":
        server.props[dav.CurrentUserPrivilegeSet.tag] = ["{DAV:}read"]
    if mode == "no_owner":
        del server.props[dav.Owner.tag]
    result = c.sync(QUERY, None)
    assert result["target"] == "" and result["blocked"] == reason
    assert server.create()["error"] == "unsupported"
    assert not server.requests


def test_target_is_account_scoped(server):
    other = replace(QUERY, account="other@example.invalid")
    assert server.create(target=c.sync(other, None)["target"])["error"] == "conflict"
    assert not server.requests


def test_visually_duplicate_names_and_missing_optional_privilege_set(server):
    del server.props[dav.CurrentUserPrivilegeSet.tag]
    assert c.sync(QUERY, None)["target"]
    second = SimpleNamespace(**vars(server.source))
    second.get_display_name = lambda: "  Orchard  测试日历 "
    server.sources.append(second)
    assert c.sync(QUERY, None)["blocked"] == "duplicate"
    assert server.create()["error"] == "unsupported"
    assert not server.requests


@pytest.mark.parametrize("day", [date(2026, 3, 8), date(2026, 11, 1)])
def test_dst_gap_or_fold_rejected(day):
    clock = "02:30" if day.month == 3 else "01:30"
    with pytest.raises(a.Unsupported):
        c._instant(day, clock, ZoneInfo("America/New_York"))


@pytest.mark.parametrize("invalid", [
    {"date": "2027-01-01"}, {"time": "16:00", "end": "15:00"},
    {"title": "\n"}, {"title": "X\r\nATTENDEE:x"}, {"id": "../foo"},
    {"op": "delete", "id": "Orchard-" + "a" * 32, "version": 'W/"weak"'},
])
def test_rejected_before_http(server, invalid):
    assert server.create(**invalid)["error"] == "unsupported"
    assert not server.requests


@pytest.mark.parametrize("field,value", [
    ("RRULE", {"freq": "DAILY"}), ("ATTENDEE", "mailto:other@example.invalid"),
    ("ORGANIZER", "mailto:other@example.invalid"), ("RECURRENCE-ID", date(2026, 12, 12)),
])
def test_complex_event_is_read_only_even_with_stale_gui_ref(server, field, value):
    result = server.create()
    url, = server.docs
    cal = Calendar.from_ical(server.docs[url])
    cal.subcomponents[0].add(field, value)
    server.docs[url] = cal.to_ical()
    assert "ref" not in c.sync(QUERY, None)["items"][0]
    change = dict(op="delete", target=result["target"], **result["items"][0]["ref"])
    assert c.sync(QUERY, change)["error"] == "unsupported"
    assert server.requests[-1].method == "GET"


@pytest.mark.parametrize("code,error", [(412, "conflict"), (307, "unknown"), (503, "unknown")])
def test_no_retry_or_redirect(server, code, error):
    def fail(_):
        response = Response()
        response.status_code = code
        response.headers["Location"] = "https://example.invalid/"
        return response

    server.fail = fail
    assert server.create()["error"] == error
    assert len(server.requests) == 1


@pytest.mark.parametrize("stage", ["write", "verify", "refresh"])
def test_no_retry_after_ambiguous_failure(server, stage):
    def fail(request):
        if stage == "write" or request.method == "GET":
            raise Timeout
        return SimpleNamespace(status_code=204)

    if stage == "refresh":
        server.source.search = lambda **_: []
    else:
        server.fail = fail
    assert server.create() == {"status": "error", "error": "unknown"}
    assert sum(r.method == "PUT" for r in server.requests) == 1


def test_refuse_untrusted_discovered_url(server):
    server.source.url = "https://example.invalid/123/calendars/Work/"
    with pytest.raises(a.Unsupported):
        server.create()
    assert not server.requests


@pytest.mark.parametrize("metadata", ["normal", "timeout", "denied"])
def test_real_caldav_propfind_and_report(monkeypatch, metadata):
    """Replace HTTP only. Let caldav 3.7 parse DAV responses and expand VEVENTs."""
    from caldav.lib.http_sync import requests as dav_http

    uid = "Orchard-" + "a" * 32
    event = c._new(QUERY, {"title": "测试", "date": "2026-12-09", "time": "", "end": ""}, uid)
    report = event.to_ical().decode()
    recurring = report.replace(uid, "other").replace(
        "END:VEVENT", "RRULE:FREQ=DAILY;COUNT=3\r\nEND:VEVENT"
    )
    requests = []

    def entry(href, props):
        return (f"<response><href>{href}</href><propstat><prop>{props}</prop>"
                "<status>HTTP/1.1 200 OK</status></propstat></response>")

    def transport(_, method, url, data, **kwargs):
        requests.append(method)
        assert not kwargs["allow_redirects"]
        root = "/123/calendars/Work/"
        kind = "<resourcetype><collection/><C:calendar/></resourcetype>"
        if method == "REPORT":
            assert b"getetag" in data
            entries = entry(root + uid + ".ics", f'<getetag>"v1"</getetag>'
                            f"<C:calendar-data>{report}</C:calendar-data>")
            entries += entry(root + "other.ics", f"<C:calendar-data>{recurring}</C:calendar-data>")
        elif b"current-user-principal" in data:
            entries = entry("/", "<current-user-principal><href>/123/principal/</href>"
                                 "</current-user-principal>")
        elif b"calendar-home-set" in data:
            entries = entry("/123/principal/", f"<C:calendar-home-set><href>{HOST}/123/calendars/"
                                               "</href></C:calendar-home-set>")
        elif b"current-user-privilege-set" in data:
            if metadata == "timeout":
                raise Timeout
            right = "read" if metadata == "denied" else "write"
            entries = entry(root, kind + '<C:supported-calendar-component-set><C:comp name="VEVENT"/>'
                            '</C:supported-calendar-component-set>'
                            "<owner><href>/123/principal/</href></owner>"
                            f"<current-user-privilege-set><privilege><{right}/></privilege>"
                            "</current-user-privilege-set>")
        elif kwargs["headers"].get("Depth") == "1":
            entries = entry(root, kind + f"<displayname>{c.NAME}</displayname>")
        else:
            entries = entry(root, '<C:supported-calendar-component-set><C:comp name="VEVENT"/>'
                            '</C:supported-calendar-component-set>')
        response = Response()
        response.status_code = 207
        response.headers["Content-Type"] = "application/xml"
        response._content = (
            '<multistatus xmlns="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
            + entries + "</multistatus>"
        ).encode()
        return response

    monkeypatch.setattr(dav_http.Session, "request", transport)
    result = c.sync(QUERY, None)
    assert len(result["items"]) == 4
    references = [row["ref"] for row in result["items"] if "ref" in row]
    if metadata == "normal":
        assert result["target"]
        assert references == [{"id": uid, "version": '"v1"'}]
    else:
        assert result["blocked"] == "permissions"
        assert not result["target"] and not references

    original = requests.count("PROPFIND")
    requests.clear()
    workspace = c.sync(replace(QUERY, workspace=True), None)
    assert len(workspace["items"]) == 4
    assert not workspace["target"]
    if metadata == "normal":
        assert requests.count("PROPFIND") == original - 1
        target, = workspace["targets"]
        ref, = [row["ref"] for row in workspace["items"] if "ref" in row]
        assert ref["target"] == target["id"] and ref["version"] == '"v1"'
    else:
        assert not workspace["targets"]


WORKSPACE = replace(QUERY, workspace=True)
PHONE = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Phone//Calendar//EN
BEGIN:VEVENT
UID:calendar-event@example.invalid
DTSTAMP:20261207T110000Z
DTSTART;TZID=Asia/Shanghai:20261208T110000
DTEND;TZID=Asia/Shanghai:20261208T120000
SUMMARY;LANGUAGE=zh:读书会
DESCRIPTION:会议室门口
X-APPLE-TRAVEL-ADVISORY-BEHAVIOR:AUTOMATIC
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:开始
TRIGGER:-PT15M
END:VALARM
END:VEVENT
END:VCALENDAR
""".encode()


def test_phone_item_filename_not_equal_to_uid_and_revalidated_on_each_write(server):
    server.source.get_display_name = lambda: "个人"
    url = URL + "ABCDEF.ics"
    server.docs[url] = PHONE
    assert not c.sync(QUERY, None)["target"]
    snapshot = c.sync(WORKSPACE, None)
    item, = snapshot["items"]
    assert item["list"] == "个人" and item["time"] == "11:00"
    assert item["ref"]["target"] == snapshot["targets"][0]["id"]
    rename = dict(op="rename", title="线下读书会", **item["ref"])
    renamed = c.sync(WORKSPACE, rename)
    assert renamed["verified"]
    assert all(r.url == url for r in server.requests)
    doc = Calendar.from_ical(server.docs[url])
    updated = doc.walk("VEVENT")[0]
    assert updated["UID"] == "calendar-event@example.invalid"
    assert updated["SUMMARY"] == "线下读书会"
    assert updated["SUMMARY"].params["LANGUAGE"] == "zh"
    assert updated["DESCRIPTION"] == "会议室门口"
    assert updated["DTSTART"].params["TZID"] == "Asia/Shanghai"
    assert updated["X-APPLE-TRAVEL-ADVISORY-BEHAVIOR"] == "AUTOMATIC"
    assert updated.walk("VALARM")[0]["ACTION"] == "DISPLAY"
    assert [line for line in server.docs[url].splitlines() if not line.startswith(b"SUMMARY")] == [
        line for line in PHONE.splitlines() if not line.startswith(b"SUMMARY")
    ]
    assert c.sync(WORKSPACE, rename)["error"] == "conflict"
    delete = dict(op="delete", **renamed["items"][0]["ref"])
    assert c.sync(WORKSPACE, delete)["verified"]
    assert not server.docs


def test_workspace_shared_permissions_and_duplicate_names(server):
    second = Server()
    second.source.url = HOST + "/123/calendars/Other/"
    second.props[dav.Owner.tag] = "/456/principal/"
    second.props[dav.ResourceType.tag].append("{http://calendarserver.org/ns/}shared")
    server.sources.append(second.source)
    server.docs[URL + "personal.ics"] = PHONE
    second.docs[second.source.url + "shared.ics"] = PHONE
    snapshot = c.sync(WORKSPACE, None)
    assert len(snapshot["targets"]) == 2
    ids = {t["id"]: t["name"] for t in snapshot["targets"]}
    assert len(set(ids.values())) == len(ids) == 2
    personal, shared = snapshot["items"]
    assert ids[personal["ref"]["target"]] == personal["list"]
    assert ids[shared["ref"]["target"]] == shared["list"]
    server.sources.reverse()
    assert {t["id"]: t["name"] for t in c.sync(WORKSPACE, None)["targets"]} == ids
    forged = dict(op="delete", **personal["ref"])
    forged["target"] = shared["ref"]["target"]
    assert c.sync(WORKSPACE, forged)["error"] == "conflict"
    del second.props[dav.CurrentUserPrivilegeSet.tag]
    denied = c.sync(WORKSPACE, None)
    assert len(denied["targets"]) == 1 and len(denied["items"]) == 2
    assert "ref" not in next(row for row in denied["items"] if row["list"] == shared["list"])
    assert c.sync(WORKSPACE, dict(op="delete", **shared["ref"]))["error"] == "conflict"
    assert not server.requests


def test_workspace_sources_include_empty_readonly_and_shared_calendars(server, session):
    others = [Server() for _ in range(3)]
    for i, other in enumerate(others):
        other.source.url = HOST + f"/123/calendars/Other{i}/"
        server.sources.append(other.source)
    everyone = [server, *others]
    for source, color in zip(everyone, ["#aa33Ffff", "#112233", "#aa0", "invalid"]):
        source.props[c.ical.CalendarColor.tag] = color
        source.props[c.CTag.tag] = "v1"
    others[0].props[dav.Owner.tag] = "/456/principal/"
    others[1].props[dav.ResourceType.tag].append("{http://calendarserver.org/ns/}shared-owner")
    others[1].props[dav.CurrentUserPrivilegeSet.tag] = ["{DAV:}read"]
    others[1].docs[others[1].source.url + "event.ics"] = PHONE
    del others[2].props[dav.CurrentUserPrivilegeSet.tag]

    result = session.sync(WORKSPACE)
    sources = result["sources"]
    assert len({s["id"] for s in sources}) == len({s["name"] for s in sources}) == 4
    assert [s["writable"] for s in sources] == [True, True, False, False]
    assert [s["shared"] for s in sources] == [False, True, True, False]
    assert [s["color"] for s in sources] == ["#AA33FF", "#112233", "", ""]
    assert not any(s["default"] for s in sources)
    assert HOST not in json.dumps(sources)
    assert [t["id"] for t in result["targets"]] == [s["id"] for s in sources[:2]]
    row, = result["items"]
    assert "ref" not in row and row["source_id"] == sources[2]["id"]
    assert row["list"] == sources[2]["name"]

    # Reordering the response and changing a colour don't invalidate member data.
    others[1].props[c.ical.CalendarColor.tag] = "#cca100"
    server.sources.reverse()
    result = session.sync(WORKSPACE)
    assert result["sync_mode"] == "unchanged"
    assert result["sources"][1] == dict(sources[2], color="#CCA100")
    assert result["items"] == [row] and all(s.searches == 1 for s in everyone)
    others[1].source.get_display_name = lambda: "重命名"
    result = session.sync(WORKSPACE)
    assert result["sources"][1] == dict(sources[2], color="#CCA100", name="重命名")
    assert result["items"] == [dict(row, list="重命名")]
    assert session.sync(WORKSPACE, dict(op="create", target=row["source_id"]))["error"] == "conflict"
    assert not server.requests


def test_old_checkpoint_gets_source_ids_without_reloading_events(server, session):
    server.docs[URL + "event.ics"] = PHONE
    server.props[c.CTag.tag] = "v1"
    first = session.sync(WORKSPACE)
    saved = json.loads(json.dumps(session.export_checkpoint()))
    session.close()
    state, = saved.values()
    del state["members"][0][1][0]["source_id"]
    session.restore_checkpoint(WORKSPACE, saved)
    resumed = session.sync(WORKSPACE)
    assert server.searches == 1 and resumed["sync_mode"] == "unchanged"
    assert resumed["items"] == first["items"]
    assert resumed["items"][0]["source_id"] == resumed["targets"][0]["id"]


def test_duplicate_collection_href_is_a_single_read_only_source(server):
    server.docs[URL + "event.ics"] = PHONE
    server.sources.append(server.source)
    result = c.sync(WORKSPACE, None)
    source, = result["sources"]
    row, = result["items"]
    assert source["id"] == row["source_id"] and not source["writable"]
    assert not result["targets"] and "ref" not in row


def test_workspace_create_in_selected_calendar(server):
    server.source.get_display_name = lambda: "公司"
    target = c.sync(WORKSPACE, None)["targets"][0]
    result = c.sync(WORKSPACE, dict(
        op="create", title="工作", id="", version="", target=target["id"],
        date="2026-12-02", time="", end="",
    ))
    assert result["verified"] and result["items"][0]["list"] == "公司"
    assert result["items"][0]["ref"]["target"] == target["id"]


def test_window_clipping_does_not_make_multi_day_event_editable(server):
    server.docs[URL + "event.ics"] = PHONE.replace(b"20261208T110000", b"20261231T110000").replace(
        b"20261208T120000", b"20270101T120000"
    )
    row, = c.sync(WORKSPACE, None)["items"]
    assert row["date"] == "2026-12-31" and "ref" not in row


def test_workspace_requires_explicit_confirmation_in_bridge(server):
    snapshot = c.sync(WORKSPACE, None)
    request = {
        "kind": "calendar", "account": QUERY.account, "password": QUERY.password,
        "china": False, "start": "2026-12-01", "end": "2027-01-01",
        "workspace": True, "sync": True, "confirmed": False,
        "change": {"target": snapshot["targets"][0]["id"], "op": "create", "title": "测试",
                   "date": "2026-12-02", "time": "", "end": "", "id": "", "version": ""},
    }
    assert a.read(request, lambda: "")["error"] == "unsupported"
    assert not server.requests
    assert a.read(dict(request, confirmed=True), lambda: "")["verified"]


@pytest.mark.parametrize("reason", ["subscription", "recurring", "meeting", "wrong-path", "read-only"])
def test_workspace_always_shows_read_only_events(server, reason):
    url = URL + "test.ics"
    doc = Calendar.from_ical(PHONE)
    event = doc.walk("VEVENT")[0]
    if reason == "subscription":
        server.props[dav.ResourceType.tag].append("{http://calendarserver.org/ns/}subscribed")
    if reason == "recurring":
        event.add("RRULE", {"freq": "DAILY"})
    if reason == "meeting":
        event.add("ATTENDEE", "mailto:fake@example.invalid")
    if reason == "wrong-path":
        url = URL + "../other/test.ics"
    if reason == "read-only":
        server.props[dav.CurrentUserPrivilegeSet.tag] = ["{DAV:}read"]
    server.docs[url] = doc.to_ical()
    result = c.sync(WORKSPACE, None)
    assert "ref" not in result["items"][0]
    if reason in ("subscription", "read-only"):
        assert not result["targets"]
    assert not server.requests


def _edit_request(query=WORKSPACE, **fields):
    row, = c.sync(query, None)["items"]
    return {"op": "edit", **row["ref"],
            **{k: row[k] for k in ("title", "date", "time", "end", "notes")},
            "priority": "", **fields}


def test_workspace_edit_time_notes_and_alarm(server):
    url = URL + "phone.ics"
    server.docs[url] = PHONE
    change = _edit_request(
        title="续会", date="2026-12-11", time="14:35", end="15:45",
        notes="  第一行；,\\\n第二行\nBEGIN:VEVENT\nLAST-MODIFIED:ignored\n",
    )
    result = c.sync(WORKSPACE, change)
    assert result["verified"]
    row, = result["items"]
    assert all(row[k] == change[k] for k in ("title", "date", "time", "end", "notes"))
    event = Calendar.from_ical(server.docs[url]).walk("VEVENT")[0]
    assert event["DTSTART"].params["TZID"] == "Asia/Shanghai"
    assert event["DTEND"].params["TZID"] == "Asia/Shanghai"
    assert event["X-APPLE-TRAVEL-ADVISORY-BEHAVIOR"] == "AUTOMATIC"
    assert event.walk("VALARM")[0]["DESCRIPTION"] == "开始"
    assert "LAST-MODIFIED" not in event
    clear = _edit_request(notes="")
    assert c.sync(WORKSPACE, clear)["items"][0]["notes"] == ""
    event = Calendar.from_ical(server.docs[url]).walk("VEVENT")[0]
    assert "DESCRIPTION" not in event
    assert event.walk("VALARM")[0]["DESCRIPTION"] == "开始"


@pytest.mark.parametrize("floating", [True, False])
def test_workspace_edit_other_timezone(server, floating):
    url = URL + "phone.ics"
    source = b"" if floating else b";TZID=America/New_York"
    # Local UTC+8 date for a US event originally at 05:00 is the same day.
    server.docs[url] = PHONE.replace(b";TZID=Asia/Shanghai", source).replace(
        b"08T110000", b"08T050000").replace(b"08T120000", b"08T060000")
    change = _edit_request(time="08:30", end="09:15")
    result = c.sync(WORKSPACE, change)
    assert result["verified"] and result["items"][0]["time"] == "08:30"
    event = Calendar.from_ical(server.docs[url]).walk("VEVENT")[0]
    if floating:
        assert event.start == datetime(2026, 12, 8, 8, 30)
    else:
        assert event.start == datetime(2026, 12, 7, 19, 30, tzinfo=ZoneInfo("America/New_York"))
        assert event["DTSTART"].params["TZID"] == "America/New_York"


def test_workspace_create_all_day_with_notes_and_move_outside_month(server):
    target, = c.sync(WORKSPACE, None)["targets"]
    new = {"op": "create", "target": target["id"], "id": "", "version": "",
           "title": "展览", "date": "2026-12-11", "time": "", "end": "",
           "notes": "入口 B\r\n北侧", "priority": ""}
    made = c.sync(WORKSPACE, new)
    assert made["verified"] and made["items"][0]["notes"] == "入口 B\n北侧"
    moved = c.sync(WORKSPACE, _edit_request(date="2027-02-09"))
    assert moved["verified"] and not moved["items"]
    event = Calendar.from_ical(next(iter(server.docs.values()))).walk("VEVENT")[0]
    assert event.start == date(2027, 2, 9) and event.end == date(2027, 2, 10)
    feb = replace(WORKSPACE, start=date(2027, 2, 1), end=date(2027, 3, 1))
    row, = c.sync(feb, None)["items"]
    assert row["date"] == "2027-02-09" and row["notes"] == "入口 B\n北侧"
    assert c.sync(feb, _edit_request(feb, time="13:30", end="14:30"))["error"] == "unsupported"


@pytest.mark.parametrize("fields", [
    {"time": "", "end": ""}, {"end": "10:00"}, {"time": "0:15"},
    {"notes": "x" * 4001}, {"notes": "\0"}, {"date": "2026-02-29"},
])
def test_workspace_unsafe_changes_blocked(server, fields):
    server.docs[URL + "phone.ics"] = PHONE
    assert c.sync(WORKSPACE, _edit_request(**fields))["error"] == "unsupported"
    assert [r.method for r in server.requests] == ["GET"]


def test_absolute_alarm_prevents_date_change_but_allows_notes(server):
    url = URL + "phone.ics"
    server.docs[url] = PHONE.replace(b"TRIGGER:-PT15M", b"TRIGGER;VALUE=DATE-TIME:20261208T024500Z")
    assert c.sync(WORKSPACE, _edit_request(date="2026-12-09"))["error"] == "unsupported"
    assert c.sync(WORKSPACE, _edit_request(notes="新增备注"))["verified"]
    assert b"TRIGGER;VALUE=DATE-TIME:20261208T024500Z" in server.docs[url]


def test_verification_catches_lost_notes(server, monkeypatch):
    url = URL + "phone.ics"
    server.docs[url] = PHONE
    original = server.send

    def drop_notes(_session, request, **kwargs):
        if request.method == "PUT":
            request.body = request.body.replace(b"DESCRIPTION:edited", b"DESCRIPTION:changed")
        return original(request, **kwargs)

    monkeypatch.setattr(c.requests.Session, "send", drop_notes)
    assert c.sync(WORKSPACE, _edit_request(notes="edited"))["error"] == "unknown"
    assert [r.method for r in server.requests] == ["GET", "PUT", "GET"]


def test_workspace_one_combined_properties_lookup(server):
    calls = []

    def combined(keys):
        calls.append([k.tag for k in keys])
        return {**server.props, dav.DisplayName.tag: "工作", c.cdav.SupportedCalendarComponentSet.tag: ["VEVENT"]}

    server.source.get_properties = combined
    server.source.get_display_name = lambda: pytest.fail('redundant display name lookup')
    server.source.get_supported_components = lambda: pytest.fail("redundant PROPFIND")
    assert c.sync(WORKSPACE, None)["targets"]
    assert len(calls) == 1
    assert dav.DisplayName.tag in calls[0]
    assert c.cdav.SupportedCalendarComponentSet.tag in calls[0]
    assert dav.CurrentUserPrivilegeSet.tag in calls[0]


@pytest.fixture
def session():
    worker = c.CalendarSession()
    try:
        yield worker
    finally:
        worker.close()


@pytest.mark.parametrize("reason", ["old", "future", "corrupt", "acl", "same"])
def test_restart_calendar(server, session, reason):
    server.docs[server.source.url + "event.ics"] = PHONE
    server.props[c.CTag.tag] = "v1"
    original = session.sync(WORKSPACE)
    saved = json.loads(json.dumps(session.export_checkpoint()))
    session.close()
    state, = saved.values()
    if reason == "corrupt":
        del state["members"]
    elif reason == "old":
        state["origin"] -= 86401
    elif reason == "future":
        state["origin"] += 86401
    elif reason == "acl":
        state["binding"][2][0] = "other"
    session.restore_checkpoint(WORKSPACE, saved)
    result = session.sync(WORKSPACE)
    assert result["items"] == original["items"]
    assert server.searches == (1 if reason == "same" else 2)
    assert result["sync_mode"] == ("unchanged" if reason == "same" else "full")


def test_only_changed_calendars_are_reloaded_and_removed_sources_drop_out(server, session):
    second = Server()
    second.source.url = HOST + "/123/calendars/Other/"
    second.source.get_display_name = lambda: "其他"
    server.sources.append(second.source)
    for source in (server, second):
        source.docs[source.source.url + "event.ics"] = PHONE
        source.props[c.CTag.tag] = "v1"
    result = session.sync(WORKSPACE)
    assert result["sync_mode"] == "full" and len(result["items"]) == 2
    result["items"][0]["ref"]["version"] = "not a server value"
    same = session.sync(WORKSPACE)
    assert same["sync_mode"] == "unchanged"
    assert {r["ref"]["version"] for r in same["items"]} == {'"one"'}
    assert (server.searches, second.searches) == (1, 1)
    second.docs.clear()
    second.props[c.CTag.tag] = "v2"
    changed = session.sync(WORKSPACE)
    assert changed["sync_mode"] == "delta" and len(changed["items"]) == 1
    assert (server.searches, second.searches) == (1, 2)
    server.sources.remove(server.source)
    removed = session.sync(WORKSPACE)
    assert removed["sync_mode"] == "delta" and not removed["items"]
    assert len(removed["targets"]) == 1


@pytest.mark.parametrize("props", [
    {}, {c.CTag.tag: ""}, {dav.SyncToken.tag: "fake-token"},
    {dav.SyncToken.tag: "malformed", c.CTag.tag: "unchanged"},
    {c.CTag.tag: ["bad"]}, {c.CTag.tag: "x\n"},
])
def test_no_or_invalid_revision_forces_reconciliation(server, session, props):
    server.props.update(props)
    server.docs[URL + "event.ics"] = PHONE
    assert session.sync(WORKSPACE)["items"]
    server.docs.clear()
    result = session.sync(WORKSPACE)
    assert result["sync_mode"] == "full" and not result["items"] and server.searches == 2


def test_changes_to_scope_and_permissions_never_reuse_rows(server, session):
    server.props[c.CTag.tag] = "v1"
    server.docs[URL + "event.ics"] = PHONE
    assert session.sync(WORKSPACE)["items"][0]["ref"]
    server.props[dav.CurrentUserPrivilegeSet.tag] = ["{DAV:}read"]
    denied = session.sync(WORKSPACE)
    assert not denied["targets"] and "ref" not in denied["items"][0]
    server.source.get_display_name = lambda: "新名字"
    assert session.sync(WORKSPACE)["items"][0]["list"] == "新名字"
    shifted = replace(WORKSPACE, zone=ZoneInfo("UTC"))
    assert session.sync(shifted)["items"][0]["time"] == "03:00"
    assert not session.sync(replace(shifted, start=date(2026, 12, 15)))["items"]
    assert server.searches == 5


def test_session_keeps_pool_only_for_identical_connection_and_closes(server, session, monkeypatch):
    readers, closed = [], []
    monkeypatch.setattr(dav_reader.CalendarReader, "principal",
                        lambda client: readers.append(client) or server.principal)
    close = dav_reader.CalendarReader.close

    def observe_close(client):
        closed.append(client)
        close(client)

    monkeypatch.setattr(dav_reader.CalendarReader, "close", observe_close)
    server.props[c.CTag.tag] = "v1"
    session.sync(WORKSPACE)
    session.sync(WORKSPACE)
    assert readers[0] is readers[1] and not closed
    credentials = replace(WORKSPACE, password="fake-new0-test-only")
    region = replace(credentials, china=True)
    for q in (credentials, region, replace(region, account="another@example.invalid")):
        assert session.sync(q)["sync_mode"] == "full"
    session.close()
    session.close()
    assert closed == readers[1:]
    assert all(not r.session.trust_env for r in readers)
    assert "sync_mode" not in c.sync(WORKSPACE, None)


def test_session_discards_snapshots_for_writes_and_errors(server, session):
    server.props[c.CTag.tag] = "v1"
    server.docs[URL + "event.ics"] = PHONE
    ref = session.sync(WORKSPACE)["items"][0]["ref"]
    delete = dict(op="delete", **ref)
    assert session.sync(WORKSPACE, {**delete, "version": '"stale"'})["error"] == "conflict"
    assert not server.requests
    assert session.sync(WORKSPACE)["sync_mode"] == "full"
    result = session.sync(WORKSPACE, delete)
    assert result["verified"] and result["sync_mode"] == "full" and not result["items"]
    assert session.sync(WORKSPACE)["sync_mode"] == "full"
    assert [r.method for r in server.requests] == ["GET", "DELETE", "GET"]


def test_session_timeout_after_commit_forces_full_without_retry(server, session):
    server.props[c.CTag.tag] = "stuck"
    server.docs[URL + "event.ics"] = PHONE
    ref = session.sync(WORKSPACE)["items"][0]["ref"]
    send = server.send

    def lose_response(request, **kwargs):
        result = send(request, **kwargs)
        if request.method == "DELETE":
            raise Timeout
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(c.requests.Session, "send", staticmethod(lose_response))
        assert session.sync(WORKSPACE, dict(op="delete", **ref))["error"] == "unknown"
    result = session.sync(WORKSPACE)
    assert result["sync_mode"] == "full" and not result["items"]
    assert [r.method for r in server.requests] == ["GET", "DELETE"]


def test_interrupted_refresh_does_not_publish_a_partial_snapshot(server, session):
    server.props[c.CTag.tag] = "v1"
    session.sync(WORKSPACE)
    server.props[c.CTag.tag] = "v2"
    server.source.search = lambda **_: (_ for _ in ()).throw(Timeout())
    with pytest.raises(Timeout):
        session.sync(WORKSPACE)
    server.source.search = server.search
    server.props[c.CTag.tag] = "v1"
    assert session.sync(WORKSPACE)["sync_mode"] == "full"


@pytest.mark.parametrize("action", [
    "edit", "delete", "moved", "new", "repeating", "expired", "race",
    "missing", "other_host", "partial", "bad_etag", "auth", "ctag_only",
])
def test_real_dav_session_incremental_xml(session, monkeypatch, action):
    """Use the installed DAV parser, token pagination and multiget on an offline transport."""
    from caldav.lib.http_sync import requests as dav_http

    calls = []
    now = 0
    root = "/123/calendars/Work/"
    state = {"n": 1, "right": "write"}

    def entry(path, props):
        return (f"<response><href>{path}</href><propstat><prop>{props}</prop>"
                "<status>HTTP/1.1 200 OK</status></propstat></response>")

    def make_data(name, value, version):
        return entry(root + name, f'<getetag>"v{version}"</getetag>'
                     f'<C:calendar-data>{value.decode()}</C:calendar-data>')

    def transport(_, method, url, data: bytes, **kwargs):
        assert not kwargs["allow_redirects"] and kwargs["verify"]
        n, right = state["n"], state["right"]
        response = Response()
        response.status_code = 207
        response.headers["Content-Type"] = "application/xml"
        token = f"<sync-token>urn:sync:{n}</sync-token>"
        if method == "PROPFIND":
            calls.append("props")
            assert b"sync-token" in data and b"getctag" in data
            entries = entry(root, '<resourcetype><collection/><C:calendar/></resourcetype>'
                            '<C:supported-calendar-component-set><C:comp name="VEVENT"/>'
                            '</C:supported-calendar-component-set>'
                            '<owner><href>/123/principal/</href></owner>'
                            f'<current-user-privilege-set><privilege><{right}/></privilege>'
                            f'</current-user-privilege-set><S:getctag>v{n}</S:getctag>'
                            + ("" if action == "ctag_only" else token))
        elif b"sync-collection" in data:
            calls.append("sync")
            assert b"urn:sync:1" in data
            if action in ("expired", "auth"):
                response.status_code = 403
                reason = "valid-sync-token" if action == "expired" else "need-privileges"
                response._content = f'<error xmlns="DAV:"><{reason}/></error>'.encode()
                return response
            if action == "delete":
                entries = ("<response><href>/123/calendars/Work/old.ics</href>"
                           "<status>HTTP/1.1 404 Not Found</status></response>")
            else:
                path = root + ("new.ics" if action == "new" else "old.ics")
                if action == "other_host":
                    path = "https://example.invalid/999/calendars/Other/evil.ics"
                entries = entry(path, '<getetag>"v2"</getetag>')
            if action == "partial":
                entries += (f"<response><href>{root}</href><status>HTTP/1.1 507 "
                            "Insufficient Storage</status></response>")
                token = "<sync-token>urn:sync:1</sync-token>"
            entries += token if action != "race" else "<sync-token>urn:sync:3</sync-token>"
        elif b"calendar-multiget" in data:
            calls.append("multi")
            assert b"old.ics" in data and b"stable.ics" not in data
            entries = "" if action == "missing" else make_data(
                "old.ics", updated, 3 if action == "bad_etag" else 2)
        else:
            calls.append("full")
            assert method == "REPORT" and b"calendar-query" in data
            entries = make_data("stable.ics", stable, 1)
            if n == 1 or action == "new":
                entries += make_data("old.ics", PHONE, 1)
            if n == 2 and action not in ("delete", "moved"):
                entries += make_data("new.ics" if action == "new" else "old.ics", updated, 2)
        response._content = (
            '<multistatus xmlns="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav" '
            'xmlns:S="http://calendarserver.org/ns/">' + entries + "</multistatus>"
        ).encode()
        return response

    stable = PHONE.replace(b"calendar-event@", b"stable@").replace("读书会".encode(), b"stable")
    updated = PHONE.replace("读书会".encode(), b"updated")
    if action == "moved":
        updated = updated.replace(b"20261208", b"20270208")
    if action == "new":
        updated = updated.replace(b"calendar-event@", b"other@")
    if action == "repeating":
        updated = updated.replace(b"END:VEVENT", b"RRULE:FREQ=DAILY;COUNT=2\nEND:VEVENT")

    # Even a reused DAVCalendar (with a library property cache) must revalidate
    # the revision and permissions via a new PROPFIND on every call.
    source = None

    def principal(client):
        nonlocal source
        if source is None:
            source = c.DAVCalendar(client=client, url=root, name="Shared")
        return SimpleNamespace(url=HOST + "/123/principal/", calendars=lambda: [source])

    monkeypatch.setattr(dav_reader.CalendarReader, "principal", principal)
    monkeypatch.setattr(dav_http.Session, "request", transport)
    monkeypatch.setattr(c, "monotonic", lambda: now)
    import stages
    with stages.measure(True) as sample:
        initial = session.sync(WORKSPACE)
        stats = sample.report()
        assert stats["calls"] == 2
        assert all(key in stats for key in ("auth", "full", "discovery", "permissions", "mapping"))
    assert initial["sync_mode"] == "full" and len(initial["items"]) == 2
    saved = json.loads(json.dumps(session.export_checkpoint()))
    session.close()
    session.restore_checkpoint(WORKSPACE, saved)
    now = 60
    same = session.sync(WORKSPACE)
    assert same["sync_mode"] == "unchanged" and same["items"] == initial["items"]
    assert calls == ["props", "full", "props"]
    calls.clear()
    state["n"] = 2
    if action == "auth":
        with pytest.raises(c.AuthorizationError):
            session.sync(WORKSPACE)
        assert calls == ["props", "sync"]
        return
    result = session.sync(WORKSPACE)
    if action in ("edit", "delete", "moved"):
        assert calls == ["props", "sync"] + ([] if action == "delete" else ["multi"])
        assert result["sync_mode"] == "delta"
    else:
        assert calls[-1] == "full" and result["sync_mode"] == "full"
        if action in ("new", "other_host", "partial", "expired", "race", "ctag_only"):
            assert "multi" not in calls
    if action in ("delete", "moved"):
        assert [r["title"] for r in result["items"]] == ["stable"]
    elif action == "repeating":
        assert len([r for r in result["items"] if r["title"] == "updated"]) == 2
    else:
        edited, = [r for r in result["items"] if r["title"] == "updated"]
        assert edited["ref"]["version"] == '"v2"'
    if action == "edit":
        now = 15 * 60
        assert session.sync(WORKSPACE)["sync_mode"] == "full"
        assert calls[-2:] == ["props", "full"]
        state["right"] = "read"
        denied = session.sync(WORKSPACE)
        assert calls[-2:] == ["props", "full"]
        assert not denied["targets"] and not any("ref" in row for row in denied["items"])


def test_workspace_preserves_seconds_and_timezone_component(server):
    url = URL + "phone.ics"
    embedded = b"""BEGIN:VTIMEZONE
TZID:Asia/Shanghai
BEGIN:STANDARD
DTSTART:19700101T000000
TZOFFSETFROM:+0800
TZOFFSETTO:+0800
END:STANDARD
END:VTIMEZONE
"""
    server.docs[url] = PHONE.replace(b"BEGIN:VEVENT", embedded + b"BEGIN:VEVENT").replace(
        b"08T110000", b"08T110027")
    assert c.sync(WORKSPACE, _edit_request(end="14:00"))["verified"]
    doc = Calendar.from_ical(server.docs[url])
    assert doc.walk("VEVENT")[0].start.second == 27
    assert embedded in server.docs[url].replace(b"\r\n", b"\n")


def test_workspace_stale_report_after_get_is_unknown(server):
    url = URL + "phone.ics"
    server.docs[url] = PHONE
    change = _edit_request(title="更新标题")
    server.source.search = lambda **kwargs: [SimpleNamespace(
        icalendar_instance=Calendar.from_ical(PHONE),
        props={dav.GetEtag.tag: server.etag}, url=url,
    )]
    assert c.sync(WORKSPACE, change)["error"] == "unknown"
    assert [r.method for r in server.requests] == ["GET", "PUT", "GET"]

