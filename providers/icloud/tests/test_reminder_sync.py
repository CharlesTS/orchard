"""Exercise PyiCloud's actual mutation builder against an offline CloudKit fixture."""

from base64 import b64encode
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime
import json
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from requests import Response, Session
from pyicloud.common.cloudkit import CKRecord
from pyicloud.exceptions import PyiCloudAPIResponseException
from pyicloud.services.reminders.exceptions import RemindersAuthError
from pyicloud.services.reminders._protocol import _encode_crdt_document, _encode_urgent_presentation_alarms
from pyicloud.services.reminders.models.domain import Reminder, RemindersList
from pyicloud.services.reminders.service import RemindersService

import pyicloud
import adapters as a
import reminder_sync as rs

QUERY = a.Query("reminder", "test@example.invalid", "fake", False,
                date(2026, 3, 1), date(2026, 4, 1), ZoneInfo("Asia/Shanghai"))
GROUP = "List/test"
CREATE = dict(op="create", target=GROUP, id="", version="", title="用例", date="", time="", end="")


@pytest.fixture
def cloud(monkeypatch):
    api = MagicMock(requires_2fa=False, requires_2sa=False)
    service = RemindersService("https://offline.invalid", Session(), {})
    api.reminders = service
    monkeypatch.setattr(pyicloud, "PyiCloudService", lambda *args, **kwargs: api)
    group = RemindersList(id=GROUP, title=rs.TARGET, record_change_tag="revision")
    data = SimpleNamespace(
        groups=[group], tasks=[], records={}, rules={}, writes=[], linked_writes=[], status=200, extra={}, hidden=False,
        service=service, manual=False, list_fields={},
    )
    service.lists = lambda: data.groups
    # A server without cursor support must keep using the full read path.
    service._raw.current_sync_token = MagicMock(return_value=None)

    def record(rid):
        group = next((g for g in data.groups if g.id == rid and g.scope == "private"), None)
        if group:
            raw = dict(recordName=rid, recordType="List", recordChangeTag=group.record_change_tag,
                       fields={"Name": {"type": "STRING", "value": group.title}}, **data.extra)
            raw["fields"].update(data.list_fields)
            if data.manual:
                raw["fields"].update(SortingStyle={"type": "STRING", "value": "manual"},
                                     ReminderIDs={"type": "STRING", "value": '["original"]'})
        else:
            raw = data.rules[rid] if rid.startswith("RecurrenceRule/") else data.records[rid]
        return CKRecord.model_validate(raw)

    def lookup(record_names, zone_id):
        return SimpleNamespace(records=[record(rid) for rid in record_names])

    service._raw.lookup = lookup

    def batch(**kwargs):
        tasks = [] if data.hidden else [
            service._mapper.record_to_reminder(CKRecord.model_validate(r))
            for r in data.records.values()
        ]
        selected = [t for t in tasks + data.tasks if t.list_id == kwargs["list_id"].id]
        rules = {rid: service._mapper.record_to_recurrence_rule(record(rid))
                 for rid, rule in data.rules.items() if not rule["fields"].get("Deleted", {}).get("value")}
        return SimpleNamespace(reminders=selected, alarms={}, hashtags={},
                               recurrence_rules=rules, attachments={})

    service.list_reminders = batch

    def send_once(http, adapter, request, settings):
        assert type(http._session) is Session and not http._session.trust_env
        assert settings["verify"] and adapter.max_retries.total == 0
        payload = json.loads(request.body)
        op, *others = payload["operations"]
        data.writes.append(op)
        child = None
        if others and others[-1]["record"]["recordType"] == "RecurrenceRule":
            assert payload["atomic"] is True
            child_op = others.pop()
            data.linked_writes.append(child_op)
            child = child_op["record"]
            assert child["fields"]["Reminder"]["value"]["recordName"] == op["record"]["recordName"]
        if data.manual:
            order, = others
            assert payload["atomic"] is True
            assert order["record"]["recordName"] == GROUP
            assert order["record"]["recordChangeTag"] == "revision"
            ids = json.loads(order["record"]["fields"]["ReminderIDs"]["value"])
            assert ids == ["original", op["record"]["recordName"].removeprefix("Reminder/")]
        else:
            assert not others
        if data.status == "timeout":
            raise TimeoutError("private network detail")
        rec = op["record"]
        rid = rec["recordName"]
        if op["operationType"] == "create":
            data.records[rid] = rec
        else:
            current = data.records[rid]
            assert rec["recordChangeTag"] == current["recordChangeTag"]
            current["fields"].update(rec["fields"])
        # The modify endpoint encodes clearing a field as a typed wrapper
        # without a value. A subsequent read omits those fields.
        data.records[rid]["fields"] = {
            k: v for k, v in data.records[rid]["fields"].items() if "value" in v
        }
        data.records[rid]["recordChangeTag"] = str(len(data.writes))
        response = Response()
        response.status_code = data.status
        records = [data.records[rid]]
        if child:
            cid = child["recordName"]
            if cid in data.rules:
                current = data.rules[cid]
                assert child["recordChangeTag"] == current["recordChangeTag"]
                current["fields"].update(child["fields"])
            else:
                data.rules[cid] = child
            data.rules[cid]["recordChangeTag"] = f"rule-v{len(data.linked_writes)}"
            records.append(data.rules[cid])
        response._content = json.dumps({"records": records}).encode()
        return response

    monkeypatch.setattr(type(service._raw._client._http), "_send_mutation_once", send_once)
    yield data
    service._raw._client._http._session.close()


def call(change=None, owned=None):
    return rs.sync(QUERY, change, lambda: "", owned)


def test_verified_lifecycle_and_ownership(cloud):
    assert call() == {"status": "ok", "target": GROUP, "items": []}
    result = call(CREATE)
    assert result.get("verified"), result
    assert "ref" not in call()["items"][0]
    for index, op in enumerate(("rename", "complete", "reopen", "delete"), 1):
        ref = result["items"][0]["ref"]
        assert ref["version"] == str(index)
        owned = {ref["id"]: ref["version"]}
        change = {**CREATE, **ref, "op": op, "title": "新标题"}
        assert call(change)["error"] == "conflict"
        assert call(dict(change, version="stale"), owned)["error"] == "conflict"
        result = call(change, owned)
        assert result.get("verified"), result
        assert len(cloud.writes) == index + 1
        if op == "delete":
            assert result["items"] == []
            assert cloud.writes[-1]["record"]["fields"]["Deleted"]["value"] == 1
        else:
            assert result["items"][0]["title"] == "新标题"
            assert result["items"][0]["done"] == (op == "complete")


@pytest.mark.parametrize("clock", ["", "00:15", "19:30"])
def test_calendar_day_roundtrip_and_duplicate_guard(cloud, clock):
    change = dict(CREATE, date="2026-03-19", time=clock)
    result = call(change)
    assert result.get("verified"), result
    row = result["items"][0]
    assert row["date"] == change["date"] and row["time"] == clock
    assert call(change)["error"] == "conflict"
    assert len(cloud.writes) == 1


def test_manual_order_preserved_in_single_atomic_request(cloud):
    cloud.manual = True
    assert call(CREATE).get("verified")
    assert len(cloud.writes) == 1


def test_stale_list_after_confirmed_soft_delete_is_unknown(cloud):
    ref = call(CREATE)["items"][0]["ref"]
    cloud.tasks.append(Reminder(id=ref["id"], list_id=GROUP, title="stale"))
    original = cloud.service.list_reminders

    def stale_after_delete(**kwargs):
        if len(cloud.writes) < 2:
            extra = cloud.tasks.pop()
            first = original(**kwargs)
            cloud.tasks.append(extra)
            return first
        return original(**kwargs)

    cloud.service.list_reminders = stale_after_delete
    result = call(dict(CREATE, **ref, op="delete"), {ref["id"]: ref["version"]})
    assert result == {"status": "error", "error": "unknown"}
    assert len(cloud.writes) == 2


@pytest.mark.parametrize("reason", ["missing", "duplicate", "shared", "owner_shared", "incomplete"])
def test_ambiguous_or_shared_target_is_readonly(cloud, reason):
    if reason == "missing":
        cloud.groups.clear()
    elif reason == "duplicate":
        cloud.groups.append(cloud.groups[0].model_copy())
    elif reason == "shared":
        cloud.groups[0].scope = "shared"
    elif reason == "owner_shared":
        cloud.extra["share"] = {"recordName": "Share/example"}
    else:
        cloud.service._discovery_order = 1
    assert not call()["target"]
    assert call(CREATE)["error"] == "conflict"
    assert not cloud.writes


@pytest.mark.parametrize("update", [
    {"record_change_tag": "newer"}, {"priority": 1}, {"flagged": True},
    {"parent_reminder_id": "Reminder/parent"}, {"recurrence_rule_ids": ["rule"]},
    {"undecodable_text_fields": ("TitleDocument",)}, {"attachment_ids": ["a"]},
    {"desc": "notes"}, {"alarm_ids": ["alarm"]}, {"hashtag_ids": ["tag"]},
])
def test_complex_or_modified_reminders_are_readonly(cloud, update):
    task = Reminder(id="Reminder/test", list_id=GROUP, title="例", record_change_tag="old")
    cloud.tasks.append(task.model_copy(update=update))
    owned = {task.id: "old"}
    assert "ref" not in call(None, owned)["items"][0]
    assert call(dict(CREATE, op="delete", id=task.id, version="old"), owned)["error"] == "conflict"
    assert not cloud.writes


def test_parent_cannot_be_deleted(cloud):
    parent = Reminder(id="Reminder/test", list_id=GROUP, title="例", record_change_tag="old")
    child = Reminder(id="Reminder/kid", list_id=GROUP, title="子", parent_reminder_id=parent.id)
    cloud.tasks.extend([parent, child])
    assert not any("ref" in row for row in call(None, {parent.id: "old"})["items"])


