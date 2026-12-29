"""Exercise the installed CalDAV library with an offline transport."""
import json

import pytest
from caldav.lib.http_sync import requests as dav_http

import calendar_sync as c
from dav_scenario import QUERY, dav_transport, entry
import stages


@pytest.fixture
def dav_server(monkeypatch):
    request, state = dav_transport()
    monkeypatch.setattr(dav_http.Session, "request", request)
    session = c.CalendarSession()
    try:
        yield session, state
    finally:
        session.close()


def test_one_batch_parallel_bounded_reuse_and_metrics(dav_server):
    session, state = dav_server
    with stages.measure(True) as sample:
        result = session.sync(QUERY)
        stats = sample.report()
    assert len(result["targets"]) == 5
    assert [r["title"] for r in result["items"]] == [f"Event{i}" for i in range(5)]
    assert state["peak"] == 3 and len(state["clients"]) == 3
    assert state["calls"].count("batch") == 1 and "individual" not in state["calls"]
    assert stats["batched"] == stats["scanned"] == 5 and stats["parallel"] > 0
    assert stats["icloud_cn_calls"] == stats["calls"] == len(state["calls"])
    state["calls"].clear()
    with stages.measure(True) as sample:
        assert session.sync(QUERY)["sync_mode"] == "unchanged"
        assert sample.report()["unchanged"] == 5
    assert state["calls"] == ["home", "batch"]
    state["version"] += 1
    with stages.measure(True) as sample:
        assert session.sync(QUERY)["sync_mode"] == "full"
        assert sample.report()["ctag_only"] == 5
    assert len(state["clients"]) == 3


@pytest.mark.parametrize("inbox", ["https://p12-caldav.icloud.com.cn/123/inbox/",
                                   "https://example.invalid/123/inbox/", "/999/inbox/"])
def test_apple_color_and_server_default_are_not_guessed(monkeypatch, inbox):
    transport, state = dav_transport()
    inbox_calls = []

    def decorated(session, method, url, data, **kwargs):
        if b"schedule-default-calendar-URL" in data:
            from requests import Response

            inbox_calls.append(url)
            assert url == "https://p12-caldav.icloud.com.cn/123/inbox/"
            response = Response()
            response.status_code = 207
            response.headers["Content-Type"] = "application/xml"
            props = ("<C:schedule-default-calendar-URL><href>/123/calendars/C2/</href>"
                     "</C:schedule-default-calendar-URL>")
            response._content = ('<multistatus xmlns="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
                                 + entry("/123/inbox/", props) + "</multistatus>").encode()
            return response
        response = transport(session, method, url, data, **kwargs)
        if b"calendar-home-set" in data:
            assert b"schedule-inbox-URL" in data
            response._content = response.content.replace(
                b"</prop>", f"<C:schedule-inbox-URL><href>{inbox}</href></C:schedule-inbox-URL></prop>".encode())
        if b"current-user-privilege-set" in data:
            assert b"calendar-color" in data and b"http://apple.com/ns/ical/" in data
            response._content = response.content.replace(
                b"</prop>", b'<I:calendar-color xmlns:I="http://apple.com/ns/ical/">#1234abff</I:calendar-color></prop>')
        return response

    monkeypatch.setattr(dav_http.Session, "request", decorated)
    session = c.CalendarSession()
    valid = inbox.startswith("https://p12-")
    try:
        for _ in range(2):
            result = session.sync(QUERY)
            assert [s["default"] for s in result["sources"]] == [False, False, valid, False, False]
            assert all(s["color"] == "#1234AB" for s in result["sources"])
            assert [s["id"] for s in result["sources"]] == [r["source_id"] for r in result["items"]]
        assert len(inbox_calls) == int(valid)
        assert "individual" not in state["calls"]
    finally:
        session.close()


def test_subscription_only_collections_are_read_only_and_never_fetch_external_feed(monkeypatch):
    transport, state = dav_transport()

    def decorated(session, method, url, data, **kwargs):
        response = transport(session, method, url, data, **kwargs)
        if b"current-user-privilege-set" in data:
            response._content = response.content.replace(
                b"<C:calendar/></resourcetype>",
                b"<S:subscribed/></resourcetype><S:source><href>https://example.invalid/private</href></S:source>",
                1,
            )
        return response

    monkeypatch.setattr(dav_http.Session, "request", decorated)
    session = c.CalendarSession()
    try:
        result = session.sync(QUERY)
        assert len(result["sources"]) == len(result["items"]) == 5
        assert len(result["targets"]) == 4 and not result["sources"][0]["writable"]
        assert result["items"][0]["source_id"] == result["sources"][0]["id"]
        assert "ref" not in result["items"][0] and "example.invalid" not in json.dumps(result)
        assert state["calls"].count("report") == 5
    finally:
        session.close()


@pytest.mark.parametrize("reject", [True, False])
def test_batch_compatibility_and_partial_metadata(dav_server, reject):
    session, state = dav_server
    state.update(reject=reject, missing=not reject)
    with stages.measure(True) as sample:
        assert len(session.sync(QUERY)["items"]) == 5
        stats = sample.report()
    assert state["calls"].count("individual") == (5 if reject else 1)
    assert stats["individual"] == (5 if reject else 1)
    if reject:
        assert stats["batch_rejected"] == 1
        session.sync(QUERY)
        assert state["calls"].count("batch") == 1


def test_limit_cancels_later_waves_without_publishing(dav_server):
    session, state = dav_server
    state["failure"] = True
    with pytest.raises(c.RateLimitError):
        session.sync(QUERY)
    assert state["calls"].count("report") == 3
    assert not session.export_checkpoint()
    state["failure"] = False
    assert len(session.sync(QUERY)["items"]) == 5


def test_domain_labels_are_fixed_and_never_include_input():
    with stages.measure(True) as sample:
        class Local:
            def request(self, method, url):
                return None
        local = Local()
        stages.observe(local)
        for host in ("caldav.icloud.com.cn", "apple.com.cn", "idmsa.apple.com",
                     "private.icloud.com", "apple.com.cn.not-apple.invalid"):
            local.request("GET", "https://" + host + "/account/private-data")
        stats = sample.report()
    for name in ("icloud_cn", "apple_cn", "apple_global", "icloud_global", "other_host"):
        assert stats[name + "_calls"] == 1
    assert "private" not in json.dumps(stats) and "not-apple" not in json.dumps(stats)
