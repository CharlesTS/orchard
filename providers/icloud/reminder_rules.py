"""Read linked rules and compose PyiCloud's typed operations into one atomic edit."""
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import re

from pyicloud.common.cloudkit import CKRecord
from pyicloud.services.reminders._recurrence import (
    INT_SELECTOR_FIELDS, decode_days_of_week, decode_int_selector,
)
from pyicloud.services.reminders.models.domain import RecurrenceFrequency, RecurrenceRule, Reminder

import adapters as a

# 0 = no rule, 1..5 = PyiCloud frequency + 1, 6 = display only.
CUSTOM = 6


def key(rule: RecurrenceRule | None) -> str:
    if rule is None:
        return ""
    return sha256(f"{rule.id}\0{rule.record_change_tag}".encode()).hexdigest()


def simple_fields(record: CKRecord) -> bool:
    # PyiCloud falls back to empty selectors on malformed data. Check the raw
    # fields too before allowing any mutation of the linked rule.
    f = record.fields
    allowed = set(INT_SELECTOR_FIELDS) | {
        "Frequency", "Interval", "OccurrenceCount", "FirstDayOfTheWeek", "DaysOfTheWeek",
        "Imported", "Deleted", "Reminder", "CreationDate", "LastModifiedDate",
    }
    try:
        return (record.recordType == "RecurrenceRule" and not record.deleted
                and not f.get_value("Deleted") and not f.get_value("Imported")
                and set(f.keys()) <= allowed
                and type(f.get_value("Frequency")) is int
                and f.get_value("Frequency") in range(5)
                and f.get_value("Interval") in range(1, 1000)
                and f.get_value("OccurrenceCount") in (None, 0)
                and not decode_days_of_week(f.get_value("DaysOfTheWeek"))
                and not any(decode_int_selector(f.get_value(k)) for k in INT_SELECTOR_FIELDS))
    except (ValueError, TypeError):
        return False


def describe(task: Reminder, rules: list[RecurrenceRule]) -> dict:
    if not rules and not task.recurrence_rule_ids:
        return {}
    custom = {"frequency": CUSTOM, "rule_summary": "自定义重复 · 请在 Apple 设备核对"}
    if len(rules) != 1:
        return custom
    rule = rules[0]
    if (not isinstance(rule, RecurrenceRule) or rule.frequency_invalid or rule.reminder_id != task.id
            or not rule.id.startswith("RecurrenceRule/")
            or task.recurrence_rule_ids != [rule.id.removeprefix("RecurrenceRule/")]):
        return custom
    if (not rule.record_change_tag or rule.occurrence_count or rule.interval > 999
            or rule.days_of_the_week or any(getattr(rule, k) for k in INT_SELECTOR_FIELDS.values())
            or (rule.scope, rule.zone_name, rule.zone_owner) != ("private", "Reminders", None)):
        unit = ("天", "周", "月", "年", "小时")[int(rule.frequency)]
        label = f"每 {rule.interval} {unit}"
        if rule.days_of_the_week:
            label += " · " + "、".join("周" + "日一二三四五六"[d.day_of_the_week-1]
                                       for d in rule.days_of_the_week[:7])
        if rule.occurrence_count:
            label += f" · 共 {rule.occurrence_count} 次"
        return dict(custom, rule_summary=label + " · 自定义")
    return dict(frequency=int(rule.frequency)+1, every=rule.interval, rule_key=key(rule))


def requested(change: dict, task: Reminder, old: RecurrenceRule | None):
    # Older callers always sent an unused notes string. Only the new complete
    # reminder editor contract may replace an existing document.
    if "frequency" not in change:
        if old:
            raise a.Unsupported
        return None
    freq = change["frequency"]
    if (freq not in ("0", "1", "2", "3", "4", "5")
            or not re.fullmatch(r"[1-9][0-9]{0,2}", change["every"])
            or (freq == "0" and change["every"] != "1")):
        raise a.Unsupported
    every = int(change["every"])
    new = RecurrenceFrequency(int(freq)-1) if freq != "0" else None
    if new is not None and (not task.due_date or task.completed
                            or (new == RecurrenceFrequency.HOURLY and task.all_day)):
        raise a.Unsupported
    if old is None and new is None:
        return None
    if old and (old.frequency, old.interval) == (new, every):
        return None
    return Mutation(old, new, every)