@pytest.mark.parametrize("status", [307, 429, "timeout", 200])
def test_unknown_never_retries_or_reports_success(cloud, status):
    cloud.status = status
    cloud.hidden = status == 200
    assert call(CREATE) == {"status": "error", "error": "unknown"}
    assert len(cloud.writes) == 1


@pytest.mark.parametrize(("day", "clock"), [
    ("2026-03-08", "02:30"), ("", "10:00"), ("2026-03-06", "24:00"),
    ("2026-03-06", "9:00"), ("2026-02-01", ""), ("2026-03-32", ""),
])
def test_invalid_dates_and_dst_gap_rejected(day, clock):
    query = a.Query("reminder", "test@example.invalid", "fake", False,
                    QUERY.start, QUERY.end, ZoneInfo("America/New_York"))
    with pytest.raises(a.Unsupported):
        rs._due(day, clock, query)


# Global workspace: seed a non-Orchard record directly, without calling create
# or passing any ownership map to the provider.
PHONE_LIST = "List/phone"
PHONE_TASK = "Reminder/phone"
CONFLICT = {"status": "error", "error": "conflict"}


@pytest.fixture
def phone(cloud):
    cloud.groups[:] = [RemindersList(id=PHONE_LIST, title="采购", record_change_tag="phone-list-v1")]
    tokens = {name: {"counter": 5, "replicaID": "offline-phone", "modificationTime": 1234}
              for name in ("titleDocument", "notesDocument", "completed", "completionDate",
                           "priority", "flagged", "dueDate", "timeZone", "alarmIDs",
                           "lastModifiedDate", "deleted", "futureField")}
    due = datetime.fromisoformat("2026-03-12T01:00:00+00:00")
    cloud.records[PHONE_TASK] = {
        "recordName": PHONE_TASK, "recordType": "Reminder", "recordChangeTag": "phone-v1",
        "fields": {
            "List": {"type": "REFERENCE", "value": {"recordName": PHONE_LIST, "action": "VALIDATE"}},
            "TitleDocument": {"type": "STRING", "value": _encode_crdt_document("买水果")},
            "NotesDocument": {"type": "STRING", "value": _encode_crdt_document("两份")},
            "Completed": {"type": "INT64", "value": 0},
            "Priority": {"type": "INT64", "value": 1},
            "Flagged": {"type": "INT64", "value": 1},
            "DueDate": {"type": "TIMESTAMP", "value": int(due.timestamp() * 1000)},
            "TimeZone": {"type": "STRING", "value": "Asia/Shanghai"},
            "AlarmIDs": {"type": "STRING_LIST", "value": ["Alarm/phone"]},
            "FutureField": {"type": "STRING", "value": "untouched"},
            "ResolutionTokenMap": {"type": "STRING", "value": json.dumps({"map": tokens})},
        },
    }
    return cloud


def workspace(cloud, change=None, **overrides):
    query = replace(QUERY, workspace=True, **overrides)
    return rs.sync(query, change, lambda: "", service=cloud.service)


def test_workspace_phone_record_lifecycle_keeps_unrelated_fields_and_tokens(phone):
    result = workspace(phone)
    target, = result["targets"]
    assert target["name"] == "采购" and target["id"] != PHONE_LIST
    assert result["items"] == [{
        "source_id": result["sources"][0]["id"], "list": "采购", "title": "买水果", "date": "2026-03-12", "time": "09:00",
        "end": "", "done": False, "priority": 1, "notes": "两份", "ref": {
            "id": PHONE_TASK, "version": "phone-v1", "target": target["id"],
        },
    }]
    for index, (op, changed) in enumerate([
        ("complete", {"Completed", "CompletionDate"}),
        ("reopen", {"Completed", "CompletionDate"}),
        ("rename", {"TitleDocument"}),
        ("delete", {"Deleted"}),
    ], 1):
        ref = result["items"][0]["ref"]
        before = deepcopy(phone.records[PHONE_TASK]["fields"])
        result = workspace(phone, {**CREATE, **ref, "op": op, "title": "买苹果"})
        assert result.get("verified"), result
        assert len(phone.writes) == index
        sent = phone.writes[-1]["record"]
        assert sent["recordName"] == PHONE_TASK
        assert sent["recordChangeTag"] == ref["version"]
        changed.add("LastModifiedDate")
        assert set(sent["fields"]) == changed | {"ResolutionTokenMap"}
        after = phone.records[PHONE_TASK]["fields"]
        for key, value in before.items():
            if key not in sent["fields"]:
                assert after[key] == value
        old = json.loads(before["ResolutionTokenMap"]["value"])["map"]
        new = json.loads(after["ResolutionTokenMap"]["value"])["map"]
        modified = {key[0].lower() + key[1:] for key in changed}
        assert new.keys() == old.keys()
        for key, token in old.items():
            if key in modified:
                assert new[key]["counter"] == token["counter"] + 1
            else:
                assert new[key] == token
        if op == "delete":
            assert result["items"] == [] and after["Deleted"]["value"] == 1
        else:
            row, = result["items"]
            assert row["ref"] == dict(ref, version=str(index))
            assert row["title"] == ("买苹果" if op == "rename" else "买水果")
            assert row["done"] is (op == "complete")
            assert ("CompletionDate" in after) is row["done"]


def test_workspace_binding_prevents_cross_list_or_stale_changes(phone):
    phone.groups.append(RemindersList(id="List/other", title="工作", record_change_tag="rev"))
    result = workspace(phone)
    first, other = result["targets"]
    row, = result["items"]
    assert first["id"] == row["ref"]["target"]
    change = {**CREATE, **row["ref"], "op": "delete"}
    assert workspace(phone, dict(change, target=other["id"])) == CONFLICT
    assert workspace(phone, dict(change, version="stale")) == CONFLICT
    assert workspace(phone, change, account="other@example.invalid") == CONFLICT
    assert workspace(phone, change, china=True) == CONFLICT
    phone.groups[0].title = "手机上已更名"
    assert workspace(phone, change) == CONFLICT
    assert not phone.writes


def test_workspace_same_name_lists_are_distinct_and_duplicate_check_is_per_list(phone):
    phone.groups.append(RemindersList(id="List/other", title="采购", record_change_tag="rev"))
    result = workspace(phone)
    first, other = result["targets"]
    assert first["id"] != other["id"] and first["name"] != other["name"]
    row, = result["items"]
    assert row["list"] == first["name"]
    change = dict(CREATE, target=first["id"], title=row["title"], date=row["date"], time=row["time"])
    assert workspace(phone, change) == CONFLICT
    assert not phone.writes
    created = workspace(phone, dict(change, target=other["id"]))
    assert created.get("verified"), created
    assert len(phone.writes) == 1
    assert phone.writes[0]["record"]["fields"]["List"]["value"]["recordName"] == "List/other"


def test_workspace_noop_and_repeated_completion_never_dispatch(phone):
    ref = workspace(phone)["items"][0]["ref"]
    assert workspace(phone, {**CREATE, **ref, "op": "rename", "title": "买水果"}) == CONFLICT
    assert workspace(phone, {**CREATE, **ref, "op": "reopen"}) == CONFLICT
    assert not phone.writes


@pytest.mark.parametrize("owned", [False, True])
def test_workspace_shared_lists_remain_visible_but_cannot_be_written(phone, owned):
    ref = workspace(phone)["items"][0]["ref"]
    if owned:
        phone.extra["share"] = {"recordName": "Share/phone"}
    else:
        phone.groups[0].scope = "shared"
    result = workspace(phone)
    assert not result.get("targets") and not result["target"]
    row, = result["items"]
    assert row["title"] == "买水果" and "ref" not in row
    assert workspace(phone, {**CREATE, **ref, "op": "delete"}) == CONFLICT
    assert workspace(phone, dict(CREATE, target=ref["target"])) == CONFLICT
    assert not phone.writes


@pytest.mark.parametrize("update", [
    {"parent_reminder_id": "Reminder/parent"}, {"recurrence_rule_ids": ["rule"]},
    {"attachment_ids": ["a"]}, {"hashtag_ids": ["tag"]}, {"urgent": True},
    {"undecodable_text_fields": ("TitleDocument",)}, {"server_title": None},
])
def test_workspace_protected_records_are_readonly_even_with_forged_reference(phone, update):
    task = Reminder(id="Reminder/linked", list_id=PHONE_LIST, title="复杂", server_title="复杂",
                    record_change_tag="linked-v1")
    phone.tasks.append(task.model_copy(update=update))
    result = workspace(phone)
    assert len(result["items"]) == 2
    assert [r["ref"]["id"] for r in result["items"] if "ref" in r] == [PHONE_TASK]
    change = dict(CREATE, op="complete", target=result["targets"][0]["id"],
                  id=task.id, version=task.record_change_tag)
    assert workspace(phone, change) == CONFLICT
    assert not phone.writes


def test_workspace_parent_protected_when_child_exists(phone):
    ref = workspace(phone)["items"][0]["ref"]
    phone.tasks.append(Reminder(id="Reminder/child", list_id=PHONE_LIST,
                                title="子任务", server_title="子任务", record_change_tag="v1",
                                parent_reminder_id=PHONE_TASK))
    assert all("ref" not in row for row in workspace(phone)["items"])
    assert workspace(phone, {**CREATE, **ref, "op": "delete"}) == CONFLICT
    assert not phone.writes


