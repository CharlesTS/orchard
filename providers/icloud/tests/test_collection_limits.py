"""Discovery must fail as a unit when the current catalog limit is exceeded."""
from types import SimpleNamespace

import pytest

import adapters
import calendar_sync
import reminder_sync


def test_calendar_catalog_never_returns_truncated_success(monkeypatch):
    rows = []
    principal = SimpleNamespace(url="/1/", calendars=lambda: iter(rows))
    client = SimpleNamespace(principal=lambda: principal, default_path=lambda _: "", subscriptions=set())
    query = SimpleNamespace(workspace=True, account="demo@example.invalid", china=True)
    monkeypatch.setattr(calendar_sync, "_properties", lambda *_: {})
    monkeypatch.setattr(calendar_sync, "_eligible", lambda *_: "permissions")

    def source(i):
        return SimpleNamespace(url=f"/1/calendars/{i}/", get_display_name=lambda: "同名",
                               get_supported_components=lambda: ["VEVENT"])

    rows.extend(source(i) for i in range(adapters.MAX_COLLECTIONS))
    catalog, _ = calendar_sync._discover(client, query)
    assert len({c.key for c in catalog}) == len(rows)
    assert len({c.name for c in catalog}) == len(rows)
    rows.append(source(len(rows)))
    with pytest.raises(adapters.LimitExceeded):
        calendar_sync._discover(client, query)


def test_reminder_catalog_never_returns_truncated_success():
    groups = [SimpleNamespace(id=str(i), deleted=False, is_group=False)
              for i in range(adapters.MAX_COLLECTIONS)]
    service = SimpleNamespace(lists=lambda: iter(groups))
    discovered, _, _ = reminder_sync._lists(service, False, None)
    assert discovered == groups
    groups.append(SimpleNamespace(id="extra", deleted=False, is_group=False))
    with pytest.raises(adapters.LimitExceeded):
        reminder_sync._lists(service, False, None)
