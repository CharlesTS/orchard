"""Synthetic pages at the actual PyiCloud transport boundary. Network disabled."""
from datetime import date
import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from pyicloud.exceptions import PyiCloudAPIResponseException
from pyicloud.services.reminders.service import RemindersService
from requests import Session

import adapters as a
import reminder_sync as rs


QUERY = a.Query("reminder", "offline@example.invalid", "", False, date(2026, 1, 1),
                date(2026, 2, 1), ZoneInfo("Asia/Shanghai"), workspace=True)


def listing(index, title="日常", revision="v1"):
    return dict(recordName=f"List/{index}", recordType="List", recordChangeTag=revision,
                fields={"Name": {"type": "STRING", "value": title}})


def scan(records, token, more=False):
    return dict(zones=[dict(zoneID=dict(zoneName="Reminders"), records=records,
                            syncToken=token, moreComing=more)])


def refresh(f):
    return rs.sync(QUERY, None, lambda: "", service=f.service)


@pytest.fixture
def catalog(monkeypatch):
    with Session() as session:
        service = RemindersService("https://offline.invalid", session, {})
        fixture = SimpleNamespace(service=service, records=[listing(i) for i in range(117)],
                                  scans=[], lookups=[], deltas=[], items=[], shared=[], fail="")
        service._raw.current_sync_token = lambda **kw: "base"

        def private(path, payload, **kwargs):
            if path == "/changes/zone":
                zone, = payload["zones"]
                if not zone.get("desiredRecordTypes"):
                    fixture.deltas.append(zone["syncToken"])
                    return scan([], "next")
                cursor = zone.get("syncToken")
                fixture.scans.append(cursor)
                if cursor and fixture.fail == "loop":
                    return scan([], cursor, True)
                if cursor and fixture.fail == "empty":
                    return {"zones": []}
                if cursor and fixture.fail == "network":
                    raise PyiCloudAPIResponseException("offline", 503)
                start = int(cursor or 0)
                end = start + 43
                return scan(fixture.records[start:end], str(end), end < len(fixture.records))
            if path == "/records/lookup":
                ids = [r["recordName"] for r in payload["records"]]
                fixture.lookups.append(len(ids))
                if fixture.fail == "partial" and len(fixture.lookups) == 2:
                    return {"records": []}
                return {"records": [r for r in fixture.records if r["recordName"] in ids][::-1]}
            assert path == "/records/query"
            fixture.items.append(payload["query"]["filterBy"][0]["fieldValue"]["value"]["recordName"])
            if fixture.fail == "item_loop":
                return {"records": [], "continuationMarker": "same"}
            return {"records": []}

        def shared(path, payload, **kwargs):
            if path == "/zones/list":
                return {"zones": [dict(zoneID=dict(zoneName="shared", ownerRecordName="owner"))]}
            assert path == "/records/query"
            if payload["query"]["recordType"] == "Lists":
                marker = payload.get("continuationMarker")
                fixture.shared.append(marker)
                if not marker:
                    return {"records": [listing(0)], "continuationMarker": "last"}
                if fixture.fail == "shared_loop":
                    return {"records": [], "continuationMarker": marker}
                if fixture.fail == "rate":
                    raise PyiCloudAPIResponseException("offline", 429)
                return {"records": [listing("empty", "共享")]}
            return {"records": []}

        monkeypatch.setattr(service._raw._client._http, "post", private)
        monkeypatch.setattr(service._shared_raw._client._http, "post", shared)
        yield fixture


@pytest.mark.parametrize("count", [51, 117])
def test_many_lists_across_private_and_shared_pages_with_restored_cursor(catalog, count):
    f = catalog
    f.records = f.records[:count]
    f.records[-1]["share"] = {"recordName": "Share/readonly"}
    initial = refresh(f)
    assert len(initial["sources"]) == count + 2
    assert len({s["name"] for s in initial["sources"]}) == count + 2
    assert len({s["id"] for s in initial["sources"]}) == count + 2
    assert len(initial["targets"]) == count - 1
    assert all(not s["writable"] and s["shared"] for s in initial["sources"][-3:])
    assert f.scans == [None, "43", "86"][:(count + 42) // 43]
    assert f.shared == [None, "last"] and len(f.items) == count and not f.lookups
    previous = json.loads(json.dumps(rs.export_checkpoint(f.service)))
    del f.service._orchard_cursor
    rs.restore_checkpoint(f.service, QUERY, previous)
    assert refresh(f) == dict(initial, sync_mode="delta")
    assert f.lookups == ([50, 1] if count == 51 else [50, 50, 17])
    assert len(f.items) == count + 1 and f.deltas == ["base"]
    f.records[50] = listing(50, "改名", "new")
    updated = refresh(f)
    assert updated["sources"][50]["name"] == "改名"
    assert updated["sources"][50]["id"] == initial["sources"][50]["id"]
    assert updated["sources"][50]["target"] != initial["sources"][50]["target"]


@pytest.mark.parametrize("mode,error", [
    ("loop", a.Unsupported), ("empty", a.Unsupported), ("network", ConnectionError),
    ("shared_loop", a.Unsupported), ("rate", a.LimitExceeded), ("item_loop", a.Unsupported),
])
def test_no_partial_cursor_or_silent_fallback_and_retry_from_start(catalog, mode, error):
    f = catalog
    original = f.service._raw
    f.fail = mode
    with pytest.raises(error):
        refresh(f)
    assert f.service._raw is original
    assert rs.export_checkpoint(f.service) is None
    assert len(f.scans) <= 3 and len(f.items) <= 2
    f.fail = ""
    assert len(refresh(f)["sources"]) == 119
    assert f.scans[-3:] == [None, "43", "86"]


def test_permission_page_interrupted_retry_from_last_durable_checkpoint(catalog):
    first = refresh(catalog)
    checkpoint = json.loads(json.dumps(rs.export_checkpoint(catalog.service)))
    catalog.fail = "partial"
    with pytest.raises(a.Unsupported):
        refresh(catalog)
    assert not catalog.deltas and rs.export_checkpoint(catalog.service) is None
    catalog.fail = ""
    rs.restore_checkpoint(catalog.service, QUERY, checkpoint)
    assert refresh(catalog) == dict(first, sync_mode="delta")
    assert catalog.deltas == ["base"]


def test_interrupted_discovery_same_worker_with_restored_history(catalog):
    initial = refresh(catalog)
    checkpoint = json.loads(json.dumps(rs.export_checkpoint(catalog.service)))
    del catalog.service._orchard_cursor
    catalog.fail = "network"
    with pytest.raises(ConnectionError):
        refresh(catalog)
    assert catalog.service._discovery_order > catalog.service._committed_discovery_order
    catalog.fail = ""
    rs.restore_checkpoint(catalog.service, QUERY, checkpoint)
    assert refresh(catalog) == dict(initial, sync_mode="delta")
    assert catalog.service._discovery_order == catalog.service._committed_discovery_order
    assert catalog.deltas == ["base"]


def test_discovery_budget_rejects_non_repeating_runaway_pages(catalog, monkeypatch):
    monkeypatch.setattr(rs, "MAX_READ_PAGES", 2)
    with pytest.raises(a.LimitExceeded):
        refresh(catalog)
    assert not catalog.items and rs.export_checkpoint(catalog.service) is None