@pytest.mark.parametrize("changed", ["moved", "deleted", "version"])
def test_workspace_rechecks_latest_record_before_dispatch(phone, changed):
    ref = workspace(phone)["items"][0]["ref"]
    lookup = phone.service._raw.lookup

    def latest(record_names, zone_id):
        if record_names == [PHONE_TASK]:
            current = phone.records[PHONE_TASK]
            if changed == "moved":
                current["fields"]["List"]["value"]["recordName"] = "List/other"
            elif changed == "deleted":
                current["fields"]["Deleted"] = {"type": "INT64", "value": 1}
            else:
                current["recordChangeTag"] = "phone-v2"
        return lookup(record_names, zone_id)

    phone.service._raw.lookup = latest
    assert workspace(phone, {**CREATE, **ref, "op": "complete"}) == CONFLICT
    assert not phone.writes


@pytest.mark.parametrize("relationship", ["hashtags", "recurrence_rules", "attachments"])
def test_workspace_related_records_also_protect_parent_task(phone, relationship):
    ref = workspace(phone)["items"][0]["ref"]
    original = phone.service.list_reminders

    def linked(**kwargs):
        batch = original(**kwargs)
        getattr(batch, relationship)["id"] = SimpleNamespace(reminder_id=PHONE_TASK)
        return batch

    phone.service.list_reminders = linked
    assert "ref" not in workspace(phone)["items"][0]
    assert workspace(phone, {**CREATE, **ref, "op": "delete"}) == CONFLICT
    assert not phone.writes


def edit(row, **updates):
    return {**row["ref"], "op": "edit", "title": row["title"], "date": row["date"],
            "time": row["time"], "end": "", "notes": "忽略此值", "priority": str(row["priority"]),
            **updates}


@pytest.fixture
def movable(phone):
    del phone.records[PHONE_TASK]["fields"]["AlarmIDs"]
    return phone


@pytest.mark.parametrize("value", ["0", "1", "5", "9"])
def test_create_priority_and_read_back_as_number(cloud, value):
    target, = workspace(cloud)["targets"]
    change = dict(CREATE, target=target["id"], priority=value, notes="不应发送")
    result = workspace(cloud, change)
    assert result.get("verified") and len(cloud.writes) == 1
    row, = result["items"]
    assert row["priority"] == int(value)
    fields = cloud.writes[0]["record"]["fields"]
    assert fields["Priority"]["value"] == int(value)
    assert not cloud.service._mapper.record_to_reminder(
        CKRecord.model_validate(cloud.records[row["ref"]["id"]])
    ).desc


def test_edit_title_date_and_priority_in_one_write_outside_current_month(movable):
    row, = workspace(movable)["items"]
    fields = movable.records[PHONE_TASK]["fields"]
    old = json.loads(fields["ResolutionTokenMap"]["value"])["map"]
    change = edit(row, title="采购计划", date="2026-04-30", time="22:15", priority="5")
    result = workspace(movable, change)
    assert result.get("verified") and result["items"] == []
    op, = movable.writes
    assert op["record"]["recordChangeTag"] == "phone-v1"
    assert set(op["record"]["fields"]) == {
        "TitleDocument", "DueDate", "Priority", "LastModifiedDate", "ResolutionTokenMap",
    }
    fresh, = workspace(movable, start=date(2026, 4, 1), end=date(2026, 5, 1))["items"]
    assert fresh == dict(row, title="采购计划", date="2026-04-30", time="22:15", priority=5,
                         ref=dict(row["ref"], version="1"))
    new = json.loads(fields["ResolutionTokenMap"]["value"])["map"]
    assert new.keys() == old.keys()
    for key in old:
        if key in {"titleDocument", "dueDate", "priority", "lastModifiedDate"}:
            assert new[key]["counter"] == old[key]["counter"] + 1
        else:
            assert new[key] == old[key]
    assert workspace(movable, change) == CONFLICT
    assert len(movable.writes) == 1


def test_change_to_all_day_clear_then_restore_with_clock(movable):
    row, = workspace(movable)["items"]
    for day, clock, changed in [
        ("2026-03-22", "", {"DueDate", "AllDay", "TimeZone"}),
        ("", "", {"DueDate", "AllDay"}),
        ("2026-03-03", "00:05", {"DueDate", "TimeZone"}),
        ("", "", {"DueDate", "TimeZone"}),
    ]:
        result = workspace(movable, edit(row, date=day, time=clock))
        assert result.get("verified"), result
        row, = result["items"]
        assert (row["date"], row["time"]) == (day, clock)
        assert set(movable.writes[-1]["record"]["fields"]) == changed | {
            "LastModifiedDate", "ResolutionTokenMap",
        }
        fields = movable.records[PHONE_TASK]["fields"]
        assert ("DueDate" in fields) is bool(day)
        assert ("TimeZone" in fields) is bool(clock)
        if day and not clock:
            assert fields["AllDay"]["value"] == 1
            assert fields["DueDate"]["value"] == int(
                datetime.fromisoformat(day + "T00:00:00+00:00").timestamp() * 1000
            )
    assert len(movable.writes) == 4


def test_title_priority_preserve_alarm_and_exact_original_timestamp(phone):
    fields = phone.records[PHONE_TASK]["fields"]
    fields["DueDate"]["value"] += 31500
    before = deepcopy(fields)
    row, = workspace(phone)["items"]
    result = workspace(phone, edit(row, title="新标题", priority="0"))
    assert result.get("verified")
    op, = phone.writes
    changed = {"TitleDocument", "Priority", "ResolutionTokenMap", "LastModifiedDate"}
    assert set(op["record"]["fields"]) == changed
    for key in before.keys() - changed:
        assert fields[key] == before[key]
    assert result["items"][0]["priority"] == 0


def test_change_timed_deadline_keeps_original_zone(movable):
    fields = movable.records[PHONE_TASK]["fields"]
    fields["TimeZone"]["value"] = "America/New_York"
    fields["DueDate"]["value"] += 31500
    row, = workspace(movable)["items"]
    result = workspace(movable, edit(row, time="15:09"))
    assert result.get("verified") and result["items"][0]["time"] == "15:09"
    assert fields["TimeZone"]["value"] == "America/New_York"
    assert fields["DueDate"]["value"] % 60000 == 31500
    assert set(movable.writes[0]["record"]["fields"]) == {
        "DueDate", "ResolutionTokenMap", "LastModifiedDate",
    }


@pytest.mark.parametrize("reason", ["alarm", "linked", "start", "floating", "unknown_zone", "early"])
def test_unsafe_due_changes_refuse_entire_edit_before_write(phone, reason):
    fields = phone.records[PHONE_TASK]["fields"]
    if reason != "alarm":
        del fields["AlarmIDs"]
    if reason == "linked":
        original = phone.service.list_reminders

        def linked(**kwargs):
            batch = original(**kwargs)
            batch.alarms["Alarm/id"] = SimpleNamespace(reminder_id=PHONE_TASK)
            return batch

        phone.service.list_reminders = linked
    elif reason == "start":
        fields["StartDate"] = dict(fields["DueDate"])
    elif reason == "floating":
        del fields["TimeZone"]
    elif reason == "unknown_zone":
        fields["TimeZone"]["value"] = "Invalid/Zone"
    elif reason == "early":
        fields["DueDateDeltaAlertsData"] = {"type": "BYTES", "value": "AA=="}
    row, = workspace(phone)["items"]
    with pytest.raises(a.Unsupported):
        workspace(phone, edit(row, title="新标题", priority="9", time="13:45"))
    assert not phone.writes


@pytest.mark.parametrize("updates", [
    {"priority": "3"}, {"priority": "05"}, {"priority": ""}, {"priority": 1},
    {"time": "8:00"}, {"date": "2026-02-29"}, {"date": ""}, {"end": "13:30"},
])
def test_invalid_editor_values_no_dispatch(movable, updates):
    row, = workspace(movable)["items"]
    with pytest.raises(a.Unsupported):
        workspace(movable, edit(row, **updates))
    assert not movable.writes


@pytest.mark.parametrize("bad_tokens", [
    "invalid", "[]", '{"map":null}', '{"map":{"priority":{"counter":"bad"}}}',
    '{"map":{"lastModifiedDate":{"counter":-1}}}',
])
def test_edit_noop_and_bad_tokens_no_dispatch(phone, bad_tokens):
    row, = workspace(phone)["items"]
    assert workspace(phone, edit(row)) == CONFLICT
    phone.records[PHONE_TASK]["fields"]["ResolutionTokenMap"]["value"] = bad_tokens
    with pytest.raises(a.Unsupported):
        workspace(phone, edit(row, priority="5"))
    assert not phone.writes


def test_edit_rejects_unknown_source_priority_without_mapping_to_none(movable):
    movable.records[PHONE_TASK]["fields"]["Priority"]["value"] = 3
    row, = workspace(movable)["items"]
    assert row["priority"] == 3
    with pytest.raises(a.Unsupported):
        workspace(movable, edit(row, title="修改", priority="0"))
    assert not movable.writes


@pytest.mark.parametrize("day", ["2026-03-08", "2026-11-01"])
def test_cross_month_edit_rejects_nonexistent_or_ambiguous_local_clock(movable, day):
    zone = ZoneInfo("America/New_York")
    row, = workspace(movable, zone=zone)["items"]
    clock = "02:30" if day == "2026-03-08" else "01:30"
    with pytest.raises(a.Unsupported):
        workspace(movable, edit(row, date=day, time=clock), zone=zone)
    assert not movable.writes


@pytest.mark.parametrize("failure", ["hidden", "priority", "clock"])
def test_move_needs_exact_readback_no_retry(movable, failure):
    row, = workspace(movable)["items"]
    original = movable.service.list_reminders

    def after_write(**kwargs):
        if movable.writes:
            fields = movable.records[PHONE_TASK]["fields"]
            if failure == "hidden":
                movable.hidden = True
            elif failure == "priority":
                fields["Priority"]["value"] = 0
            else:
                fields["DueDate"]["value"] += 60000
        return original(**kwargs)

    movable.service.list_reminders = after_write
    result = workspace(movable, edit(row, priority="9", date="2026-08-01"))
    assert result == {"status": "error", "error": "unknown"}
    assert len(movable.writes) == 1


