"""Exercise multiple local batches against the pinned CalDAV parser, without sockets."""
import json
from urllib.parse import urlsplit

import pytest
from caldav.lib.http_sync import requests as dav_http

import adapters
import calendar_sync as c
from dav_scenario import QUERY, dav_transport


@pytest.fixture
def catalog(monkeypatch):
    transport, state = dav_transport()
    state.update(count=105, changed=set(), fail=None, partial=False, rename=False, reports=[])

    def respond(session, method, url, data, **kwargs):
        if method == "REPORT":
            index = int(urlsplit(str(url)).path.rstrip("/").split("C")[-1])
            state["reports"].append(index)
            if index == state["fail"]:
                raise c.RateLimitError("offline")
        result = transport(session, method, url, data, **kwargs)
        if method == "REPORT" and index == 99:
            # A real empty calendar is still a valid destination.
            result._content = b'<multistatus xmlns="DAV:"/>'
        if method == "PROPFIND" and b"current-user-privilege-set" in data:
            if state["partial"]:
                result.headers["Content-Range"] = "bytes 0-123/9000"
            rows = result.content.split(b"<response>")
            for i, row in enumerate(rows[1:]):
                if i in (0, 100):
                    row = row.replace(f">Source{i}<".encode(), b">Same<")
                if i == 100:
                    row = row.replace(b"/123/principal/", b"/999/principal/")
                    row = row.replace(b"<write/>", b"<read/>")
                if i == 101 and state["rename"]:
                    row = row.replace(b">Source101<", b">Renamed<")
                if i in state["changed"]:
                    row = row.replace(b">v1<", b">v2<")
                rows[i + 1] = row
            result._content = b"<response>".join(rows)
        return result

    monkeypatch.setattr(dav_http.Session, "request", respond)
    worker = c.CalendarSession()
    try:
        yield worker, state
    finally:
        worker.close()


def test_catalog_batches_cover_empty_shared_duplicate_and_restart(catalog):
    worker, state = catalog
    first = worker.sync(QUERY)
    assert len(first["sources"]) == 105
    assert len(first["items"]) == len(first["targets"]) == 104
    assert len(set(state["reports"])) == len(state["reports"]) == 105
    assert state["peak"] == 3 and state["calls"].count("batch") == 1
    ids = [s["id"] for s in first["sources"]]
    assert len(set(ids)) == len({s["name"] for s in first["sources"]}) == 105
    assert first["sources"][100]["shared"] and not first["sources"][100]["writable"]
    assert ids[99] in {t["id"] for t in first["targets"]}
    assert ids[99] not in {r["source_id"] for r in first["items"]}
    assert not next(r for r in first["items"] if r["source_id"] == ids[100]).get("ref")
    saved = json.loads(json.dumps(worker.export_checkpoint()))
    worker.close()
    worker.restore_checkpoint(QUERY, saved)
    state["reports"].clear()
    assert worker.sync(QUERY)["sync_mode"] == "unchanged"
    assert not state["reports"]
    state.update(rename=True, changed={50})
    result = worker.sync(QUERY)
    assert result["sync_mode"] == "delta"
    assert [s["id"] for s in result["sources"]] == ids
    assert result["sources"][101]["name"] == "Renamed"
    assert sorted(state["reports"]) == [50, 101]


def test_late_rate_limit_restores_only_the_last_complete_generation(catalog):
    worker, state = catalog
    state["count"] = 51
    initial = worker.sync(QUERY)
    saved = json.loads(json.dumps(worker.export_checkpoint()))
    assert len(saved) == len(initial["items"]) == 51
    state.update(count=105, fail=52, changed={1})
    state["reports"].clear()
    with pytest.raises(c.RateLimitError):
        worker.sync(QUERY)
    assert 1 in state["reports"] and max(state["reports"]) <= 53
    assert worker.export_checkpoint() is None
    state.update(fail=None, concurrent=False)
    state["reports"].clear()
    worker.restore_checkpoint(QUERY, saved)
    resumed = worker.sync(QUERY)
    assert resumed["sync_mode"] == "delta"
    # C100 creates a collision with C0's display name. Its ID is unchanged,
    # but cached rows must be relabelled and reconciled with the new catalog.
    assert resumed["sources"][1:51] == initial["sources"][1:]
    before = initial["sources"][0]
    assert resumed["sources"][0] == dict(before, name=f"Same · {before['id'][:6]}")
    assert sorted(state["reports"]) == [0, 1, *range(51, 105)]
    assert len(resumed["items"]) == 104


def test_partial_directory_and_global_row_budget_fail_closed(catalog, monkeypatch):
    worker, state = catalog
    state["partial"] = True
    with pytest.raises(adapters.LimitExceeded):
        worker.sync(QUERY)
    assert not state["reports"] and worker.export_checkpoint() is None
    state["partial"] = False
    monkeypatch.setattr(adapters, "MAX_ITEMS", 95)
    with pytest.raises(adapters.LimitExceeded):
        worker.sync(QUERY)
    assert max(state["reports"]) == 95
    assert worker.export_checkpoint() is None
