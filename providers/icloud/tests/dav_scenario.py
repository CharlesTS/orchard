"""Offline CalDAV transport for regression tests and release comparisons."""
from datetime import date
from threading import Lock, Event, get_ident
from time import sleep
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from requests import Response

import adapters as a
import calendar_sync as c

QUERY = a.Query("calendar", "test@example.invalid", "fake-only-test-code", True,
                date(2026, 12, 1), date(2027, 1, 1), ZoneInfo("Asia/Shanghai"), True)


def entry(path, props):
    return (f"<response><href>{path}</href><propstat><prop>{props}</prop>"
            "<status>HTTP/1.1 200 OK</status></propstat></response>")


def dav_transport(delay=0):
    calls, clients = [], {}
    active = 0
    lock = Lock()
    wave = Event()
    state = dict(calls=calls, peak=0, clients=clients, reject=False, missing=False,
                 version=1, failure=False, count=5, concurrent=True)

    def metadata(index, batch):
        root = f"/123/calendars/C{index}/"
        props = ('<resourcetype><collection/><C:calendar/></resourcetype>'
                 f'<displayname>Source{index}</displayname>'
                 '<C:supported-calendar-component-set><C:comp name="VEVENT"/>'
                 '</C:supported-calendar-component-set>')
        if not (batch and state["missing"] and index == 1):
            props += ('<owner><href>/123/principal/</href></owner>'
                      '<current-user-privilege-set><privilege><write/></privilege>'
                      '</current-user-privilege-set>'
                      f'<S:getctag>v{state["version"]}</S:getctag>')
        return entry(root, props)

    def request(session, method, url, data, **kwargs):
        nonlocal active
        if delay and method != "REPORT":
            sleep(delay)
        target = urlsplit(str(url))
        assert target.hostname in ("caldav.icloud.com.cn", "p12-caldav.icloud.com.cn")
        assert kwargs["verify"] and not kwargs["allow_redirects"] and not session.trust_env
        response = Response()
        response.status_code = 207
        response.headers["Content-Type"] = "application/xml"
        if method == "REPORT":
            with lock:
                # Keep the actual session alive. CPython may recycle id() after
                # closing one pool and constructing another on a later sync.
                assert clients.setdefault(session, get_ident()) == get_ident()
                calls.append("report")
                active += 1
                state["peak"] = max(state["peak"], active)
                if active == 3:
                    wave.set()
            try:
                if state["concurrent"]:
                    assert wave.wait(4), "no parallel wave"
                if state["failure"] and target.path.endswith("C0/"):
                    raise c.RateLimitError("offline rate limit")
                sleep(delay or 0.015)
                index = int(target.path.rstrip("/").split("C")[-1])
                event = c._new(QUERY, {"title": f"Event{index}", "time": "", "end": "",
                                        "date": "2026-12-12"}, f"Orchard-{index:032x}")
                body = entry(target.path + f"event{index}.ics",
                             '<getetag>"v1"</getetag><C:calendar-data>' +
                             event.to_ical().decode() + '</C:calendar-data>')
            finally:
                with lock:
                    active -= 1
        elif b"current-user-principal" in data:
            calls.append("auth")
            body = entry("/", "<current-user-principal><href>/123/principal/</href></current-user-principal>")
        elif b"calendar-home-set" in data:
            calls.append("home")
            body = entry("/123/principal/", "<C:calendar-home-set><href>https://p12-caldav.icloud.com.cn/"
                         "123/calendars/</href></C:calendar-home-set>")
        elif target.path.endswith("/calendars/"):
            extended = b"current-user-privilege-set" in data
            calls.append("batch" if extended else "legacy")
            if extended:
                assert b"getctag" in data and b"sync-token" in data and b"owner" in data
                assert str(kwargs["headers"]["Depth"]) == "1"
                if state["reject"]:
                    response.status_code = 400
                    response._content = b""
                    return response
            body = "".join(metadata(i, True) for i in range(state["count"]))
        else:
            calls.append("individual")
            body = metadata(int(target.path.rstrip("/").split("C")[-1]), False)
        response._content = ('<multistatus xmlns="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav" '
                             'xmlns:S="http://calendarserver.org/ns/">' + body + '</multistatus>').encode()
        return response

    return request, state