def test_workspace_edit_reads_target_then_reconciles_all_lists(phone):
    phone.groups.extend(RemindersList(id=f"List/other{i}", title=f"清单{i}", record_change_tag="rev")
                        for i in range(4))
    row, = workspace(phone)["items"]
    wrapped = MagicMock(wraps=phone.service.list_reminders)
    phone.service.list_reminders = wrapped
    result = workspace(phone, {**CREATE, **row["ref"], "op": "rename", "title": "准备水果"})
    assert result["verified"] and result["items"][0]["title"] == "准备水果"
    assert [c.kwargs["list_id"].id for c in wrapped.call_args_list] == [phone.groups[0].id] + [g.id for g in phone.groups]
    assert len(result["targets"]) == 5


def page(token, *records, more=False):
    return {"zones": [{"zoneID": {"zoneName": "Reminders"}, "syncToken": token,
                       "moreComing": more, "records": list(records)}]}


@pytest.fixture
def delta(phone, monkeypatch):
    """Keep PyiCloud's real /changes/zone serialization, validation and mapper."""
    phone.events = []
    phone.since = []
    phone.raw = phone.service._raw
    del phone.raw.current_sync_token  # Restore the actual lightweight query method.

    def post(path, payload, **kwargs):
        if path == "/records/query":
            assert payload["query"]["recordType"] == "reminderList"
            assert payload["resultsLimit"] == 1
            phone.events.append("checkpoint")
            return {"records": [], "syncToken": "cursor-initial"}
        assert path == "/changes/zone"
        zone, = payload["zones"]
        assert zone["zoneID"]["zoneName"] == "Reminders"
        assert zone["reverse"] is False and "desiredRecordTypes" not in zone
        assert payload["resultsLimit"] == 200
        phone.since.append(zone["syncToken"])
        reply = phone.pages.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    monkeypatch.setattr(phone.raw._client._http, "post", post)
    original = phone.service.list_reminders

    def batch(**kwargs):
        phone.events.append(kwargs["list_id"].id)
        return original(**kwargs)

    phone.service.list_reminders = batch
    phone.pages = []
    return phone


def changed_record(cloud, rid=PHONE_TASK, tag="v2", **values):
    rec = deepcopy(cloud.records[PHONE_TASK])
    rec.update(recordName=rid, recordChangeTag=tag)
    for name, value in values.items():
        rec["fields"][name]["value"] = value
    return rec


@pytest.mark.parametrize("reason", ["old", "corrupt", "scope", "resume"])
def test_private_zone_restart(delta, reason):
    workspace(delta)
    saved = json.loads(json.dumps(rs.export_checkpoint(delta.service)))
    assert "两份" not in str(saved) and "NotesDocument" not in str(saved)
    del delta.service._orchard_cursor
    if reason == "old":
        saved["origin"] -= 86401
    elif reason == "corrupt":
        del saved["entries"]
    elif reason == "scope":
        saved["groups"][0][4] = "old name"
    rs.restore_checkpoint(delta.service, replace(QUERY, workspace=True), saved)
    delta.pages = [page("cursor-A", changed_record(delta, Completed=1))]
    result = workspace(delta)
    if reason == "resume":
        assert result["sync_mode"] == "delta" and result["items"][0]["done"]
        assert delta.events == ["checkpoint", PHONE_LIST]
        assert rs.export_checkpoint(delta.service)["origin"] == saved["origin"]
    else:
        assert result["sync_mode"] == "full" and not delta.since


def test_incremental_no_change_project_new_window_no_credentials_or_notes(delta):
    first = workspace(delta)
    assert first["sync_mode"] == "full"
    assert delta.events == ["checkpoint", PHONE_LIST]
    delta.pages = [page("cursor-initial"), page("cursor-1"), page("cursor-2")]
    same = workspace(delta)
    assert same == dict(first, sync_mode="unchanged")
    after = workspace(delta, start=date(2026, 4, 1), end=date(2026, 5, 1))
    assert after["sync_mode"] == "delta" and after["items"] == []
    assert workspace(delta) == dict(first, sync_mode="delta")
    assert delta.since == ["cursor-initial", "cursor-initial", "cursor-1"]
    assert delta.events == ["checkpoint", PHONE_LIST]
    assert "cursor-" not in json.dumps(same) and "cursor-" not in repr(delta.service._orchard_cursor)
    entry = delta.service._orchard_cursor.entries[PHONE_TASK]
    assert "两份" not in str(vars(entry)) and "NotesDocument" not in str(vars(entry))


def test_incremental_pages_create_complete_move_between_lists_and_delete(delta):
    delta.groups.append(RemindersList(id="List/b", title="其他", record_change_tag="b"))
    result = workspace(delta)
    target = result["targets"][1]["id"]
    created = changed_record(delta, rid="Reminder/new", TitleDocument=_encode_crdt_document("新项"))
    completed = changed_record(delta, Completed=1, Priority=9,
                               List={"recordName": "List/b", "action": "VALIDATE"})
    deleted = changed_record(delta, tag="v3")
    deleted["fields"]["Deleted"] = {"type": "INT64", "value": 1}
    delta.pages = [
        page("cursor-A", created, more=True),
        page("cursor-B", completed),
        page("cursor-C", deleted, {"recordName": "Reminder/new", "deleted": True}),
    ]
    merged = workspace(delta)
    assert merged["sync_mode"] == "delta"
    rows = {r["ref"]["id"]: r for r in merged["items"]}
    assert set(rows) == {"Reminder/new", PHONE_TASK}
    assert rows["Reminder/new"]["title"] == "新项"
    moved = rows[PHONE_TASK]
    assert moved["done"] and moved["priority"] == 9 and moved["list"] == "其他"
    assert moved["source_id"] == merged["sources"][1]["id"]
    assert moved["ref"] == {"id": PHONE_TASK, "version": "v2", "target": target}
    assert workspace(delta)["items"] == []
    assert delta.since == ["cursor-initial", "cursor-A", "cursor-B"]
    assert delta.events == ["checkpoint", PHONE_LIST, "List/b"]


def test_incremental_due_move_in_and_out_and_child_protection(delta):
    workspace(delta)
    april = int(datetime.fromisoformat("2026-04-01T04:00+00:00").timestamp() * 1000)
    child = changed_record(delta, rid="Reminder/child")
    child["fields"]["ParentReminder"] = {
        "type": "REFERENCE", "value": {"recordName": PHONE_TASK, "action": "VALIDATE"}}
    delta.pages = [
        page("cursor-A", changed_record(delta, DueDate=april)),
        page("cursor-B", changed_record(delta, tag="v3"), child),
        page("cursor-C", {"recordName": "Reminder/child", "deleted": True}),
    ]
    assert not workspace(delta)["items"]
    rows = workspace(delta)["items"]
    assert len(rows) == 2 and not any("ref" in r for r in rows)
    row, = workspace(delta)["items"]
    assert row["ref"]["version"] == "v3"
    assert delta.events == ["checkpoint", PHONE_LIST]


@pytest.mark.parametrize("bad_page", [
    {"zones": [{"serverErrorCode": "CHANGE_TOKEN_EXPIRED"}]},
    {"zones": []},
    {"zones": [{"zoneID": {"zoneName": "Reminders"}, "syncToken": "cursor-B"}]},
    {"zones": [{"zoneID": {"zoneName": "Other"}, "syncToken": "cursor-B", "records": []}]},
    page("cursor-A", more=True),
    page("cursor-B", {"serverErrorCode": "NOT_FOUND", "recordName": PHONE_TASK}),
    page("cursor-B", {"recordName": "Alarm/linked", "deleted": True}),
    page("cursor-B", {"recordName": "List/b", "recordType": "List", "fields": {}}),
    page("cursor-B", {"recordName": PHONE_TASK, "recordType": "Reminder", "fields": {}}),
    PyiCloudAPIResponseException("stale cursor", 410),
])
def test_incremental_bad_second_page_discards_partial_results_and_reseeds(delta, bad_page):
    full = workspace(delta)
    delta.pages = [
        page("cursor-A", changed_record(delta, Completed=1), more=True),
        bad_page,
        page("cursor-C"),
    ]
    assert workspace(delta) == full
    assert delta.events == ["checkpoint", PHONE_LIST] * 2
    assert workspace(delta) == dict(full, sync_mode="unchanged")
    assert delta.since == ["cursor-initial", "cursor-A", "cursor-initial"]


@pytest.mark.parametrize("failure", [
    TimeoutError(), RemindersAuthError("expired"), PyiCloudAPIResponseException("expired", 401),
    PyiCloudAPIResponseException("slow", 429),
])
def test_incremental_transport_or_auth_failure_never_serves_stale_data(delta, failure):
    workspace(delta)
    delta.pages = [page("cursor-A", changed_record(delta, Completed=1), more=True), failure]
    with pytest.raises(type(failure)):
        workspace(delta)
    assert "_orchard_cursor" not in vars(delta.service)
    assert delta.events == ["checkpoint", PHONE_LIST]
    assert workspace(delta)["sync_mode"] == "full"


@pytest.mark.parametrize("reason", ["account", "china", "zone", "name", "revision", "expiry"])
def test_incremental_binding_change_or_expiry_bootstraps_again(delta, reason):
    workspace(delta)
    args = {}
    if reason == "name":
        delta.groups[0].title = "另一名称"
    elif reason == "revision":
        delta.groups[0].record_change_tag = "phone-list-v2"
    elif reason == "expiry":
        delta.service._orchard_cursor.expires = 0
    else:
        args[reason] = {"china": True, "account": "other@example.invalid",
                        "zone": ZoneInfo("UTC")}[reason]
    result = workspace(delta, **args)
    assert result["sync_mode"] == "full" and not delta.since
    assert result["items"][0]["list"] == delta.groups[0].title
    assert delta.events == ["checkpoint", PHONE_LIST] * 2