@dataclass
class Mutation:
    previous: RecurrenceRule | None
    frequency: RecurrenceFrequency | None
    every: int
    child_id: str = ""
    tag: str = ""

    @property
    def changes_link(self):
        return self.previous is None or self.frequency is None

    @contextmanager
    def compose(self, service, reminder: Reminder):
        """Combine the normal Reminder update with a linked child operation.

        Both upstream writers receive the same real server response. Only the
        combined list reaches raw.modify. The worker is serial per account.
        """
        raw = service._raw
        send = raw.modify

        def parent_write(*, operations, zone_id, **kwargs):
            parent = operations[0].record
            task = reminder.model_copy(deep=True)
            task.id = parent.recordName
            response = None

            def linked_write(*, operations: list, zone_id, **kwargs):
                nonlocal response
                if response is not None or zone_id != parent_zone:
                    raise a.Unsupported
                if self.changes_link:
                    link, child = operations
                    if (link.operationType != "update" or link.record.recordName != task.id
                            or link.record.recordChangeTag != task.record_change_tag):
                        raise a.Unsupported
                    ids = link.record.fields.get_value("RecurrenceRuleIDs")
                    wanted = [] if self.frequency is None else [child.record.recordName.removeprefix("RecurrenceRule/")]
                    if ids != wanted:
                        raise a.Unsupported
                    parent.fields["RecurrenceRuleIDs"] = link.record.fields["RecurrenceRuleIDs"]
                else:
                    child, = operations
                self.child_id = child.record.recordName
                response = send(operations=[*parent_ops, child], zone_id=parent_zone, atomic=True)
                return response

            parent_zone, parent_ops = zone_id, operations
            raw.modify = linked_write
            if self.previous is None:
                model = service.create_recurrence_rule(task, frequency=self.frequency, interval=self.every)
            else:
                model = self.previous.model_copy(deep=True)
                if self.frequency is None:
                    service.delete_recurrence_rule(task, model)
                else:
                    service.update_recurrence_rule(model, frequency=self.frequency, interval=self.every)
            self.tag = model.record_change_tag or ""
            if response is None:
                raise a.Unsupported
            return response

        raw.modify = parent_write
        try:
            yield
        finally:
            raw.modify = send

    def validate(self, payload, parent):
        if not payload.get("atomic") or len(payload["operations"]) < 2:
            raise a.Unsupported
        op = payload["operations"][-1]
        child = op["record"]
        fields = child["fields"]
        if (child["recordType"] != "RecurrenceRule"
                or not self.child_id.startswith("RecurrenceRule/")
                or child["recordName"] != self.child_id
                or fields["Reminder"]["value"]["recordName"] != parent["recordName"]
                or op["operationType"] != ("update" if self.previous else "create")
                or (self.previous and (self.child_id != self.previous.id
                    or child.get("recordChangeTag") != self.previous.record_change_tag))):
            raise a.Unsupported
        if self.frequency is None:
            if fields["Deleted"]["value"] != 1:
                raise a.Unsupported
        elif (fields["Frequency"]["value"] != int(self.frequency)
              or fields["Interval"]["value"] != self.every):
            raise a.Unsupported

    def verified(self, rule: RecurrenceRule | None, task: Reminder) -> bool:
        if not self.tag or (self.previous and self.previous.record_change_tag == self.tag):
            return False
        if self.frequency is None:
            return rule is None and not task.recurrence_rule_ids
        return bool(rule and rule.id == self.child_id and rule.record_change_tag == self.tag
                    and rule.frequency == self.frequency and rule.interval == self.every
                    and describe(task, [rule]).get("frequency") == int(self.frequency)+1)