def test_incremental_permission_revoked_and_list_removed(delta):
    workspace(delta)
    delta.extra["share"] = {"recordName": "Share/example"}
    readonly = workspace(delta)
    assert readonly["sync_mode"] == "full" and not readonly.get("targets")
    assert "ref" not in readonly["items"][0]
    delta.groups.clear()
    assert workspace(delta)["items"] == []
    assert not delta.since and "_orchard_cursor" not in vars(delta.service)


def test_incremental_shared_list_always_fresh_despite_private_noop(delta):
    delta.groups.append(RemindersList(id="List/shared", title="共享", scope="shared",
                                      zone_name="Shared", zone_owner="fixture"))
    delta.tasks.append(Reminder(id=PHONE_TASK, list_id="List/shared", title="旧共享", scope="shared"))
    assert len(workspace(delta)["items"]) == 2
    delta.pages = [page("cursor-A")]
    delta.tasks[0].title = "新共享"
    result = workspace(delta)
    assert result["sync_mode"] == "delta"
    shared, = (r for r in result["items"] if r["list"] == "共享")
    assert shared["title"] == "新共享" and "ref" not in shared
    assert delta.events == ["checkpoint", PHONE_LIST, "List/shared", "List/shared"]
    delta.service._discovery_order = 1
    with pytest.raises(a.Unsupported):
        workspace(delta)
    assert "_orchard_cursor" not in vars(delta.service)


def test_incremental_write_uses_authoritative_reads_and_invalidates_cursor(delta):
    row, = workspace(delta)["items"]
    change = {**CREATE, **row["ref"], "op": "complete"}
    result = workspace(delta, change)
    assert result["verified"] and result["items"][0]["done"] and result["sync_mode"] == "full"
    assert delta.events == ["checkpoint", PHONE_LIST, PHONE_LIST, PHONE_LIST]
    assert not delta.since and len(delta.writes) == 1
    assert workspace(delta)["sync_mode"] == "full"
    delta.records[PHONE_TASK]["recordChangeTag"] = "concurrent"
    assert workspace(delta, {**change, **result["items"][0]["ref"], "op": "reopen"}) == CONFLICT
    assert not delta.since and len(delta.writes) == 1
    assert "_orchard_cursor" not in vars(delta.service)


def test_resume_bridge_reopens_encrypted_private_zone(delta, tmp_path, monkeypatch):
    from contextlib import contextmanager
    from io import BytesIO
    import os
    import bridge
    import vault

    if os.name != "nt":
        pytest.skip("Windows DPAPI")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert vault.command(dict(vault="save", account=QUERY.account, china=False,
                              password="mock-only-test-code")) == {"status": "saved"}

    @contextmanager
    def connected(query, prompt, *, interactive, resume, payload=None, connection=None):
        assert resume and payload == {} and isinstance(connection, a.ReminderSession)
        yield None, delta.service

    monkeypatch.setattr(a, "open_reminders", connected)
    req = dict(account=QUERY.account, china=False, kind="reminder", password="",
               cache=True, remember=False, resume=True, workspace=True, persistent=True,
               timings=True, sync=True, start=QUERY.start.isoformat(), end=QUERY.end.isoformat())
    for mode in ["full", "unchanged", "delta"]:
        vars(delta.service).pop("_orchard_cursor", None)
        if mode == "unchanged":
            delta.pages = [page("cursor-A")]
        if mode == "delta":
            delta.pages = [page("cursor-B", changed_record(delta, Completed=1))]
        out = BytesIO()
        bridge.run(BytesIO((json.dumps(req) + "\n").encode()), out)
        result = json.loads(out.getvalue())
        assert result["cache_saved"] and result["sync_mode"] == mode
        stats = result["timings"]
        assert all(key in stats for key in ("auth", "load", "save", "discovery", "permissions"))
        assert not stats["reused"]  # empty change page still advanced cursor-A
        assert result["items"][0]["done"] == (mode == "delta")
        assert b"cursor-" not in out.getvalue()
    assert delta.since == ["cursor-initial", "cursor-A"]
    assert delta.events == ["checkpoint", PHONE_LIST]
def test_real_private_list_discovery_reuses_full_permission_record(phone, monkeypatch):
    service = phone.service
    del service.lists
    monkeypatch.setattr(service._reads, "_get_shared", None)
    record = {"recordName": PHONE_LIST, "recordType": "List", "recordChangeTag": "phone-list-v1",
              "fields": {"Name": {"type": "STRING", "value": "采购"}}}

    def discover(path, payload, **kwargs):
        assert path == "/changes/zone"
        return page("test-zone", record)

    monkeypatch.setattr(service._raw._client._http, "post", discover)
    calls = MagicMock(wraps=service._raw.lookup)
    monkeypatch.setattr(service._raw, "lookup", calls)
    assert workspace(phone)["targets"]
    calls.assert_not_called()
    record["fields"]["ShareFlag"] = {"type": "INT64", "value": 1}
    readonly = workspace(phone)
    assert readonly["status"] == "ok" and not readonly.get("targets")
    assert "ref" not in readonly["items"][0]
    calls.assert_not_called()
    rs._snapshot(service, replace(QUERY, workspace=True), {})
    calls.assert_called_once()


@pytest.fixture
def private_discovery(delta, monkeypatch):
    """Use the real list paging/mapping, backing only the HTTP transport with fixtures."""
    del delta.service.lists
    delta.discoveries = 0
    delta.identity = {"recordName": PHONE_LIST, "recordType": "List", "recordChangeTag": "phone-list-v1",
                      "fields": {"Name": {"type": "STRING", "value": "采购"}}}
    delta.visible_lists = [delta.identity]
    delta.shared = MagicMock()
    delta.shared.zones_list.return_value.zones = []
    monkeypatch.setattr(delta.service._reads, "_get_shared", lambda: delta.shared)
    original = delta.raw._client._http.post

    def post(path, payload, **kwargs):
        if path == "/changes/zone" and payload["zones"][0].get("desiredRecordTypes") == ["List"]:
            assert delta.events[0] == "checkpoint"
            delta.discoveries += 1
            return page("private-scan", *delta.visible_lists)
        return original(path, payload, **kwargs)

    monkeypatch.setattr(delta.raw._client._http, "post", post)
    return delta


def test_reuse_private_discovery_restart_and_rescan_on_added_list(private_discovery):
    import stages
    cloud = private_discovery
    initial = workspace(cloud)
    saved = json.loads(json.dumps(rs.export_checkpoint(cloud.service)))
    assert saved["lists_covered"]
    del cloud.service._orchard_cursor
    rs.restore_checkpoint(cloud.service, replace(QUERY, workspace=True), saved)
    cloud.pages = [page("version-A"), page("version-B", changed_record(cloud, Completed=1))]
    with stages.measure(True) as sample:
        assert workspace(cloud) == dict(initial, sync_mode="unchanged")
        assert sample.report()["list_delta"] == 1
    assert workspace(cloud)["items"][0]["done"]
    assert cloud.discoveries == 1 and cloud.shared.zones_list.call_count == 3
    assert cloud.events == ["checkpoint", PHONE_LIST]
    extra = deepcopy(cloud.identity)
    extra.update(recordName="List/new", recordChangeTag="new")
    extra["fields"]["Name"]["value"] = "新增"
    cloud.pages = [page("version-C", extra)]
    cloud.visible_lists.append(extra)
    with stages.measure(True) as sample:
        result = workspace(cloud)
        assert sample.report()["list_changed"] == 1
    assert cloud.discoveries == 2
    assert result["sync_mode"] == "full" and len(result["targets"]) == 2


def test_private_discovery_list_tombstone_clears_old_target(private_discovery):
    import stages
    cloud = private_discovery
    assert workspace(cloud)["targets"]
    cloud.visible_lists.clear()
    cloud.pages = [page("version-A", {"recordName": PHONE_LIST, "deleted": True})]
    with stages.measure(True) as sample:
        result = workspace(cloud)
        assert sample.report()["list_changed"] == 1
    assert cloud.discoveries == 2
    assert result["sync_mode"] == "full" and not result.get("targets")
    assert not result["items"] and not rs.export_checkpoint(cloud.service)


def test_private_discovery_rechecks_permissions_before_delta(private_discovery):
    import stages
    cloud = private_discovery
    assert workspace(cloud)["targets"]
    cloud.extra["share"] = {"recordName": "Share/example"}
    cloud.identity.update(cloud.extra)
    with stages.measure(True) as sample:
        result = workspace(cloud)
        assert sample.report()["scope_changed"] == 1
    assert not cloud.since and cloud.discoveries == 2
    assert not result.get("targets") and "ref" not in result["items"][0]


def test_private_discovery_expired_token_reconciles_once(private_discovery):
    import stages
    cloud = private_discovery
    initial = workspace(cloud)
    cloud.pages = [PyiCloudAPIResponseException("fixture", 410)]
    with stages.measure(True) as sample:
        assert workspace(cloud) == initial
        assert sample.report()["token_rejected"] == 1
    assert cloud.discoveries == 2 and cloud.since == ["cursor-initial"]


def test_private_discovery_on_write_still_uses_live_lists(private_discovery):
    cloud = private_discovery
    row, = workspace(cloud)["items"]
    result = workspace(cloud, {**CREATE, **row["ref"], "op": "complete"})
    assert result["verified"] and cloud.discoveries == 3
    assert len(cloud.writes) == 1 and not cloud.since


def test_alpha7_checkpoint_upgrades_after_one_live_scan(private_discovery):
    cloud = private_discovery
    initial = workspace(cloud)
    saved = json.loads(json.dumps(rs.export_checkpoint(cloud.service)))
    del saved["lists_covered"], cloud.service._orchard_cursor
    rs.restore_checkpoint(cloud.service, replace(QUERY, workspace=True), saved)
    cloud.pages = [page("version-A"), page("version-B")]
    for _ in range(2):
        assert workspace(cloud) == dict(initial, sync_mode="unchanged")
        assert rs.export_checkpoint(cloud.service)["lists_covered"]
    assert cloud.discoveries == 2


def test_unavailable_seed_is_not_requested_twice(private_discovery, monkeypatch):
    cloud = private_discovery

    def unavailable(**kwargs):
        cloud.events.append("checkpoint")
        return None

    monkeypatch.setattr(cloud.raw, "current_sync_token", unavailable)
    assert workspace(cloud)["sync_mode"] == "full"
    assert cloud.events.count("checkpoint") == 1
    assert not rs.export_checkpoint(cloud.service)


def details(row, **changes):
    values = dict(notes=row.get("notes", ""), frequency=str(row.get("frequency", 0)),
                  every=str(row.get("every", 1)), rule_key=row.get("rule_key", ""))
    return edit(row, **(values | changes))


def urgent_fields(enabled):
    raw = _encode_urgent_presentation_alarms(enabled=enabled, person_id="local-fixture", modified_on=2)
    return {
        rs.URGENT_SUM: dict(type="STRING", value="old-alarm"),
        rs.URGENT_ASSET: dict(type="ASSETID", value=dict(downloadedData=b64encode(raw).decode())),
    }


@pytest.mark.parametrize("state", [0, 1, 2])
def test_urgent_plain_edit_complete_reopen_without_asset_write(phone, state):
    fields = phone.records[PHONE_TASK]["fields"]
    fields.pop("AlarmIDs")
    original = urgent_fields(bool(state))
    if state == 2:
        original.pop(rs.URGENT_ASSET)
    fields.update(deepcopy(original))
    phone.service._raw.upload_asset = MagicMock(side_effect=AssertionError("upload"))
    row, = workspace(phone)["items"]
    assert row["urgent"] == state and row["ref"]
    result = workspace(phone, details(row, title="修改", notes="备注", date="2026-03-13", time="12:10", priority="5"))
    assert result["verified"]
    for op in ("complete", "reopen"):
        row, = result["items"]
        assert row["urgent"] == state and row["notes"] == "备注" and row["time"] == "12:10"
        result = workspace(phone, {**CREATE, **row["ref"], "op": op})
        assert result["verified"]
    assert all(phone.records[PHONE_TASK]["fields"][k] == v for k, v in original.items())
    assert all(not {rs.URGENT_ASSET, rs.URGENT_SUM} & w["record"]["fields"].keys() for w in phone.writes)
    phone.service._raw.upload_asset.assert_not_called()


@pytest.fixture
def alarm_transport(phone, monkeypatch):
    # Keep the pinned library's reserve, upload, set_urgent and version logic.
    http = type(phone.service._raw._client._http)
    send = http._send_mutation_once
    phone.uploads = []
    phone.corrupt = False

    def reserve(instance, adapter, request, settings):
        if "assets/upload" not in request.url:
            return send(instance, adapter, request, settings)
        token, = json.loads(request.body)["tokens"]
        assert token["recordName"] == PHONE_TASK and token["fieldName"] == rs.URGENT_ASSET
        reply = Response()
        reply.status_code = 200
        reply._content = b'{"tokens":[{"url":"https://offline.invalid/asset"}]}'
        return reply

    def receipt(instance, url, data):
        assert url == "https://offline.invalid/asset" and not instance._session.cookies
        phone.uploads.append(json.loads(data))
        if phone.corrupt:
            data = b"{}"
        return dict(singleFile=dict(downloadedData=b64encode(data).decode()))

    monkeypatch.setattr(http, "_send_mutation_once", reserve)
    monkeypatch.setattr(http, "post_bytes", receipt)
    return phone


def test_urgent_toggle_native_readback_and_stale(alarm_transport):
    phone = alarm_transport
    fields = phone.records[PHONE_TASK]["fields"]
    fields.update(urgent_fields(True))
    result = workspace(phone)
    for op, value in [("urgent_off", False), ("urgent_on", True)]:
        row, = result["items"]
        change = {**CREATE, **row["ref"], "op": op, "title": ""}
        result = workspace(phone, change)
        assert result.get("verified") and result["items"][0]["urgent"] == int(value)
        assert phone.uploads[-1]["account"][0]["isEnabled"] is value
        assert set(phone.writes[-1]["record"]["fields"]) == {
            rs.URGENT_SUM, rs.URGENT_ASSET, "LastModifiedDate", "ResolutionTokenMap"}
        assert workspace(phone, change) == CONFLICT
        assert "local-fixture" not in str(result)
    assert len(phone.writes) == len(phone.uploads) == 2


def test_urgent_enable_needs_real_person_and_uses_private_seed(alarm_transport):
    phone = alarm_transport
    row, = workspace(phone)["items"]
    change = {**CREATE, **row["ref"], "op": "urgent_on", "title": ""}
    assert workspace(phone, change)["error"] == "urgent_identity"
    assert not phone.writes and not phone.uploads
    seed = changed_record(phone, rid="Reminder/seed")
    seed["fields"].update(urgent_fields(True))
    phone.records[seed["recordName"]] = seed
    assert workspace(phone, change)["verified"]
    assert len(phone.uploads) == 1 and phone.uploads[0]["account"][0]["personID"] == "local-fixture"


def test_urgent_bad_readback_never_reports_success(alarm_transport):
    phone = alarm_transport
    phone.records[PHONE_TASK]["fields"].update(urgent_fields(True))
    row, = workspace(phone)["items"]
    phone.corrupt = True
    assert workspace(phone, {**CREATE, **row["ref"], "op": "urgent_off", "title": ""})["error"] == "unknown"
    assert len(phone.uploads) == len(phone.writes) == 1


def test_urgent_asset_only_downloaded_for_explicit_toggle(alarm_transport):
    phone = alarm_transport
    fields = phone.records[PHONE_TASK]["fields"]
    fields.update(urgent_fields(True))
    fields[rs.URGENT_ASSET]["value"] = dict(downloadURL="https://offline.invalid/asset")
    download = MagicMock(return_value=_encode_urgent_presentation_alarms(enabled=True, person_id="local-fixture"))
    phone.service._raw.download_asset_bytes = download
    # Use the same no-download policy as list_reminders in production.
    convert = phone.service._mapper.record_to_reminder
    phone.service._mapper.record_to_reminder = lambda record, **kw: convert(record, download_assets=False)
    row, = workspace(phone)["items"]
    assert row["urgent"] == 2
    result = workspace(phone, details(row, notes="保留紧急配置"))
    assert result["verified"]
    download.assert_not_called()
    row, = result["items"]
    result = workspace(phone, {**CREATE, **row["ref"], "op": "urgent_off", "title": ""})
    assert result["verified"] and result["items"][0]["urgent"] == 0
    download.assert_called_once()


def test_urgent_unknown_config_does_not_block_regular_changes(alarm_transport):
    phone = alarm_transport
    phone.records[PHONE_TASK]["fields"][rs.URGENT_SUM] = dict(type="STRING", value="metadata")
    row, = workspace(phone)["items"]
    assert workspace(phone, {**CREATE, **row["ref"], "op": "urgent_off", "title": ""})["error"] == "urgent_config"
    assert not phone.writes and not phone.uploads
    assert workspace(phone, details(row, notes="普通修改"))["verified"]


def test_urgent_restart_rebuild_old_restriction_and_update_delta(delta):
    delta.records[PHONE_TASK]["fields"].update(urgent_fields(True))
    workspace(delta)
    saved = json.loads(json.dumps(rs.export_checkpoint(delta.service)))
    assert "local-fixture" not in str(saved)
    del delta.service._orchard_cursor
    saved["entries"][PHONE_TASK][3]["restriction"] = "urgent"
    rs.restore_checkpoint(delta.service, replace(QUERY, workspace=True), saved)
    assert workspace(delta)["sync_mode"] == "full"
    record = changed_record(delta)
    record["fields"].update(urgent_fields(False))
    delta.pages = [page("delta", record)]
    result = workspace(delta)
    row, = result["items"]
    assert result["sync_mode"] == "delta" and row["urgent"] == 0 and row["ref"]["version"] == "v2"


def ordered_list(cloud):
    # Real CloudKit wrapper types, with synthetic IDs and an inline order asset.
    cloud.extra.update(zoneID={"zoneName": "Reminders", "zoneType": "REGULAR_CUSTOM_ZONE"})
    cloud.list_fields.update(
        SortingStyle={"type": "STRING", "value": "manual"},
        ReminderIDsAsset={"type": "ASSETID", "value": {"downloadedData": "WyJwaG9uZSJd"}},
    )
    fields = cloud.records[PHONE_TASK]["fields"]
    for key in ("DueDate", "TimeZone", "NotesDocument", "AlarmIDs"):
        fields.pop(key, None)
    fields["Priority"]["value"] = fields["Flagged"]["value"] = 0
    cloud.service._raw.upload_asset = MagicMock(side_effect=AssertionError("order upload"))
    return cloud


@pytest.mark.parametrize("empty_document", [False, True])
def test_order_asset_allows_existing_fields_only(phone, empty_document):
    ordered_list(phone)
    original = deepcopy(phone.list_fields)
    if empty_document:
        phone.records[PHONE_TASK]["fields"]["NotesDocument"] = {
            "type": "STRING", "value": _encode_crdt_document("")}
    first = workspace(phone)
    source, = first["sources"]
    row, = first["items"]
    assert source["restriction"] == "order" and not source["writable"]
    assert not first.get("targets") and not first["target"]
    assert row["ref"]["target"] == source["edit_target"] and not row["date"]
    assert not row.get("notes") and row["priority"] == 0
    assert workspace(phone, dict(CREATE, target=source["edit_target"])) == CONFLICT
    assert workspace(phone, {**CREATE, **row["ref"], "op": "delete"}) == CONFLICT
    assert phone.writes == []
    edited = workspace(phone, details(row, title="更新内容", date="2026-03-14", time="12:30",
                                      priority="5", notes="两行\n备注"))
    assert edited.get("verified") and not edited["target"]
    changed, = edited["items"]
    assert (changed["title"], changed["date"], changed["time"], changed["priority"],
            changed["notes"]) == ("更新内容", "2026-03-14", "12:30", 5, "两行\n备注")
    assert workspace(phone, {**CREATE, **row["ref"], "op": "complete"}) == CONFLICT
    for op in ("complete", "reopen"):
        result = workspace(phone, {**CREATE, **changed["ref"], "op": op})
        assert result.get("verified")
        changed, = result["items"]
        assert changed["done"] == (op == "complete")
    assert len(phone.writes) == 3 and not phone.linked_writes
    for op in phone.writes:
        assert op["operationType"] == "update" and op["record"]["recordName"] == PHONE_TASK
        assert not {"List", "ReminderIDsAsset", "SortingStyle", "ReminderIDs", "Deleted"} & op["record"]["fields"].keys()
    assert original == phone.list_fields
    assert phone.records[PHONE_TASK]["fields"]["FutureField"]["value"] == "untouched"
    phone.service._raw.upload_asset.assert_not_called()


def test_order_asset_real_discovery_restart_and_edit(private_discovery):
    cloud = ordered_list(private_discovery)
    cloud.identity.update(cloud.extra)
    cloud.identity["fields"].update(cloud.list_fields)
    first = workspace(cloud)
    source, = first["sources"]
    assert source["restriction"] == "order"
    saved = json.loads(json.dumps(rs.export_checkpoint(cloud.service)))
    assert saved["lists_covered"]
    del cloud.service._orchard_cursor
    rs.restore_checkpoint(cloud.service, replace(QUERY, workspace=True), saved)
    cloud.pages = [page("resume")]
    resumed = workspace(cloud)
    assert resumed["sync_mode"] == "unchanged" and cloud.discoveries == 1
    row, = resumed["items"]
    assert row["ref"]["target"] == source["edit_target"]
    after = workspace(cloud, details(row, title="重启后编辑"))
    assert after["verified"] and after["items"][0]["title"] == "重启后编辑"
    assert len(cloud.writes) == 1
    cloud.service._raw.upload_asset.assert_not_called()


@pytest.mark.parametrize("kind,reason", [
    ("zone", "permissions"), ("name", "permissions"), ("tag", "version"),
    ("crdt", "document"), ("share", "shared"),
])
def test_order_asset_never_grants_access_on_ambiguous_metadata(phone, kind, reason):
    ordered_list(phone)
    row, = workspace(phone)["items"]
    if kind == "zone":
        phone.extra["zoneID"]["ownerRecordName"] = "another-owner"
    elif kind == "name":
        phone.list_fields["Name"] = {"type": "STRING", "value": "其他清单"}
    elif kind == "tag":
        phone.records[PHONE_TASK].pop("recordChangeTag")
    elif kind == "crdt":
        phone.records[PHONE_TASK]["fields"]["NotesDocument"] = {"type": "STRING", "value": "invalid"}
    else:
        phone.extra["share"] = {"recordName": "Share/example"}
    blocked, = workspace(phone)["items"]
    assert "ref" not in blocked and blocked["restriction"] == reason
    assert workspace(phone, details(row, title="拒绝")) == CONFLICT
    assert not phone.writes


def test_order_asset_restart_delta_and_revocation(delta):
    ordered_list(delta)
    first = workspace(delta)
    saved = json.loads(json.dumps(rs.export_checkpoint(delta.service)))
    del delta.service._orchard_cursor
    rs.restore_checkpoint(delta.service, replace(QUERY, workspace=True), saved)
    delta.pages = [page("cursor-A", changed_record(delta, Priority=5))]
    result = workspace(delta)
    row, = result["items"]
    assert result["sync_mode"] == "delta" and row["priority"] == 5
    assert row["ref"]["target"] == first["sources"][0]["edit_target"] and row["ref"]["version"] == "v2"
    assert not result.get("targets")
    delta.extra["share"] = {"recordName": "Share/example"}
    result = workspace(delta)
    assert "ref" not in result["items"][0] and result["items"][0]["restriction"] == "shared"
    assert workspace(delta, details(row, title="拒绝")) == CONFLICT
    assert not delta.writes


def test_order_asset_check_again_before_dispatch(phone):
    ordered_list(phone)
    row, = workspace(phone)["items"]
    lookup = phone.service._raw.lookup
    calls = 0

    def revoke(record_names, zone_id):
        nonlocal calls
        if record_names == [PHONE_LIST]:
            calls += 1
            if calls == 2:
                phone.extra["share"] = {"recordName": "Share/example"}
        return lookup(record_names, zone_id)

    phone.service._raw.lookup = revoke
    assert workspace(phone, details(row, notes="拒绝")) == CONFLICT
    assert calls == 2 and not phone.writes


def test_notes_document_edit_clear_and_preserve(phone):
    row, = workspace(phone)["items"]
    assert row["notes"] == "两份"
    for text in ("食材\n清单 🍎", ""):
        result = workspace(phone, details(row, notes=text))
        assert result.get("verified"), result
        row, = result["items"]
        assert row.get("notes", "") == text
        fields = phone.writes[-1]["record"]["fields"]
        assert set(fields) == {"NotesDocument", "ResolutionTokenMap", "LastModifiedDate"}
        tokens = json.loads(fields["ResolutionTokenMap"]["value"])["map"]
        assert tokens["notesDocument"]["counter"] == 5 + len(phone.writes)
        assert tokens["priority"]["counter"] == 5


def test_atomic_add_change_remove_weekly_rule_and_notes(phone):
    row, = workspace(phone)["items"]
    for number, (frequency, every) in enumerate([(2, 2), (3, 1), (0, 1)], 1):
        result = workspace(phone, details(row, frequency=str(frequency), every=str(every),
                                          notes=f"更新 {number}"))
        assert result.get("verified"), result
        row, = result["items"]
        assert row["notes"] == f"更新 {number}"
        assert row.get("frequency", 0) == frequency and row.get("every", 1) == every
        assert len(phone.writes) == len(phone.linked_writes) == number
        assert phone.linked_writes[-1]["operationType"] == ("create" if number == 1 else "update")
        fields = phone.writes[-1]["record"]["fields"]
        assert ("RecurrenceRuleIDs" in fields) == (number != 2)
        assert "NotesDocument" in fields and "DueDate" not in fields
    assert next(iter(phone.rules.values()))["fields"]["Deleted"]["value"] == 1


def test_create_with_rule_and_note_in_one_request(cloud):
    target, = workspace(cloud)["targets"]
    change = dict(CREATE, target=target["id"], date="2026-03-19", notes="中文\n🍏", priority="5",
                  frequency="1", every="3", rule_key="")
    result = workspace(cloud, change)
    assert result.get("verified"), result
    row, = result["items"]
    assert row["notes"] == "中文\n🍏" and row["frequency"] == 1 and row["every"] == 3
    assert len(cloud.writes) == len(cloud.linked_writes) == 1


def test_phone_changed_rule_without_updating_reminder(phone):
    row, = workspace(phone)["items"]
    row, = workspace(phone, details(row, frequency="2"))["items"]
    rule, = phone.rules.values()
    rule["recordChangeTag"] = "phone-rule-v2"
    assert workspace(phone, details(row, notes="新备注")) == CONFLICT
    assert len(phone.writes) == len(phone.linked_writes) == 1
    rule["fields"]["OccurrenceCount"] = {"type": "INT64", "value": 4}
    custom, = workspace(phone)["items"]
    assert "ref" not in custom and custom["frequency"] == 6 and "4 次" in custom["rule_summary"]
    assert custom["notes"] == "两份"


@pytest.mark.parametrize("failure", ["interval", "notes", "missing"])
def test_rule_readback_must_match_without_retry(phone, failure):
    row, = workspace(phone)["items"]
    original = phone.service.list_reminders
    document = deepcopy(phone.records[PHONE_TASK]["fields"]["NotesDocument"])

    def after_write(**kwargs):
        if phone.linked_writes:
            rule, = phone.rules.values()
            if failure == "interval":
                rule["fields"]["Interval"]["value"] = 9
            elif failure == "notes":
                phone.records[PHONE_TASK]["fields"]["NotesDocument"] = document
            else:
                phone.rules.clear()
        return original(**kwargs)

    phone.service.list_reminders = after_write
    result = workspace(phone, details(row, frequency="4", notes="测试备注"))
    assert result == {"status": "error", "error": "unknown"}
    assert len(phone.writes) == len(phone.linked_writes) == 1


def test_restart_rehydrates_notes_and_receives_phone_rule_delta(delta):
    row, = workspace(delta)["items"]
    row, = workspace(delta, details(row, frequency="2", notes="保留备注"))["items"]
    assert workspace(delta)["items"] == [row]
    saved = json.loads(json.dumps(rs.export_checkpoint(delta.service)))
    assert saved and "保留备注" not in str(saved)
    del delta.service._orchard_cursor
    rs.restore_checkpoint(delta.service, replace(QUERY, workspace=True), saved)
    delta.pages = [page("cursor-A")]
    resumed = workspace(delta)
    assert resumed["sync_mode"] == "unchanged" and resumed["items"] == [row]
    rule, = delta.rules.values()
    rule["recordChangeTag"] = "rule-new"
    rule["fields"]["Interval"]["value"] = 2
    delta.pages = [page("cursor-B", deepcopy(rule))]
    refreshed, = workspace(delta)["items"]
    assert refreshed["every"] == 2 and refreshed["rule_key"] != row["rule_key"]
    assert refreshed["notes"] == "保留备注"


@pytest.mark.parametrize("changes", [
    {"frequency": "1", "every": "0"}, {"frequency": "6"}, {"frequency": "3", "every": "1000"},
    {"frequency": "2", "date": "", "time": ""}, {"frequency": "5", "time": ""},
    {"notes": "苹" * 4001}, {"notes": "隐含\x00字符"},
])
def test_invalid_details_rejected_before_writing(movable, changes):
    row, = workspace(movable)["items"]
    with pytest.raises(a.Unsupported):
        workspace(movable, details(row, **changes))
    assert not movable.writes and not movable.linked_writes


def test_rule_only_then_notes_only_use_combined_version_check(phone):
    row, = workspace(phone)["items"]
    row, = workspace(phone, details(row, frequency="2"))["items"]
    original = phone.service._raw.lookup
    pairs = []

    def lookup(record_names, zone_id):
        result = original(record_names, zone_id)
        if PHONE_TASK in record_names:
            pairs.append(set(record_names))
            result.records.reverse()
        return result

    phone.service._raw.lookup = lookup
    row, = workspace(phone, details(row, every="4"))["items"]
    assert row["every"] == 4 and row["notes"] == "两份"
    changed, = workspace(phone, details(row, notes="仅备注"))["items"]
    assert changed["rule_key"] == row["rule_key"]
    assert changed["every"] == 4 and changed["notes"] == "仅备注"
    assert len(phone.linked_writes) == 2 and len(phone.writes) == 3
    # The library separately fetches the live CRDT baseline during each update.
    assert pairs == [{PHONE_TASK, *phone.rules}, {PHONE_TASK}] * 2
    assert "RecurrenceRuleIDs" not in phone.writes[-1]["record"]["fields"]


def test_phone_notes_delta_and_clear_without_rescan(delta):
    workspace(delta)
    for i, value in enumerate(("手机编辑\n水果🍐", "")):
        updated = changed_record(delta, tag=f"change-{i}", NotesDocument=_encode_crdt_document(value))
        delta.pages = [page(f"cursor-{i}", updated)]
        refreshed = workspace(delta)
        assert refreshed["sync_mode"] == "delta"
        assert refreshed["items"][0].get("notes", "") == value
        assert delta.events == ["checkpoint", PHONE_LIST]


def test_legacy_cursor_rebuilds_to_fetch_notes(delta):
    workspace(delta)
    saved = rs.export_checkpoint(delta.service)
    del saved["details"], delta.service._orchard_cursor
    rs.restore_checkpoint(delta.service, replace(QUERY, workspace=True), saved)
    refreshed = workspace(delta)
    assert refreshed["sync_mode"] == "full" and refreshed["items"][0]["notes"] == "两份"
    delta.pages = [page("cursor-B")]
    assert workspace(delta)["sync_mode"] == "unchanged"


def test_cannot_erase_unrecognized_rule_fields(phone):
    row, = workspace(phone)["items"]
    row, = workspace(phone, details(row, frequency="1"))["items"]
    rule, = phone.rules.values()
    rule["fields"]["FutureSelector"] = {"value": "new", "type": "STRING"}
    assert workspace(phone, details(row, frequency="0")) == CONFLICT
    assert len(phone.writes) == len(phone.linked_writes) == 1


def test_workspace_sources_include_empty_readonly_shared_and_separate_same_name(phone):
    phone.groups[0].color = "#2dAbf9"
    phone.groups.extend([
        RemindersList(id="List/empty", title="采购", record_change_tag="empty-version", color="123456ff"),
        RemindersList(id="List/unknown", title="只读", color="not-a-color"),
        RemindersList(id="List/shared", title="采购", scope="shared", zone_name="shared-zone",
                      zone_owner="private-owner", color="#FF9933"),
    ])
    phone.tasks.append(Reminder(id="Reminder/new", list_id="List/shared", title="共享内容",
                                scope="shared", zone_name="shared-zone", zone_owner="private-owner"))
    result = workspace(phone)
    first, empty, unknown, shared = result["sources"]
    assert len({s["id"] for s in result["sources"]}) == len({s["name"] for s in result["sources"]}) == 4
    assert [s["color"] for s in result["sources"]] == ["#2DABF9", "#123456", "", "#FF9933"]
    assert not any(s["default"] for s in result["sources"])
    assert "private-owner" not in str(result) and "List/empty" not in str(result)
    assert first["writable"] and empty["writable"] and not unknown["writable"] and not shared["writable"]
    assert not unknown["shared"] and shared["shared"]
    assert [s["target"] for s in result["sources"]] == [t["id"] for t in result["targets"]] + ["", ""]
    linked = {r["source_id"]: r for r in result["items"]}
    assert set(linked) == {first["id"], shared["id"]}
    assert linked[first["id"]]["list"] == first["name"]
    assert linked[shared["id"]]["list"] == shared["name"] and "ref" not in linked[shared["id"]]
    assert workspace(phone, dict(CREATE, target=empty["id"])) == CONFLICT
    created = workspace(phone, dict(CREATE, target=empty["target"]))
    assert created["verified"] and any(r["source_id"] == empty["id"] for r in created["items"])


def test_source_id_includes_owner_database_and_account(phone):
    phone.groups.extend(RemindersList(id=PHONE_LIST, title="采购", scope="shared", zone_name="same",
                                     zone_owner=owner) for owner in ("owner-1", "owner-2"))
    sources = workspace(phone)["sources"]
    private, shared1, shared2 = sources
    assert len({s["id"] for s in sources}) == 3
    assert private["writable"] and not shared1["writable"] and not shared2["writable"]
    for kwargs in (dict(account="other@example.invalid"), dict(china=True)):
        others = workspace(phone, **kwargs)["sources"]
        assert {s["id"] for s in others}.isdisjoint(s["id"] for s in sources)
    phone.groups.reverse()
    assert workspace(phone)["sources"] == list(reversed(sources))


def test_rename_preserves_filter_id_but_invalidates_old_authorization(phone):
    source, = workspace(phone)["sources"]
    phone.groups[0].title = "改名后的清单"
    assert workspace(phone, dict(CREATE, target=source["target"])) == CONFLICT
    updated = workspace(phone)
    renamed, = updated["sources"]
    assert renamed["id"] == source["id"] == updated["items"][0]["source_id"]
    assert renamed["name"] == "改名后的清单" and renamed["target"] != source["target"]
    assert workspace(phone, dict(CREATE, target=renamed["target"]))["verified"]
    phone.extra["share"] = {"recordName": "Share/example"}
    readonly, = workspace(phone)["sources"]
    assert readonly["id"] == source["id"] and readonly["shared"] and not readonly["writable"]
    assert not readonly["target"]
    phone.groups.clear()
    assert workspace(phone)["sources"] == []


def test_fast_list_refresh_retains_color_default_and_association(private_discovery):
    cloud = private_discovery
    cloud.identity["fields"].update(Color=dict(type="STRING", value="#22aa33"),
                                    IsDefault=dict(type="INT64", value=1))
    lookup = cloud.raw.lookup

    def current_lists(record_names, zone_id):
        if record_names == [PHONE_LIST]:
            return SimpleNamespace(records=[CKRecord.model_validate(cloud.identity)])
        return lookup(record_names, zone_id)

    cloud.raw.lookup = MagicMock(side_effect=current_lists)
    initial = workspace(cloud)
    cloud.raw.lookup.assert_not_called()
    source, = initial["sources"]
    assert source["default"] and source["color"] == "#22AA33"
    cloud.pages = [page("same")]
    assert workspace(cloud) == dict(initial, sync_mode="unchanged")
    assert cloud.discoveries == 1 and cloud.raw.lookup.call_count == 1
    cloud.identity["fields"]["Color"]["value"] = "#9988aa"
    cloud.identity["fields"]["Name"]["value"] = "更新清单"
    cloud.identity["recordChangeTag"] = "new-version"
    changed = workspace(cloud)
    assert changed["sync_mode"] == "full" and cloud.discoveries == 2
    assert changed["sources"] == [dict(source, name="更新清单", color="#9988AA",
                                       target=changed["targets"][0]["id"])]
    assert changed["items"][0]["source_id"] == source["id"]


def test_mutation_rotations_update_live_session_without_plaintext_persistence(phone, monkeypatch):
    transport = phone.service._raw._client._http
    original = type(transport)._send_mutation_once
    live = transport._session
    live.cookies.set("expired", "old", domain="offline.invalid", path="/")
    live._update_session_data = MagicMock()
    live._save_session_data = MagicMock()

    def send(http, *args, **kwargs):
        assert http._session is not live
        response = original(http, *args, **kwargs)
        http._session.cookies.clear("offline.invalid", "/", "expired")
        http._session.cookies.set("rotated", "new", domain="offline.invalid", path="/")
        return response

    monkeypatch.setattr(type(transport), "_send_mutation_once", send)
    row, = workspace(phone)["items"]
    assert workspace(phone, {**CREATE, **row["ref"], "op": "complete"})["verified"]
    assert "expired" not in live.cookies and live.cookies.get("rotated") == "new"
    live._update_session_data.assert_called_once()
    live._save_session_data.assert_not_called()
    assert len(phone.writes) == 1
