"""Read all lists and submit one version-checked change to an eligible list.

A source follows its CloudKit record across renames. Write targets also bind
the current title so a renamed destination requires a fresh preview.
"""

from hashlib import sha256
from itertools import batched
import json
from collections import Counter, defaultdict
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time
import re
from time import monotonic
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pyicloud.common.cloudkit import (
    CKErrorItem, CKRecord, CKTombstoneRecord, CKZoneChangesZoneReq, CKZoneID, CKZoneIDReq,
)
from pyicloud.exceptions import PyiCloudAPIResponseException
from pyicloud.services.reminders._reads import ListDiscoveryState
from pyicloud.services.reminders._protocol import _decode_urgent_presentation_alarms, _merge_resolution_token_map
from pyicloud.services.reminders.exceptions import RemindersApiError, RemindersZoneNotFoundError
from pyicloud.services.reminders.models.domain import Reminder, RemindersList, UrgentPresentationAlarms
from pyicloud.services.reminders.service import RemindersService
from requests import Session

import adapters as a
import reminder_rules as rules
import stages

TARGET = "Orchard 测试清单"
ZONE = CKZoneIDReq(zoneName="Reminders", zoneType="REGULAR_CUSTOM_ZONE")
PRIORITIES = ("0", "1", "5", "9")
MAX_DELTA_PAGES = 16
MAX_READ_PAGES = 512  # Independent per query/zone, not per account.
LOOKUP_BATCH = 50  # Limit the size of each metadata request, never the catalog.
MAX_CACHED = 4 * a.MAX_ITEMS
RECONCILE_SECONDS = 15 * 60
_UNSEEDED = object()
URGENT_OPS = {"urgent_on", "urgent_off"}
URGENT_ASSET = "UrgentPresentationAlarmsAsData"
URGENT_SUM = "UrgentPresentationAlarmsChecksum"


@dataclass
class Snapshot:
    items: list[dict] = field(default_factory=list)
    editable: dict[str, Reminder] = field(default_factory=dict)
    linked_rules: dict[str, rules.RecurrenceRule] = field(default_factory=dict)
    alarm_links: set[str] = field(default_factory=set)
    live: set[str] = field(default_factory=set)
    group: RemindersList | None = None
    edit_only: bool = False
    blocked: str = ""
    targets: list[dict] = field(default_factory=list)
    sources: list[dict] | None = None
    sync_mode: str = ""

    def result(self) -> dict:
        reply = {"status": "ok", "items": self.items, "target": self.group.id if self.group else ""}
        if self.sources is not None:
            reply["sources"] = self.sources
            reply["target"] = ""
        if self.targets:
            reply["targets"] = self.targets
            reply["target"] = ""
        if self.blocked:
            reply["blocked"] = self.blocked
        if self.sync_mode:
            reply["sync_mode"] = self.sync_mode
        return reply


def _private(obj: Reminder | RemindersList) -> bool:
    return (obj.scope, obj.zone_name, obj.zone_owner) == ("private", "Reminders", None)


def _permission(service: RemindersService, group: RemindersList, *, record=None) -> str:
    # A shared list owned by this user can still appear in the private database.
    # The domain object omits CloudKit share metadata, so inspect the original.
    if not _private(group):
        return "shared"
    if not group.record_change_tag or not group.id.startswith("List/"):
        return "permissions"
    if record is None:
        records = service._raw.lookup(record_names=[group.id], zone_id=ZONE).records
        if len(records) != 1 or not isinstance(records[0], CKRecord):
            return "permissions"
        record = records[0]
    rec = record
    if (rec.recordName != group.id or rec.recordType != "List"
            or (rec.zoneID and (rec.zoneID.zoneName != ZONE.zoneName or rec.zoneID.ownerRecordName
                                or rec.zoneID.zoneType not in (None, ZONE.zoneType)))
            or rec.recordChangeTag != group.record_change_tag or rec.deleted
            or rec.fields.get_value("Name") != group.title or rec.fields.get_value("Deleted")
            or rec.fields.get_value("IsGroup")):
        return "permissions"
    if (rec.share or rec.participants or rec.owner or rec.currentUserParticipant
            or rec.publicPermission or rec.stableUrl or rec.shortGUID
            or any("share" in key.lower() and rec.fields.get_value(key) for key in rec.fields.keys())):
        return "shared"
    if (rec.fields.get_value("SortingStyle") == "manual"
            and rec.fields.get_value("ReminderIDsAsset") is not None):
        # PyiCloud appends an ID on creation. An existing Reminder can be
        # patched independently, without modifying List or uploading an asset.
        return "order"
    return ""


def _simple(task: Reminder) -> bool:
    return (_private(task) and task.id.startswith("Reminder/") and bool(task.record_change_tag)
            and not any((
                task.deleted, task.desc, task.undecodable_text_fields, task.start_date,
                task.priority, task.flagged, task.alarm_ids, task.hashtag_ids, task.attachment_ids,
                task.recurrence_rule_ids, task.parent_reminder_id, task.early_reminders, task.urgent,
            )))


def _source_id(query: a.Query, group: RemindersList) -> str:
    # Shared zones belonging to different owners may reuse the same record name.
    # Never expose the owner's routing identifier in the visible catalog.
    identity = (query.account.casefold(), query.china, "reminder", group.scope,
                group.zone_name, group.zone_owner, group.id)
    return sha256(json.dumps(identity).encode()).hexdigest()


def _color(value: str | None) -> str:
    # Unknown palette identifiers are left for the UI's fallback color.
    match = re.fullmatch(r"#?([0-9a-fA-F]{6})(?:[0-9a-fA-F]{2})?", (value or "").strip())
    return "#" + match[1].upper() if match else ""


@stages.phase("permissions")
def _sources(service, groups, query, discovered=(), *, fast=False) -> list[dict]:
    # Reuse the full discovery records or look up small, serial batches.
    # A partial response cannot be used to authorize the next delta.
    names = [g.id for g in groups if _private(g) and g.id.startswith("List/")]
    records = discovered
    if names and Counter(r.recordName for r in records) != Counter(names):
        records = []
        for chunk in batched(names, LOOKUP_BATCH):
            page = service._raw.lookup(record_names=list(chunk), zone_id=ZONE).records
            if len(page) != len(chunk):
                raise a.Unsupported
            records.extend(page)
    counts = Counter(r.recordName for r in records if isinstance(r, CKRecord))
    by_name = {r.recordName: r for r in records
               if isinstance(r, CKRecord) and counts[r.recordName] == 1}
    titles = Counter(a.clean(g.title, "未命名清单") for g in groups)
    reserved = set(titles)
    sources = []
    seen = set()
    for g in groups:
        sid = _source_id(query, g)
        if not g.id or sid in seen:
            raise a.Unsupported
        seen.add(sid)
        name = a.clean(g.title, "未命名清单")
        if titles[name] > 1:
            name += " · " + sid[:6]
            while name in reserved:
                name += "·"
            reserved.add(name)
        record = by_name.get(g.id) if _private(g) else None
        # A revoked/renamed read-only list would not change the writable
        # target set. Validate its cached identity independently as well.
        if fast and _private(g) and (
                not record or record.recordType != "List" or record.deleted
                or record.recordChangeTag != g.record_change_tag
                or record.fields.get_value("Name") != g.title
                or record.fields.get_value("Deleted") or record.fields.get_value("IsGroup")):
            stages.count("scope_changed")
            raise _Reconcile
        reason = _permission(service, g, record=record) if record else (
            "shared" if g.scope == "shared" else "permissions")
        token = ""
        if reason in ("", "order"):
            key = "\0".join((query.account.casefold(), str(query.china), g.id, g.title))
            if reason == "order":
                key += "\0edit-only"
            token = sha256(key.encode()).hexdigest()
        # Fast discovery restores identity from the checkpoint, then reads
        # live private metadata from the existing batch permission lookup.
        fields = record.fields if record and record.recordType == "List" else None
        color = fields.get_value("Color") if fields else None
        default = bool(fields and (fields.get_value("IsDefault") == 1
                                   or fields.get_value("IsDefaultList") == 1))
        sources.append(dict(id=sid, name=name, target=token if not reason else "", writable=not reason,
                            shared=g.scope == "shared" or reason == "shared", default=default,
                            color=_color(color if isinstance(color, str) else g.color)))
        if reason:
            sources[-1]["restriction"] = reason
        if reason == "order":
            sources[-1]["edit_target"] = token
    return sources


def _edit_target(source: dict) -> str:
    return source.get("edit_target") or source["target"]


def _notes(text: str) -> str:
    if len(text) > 4000 or any((ord(c) < 32 and c not in "\r\n\t") or 127 <= ord(c) <= 159 for c in text):
        raise a.Unsupported
    return text


def _record_reason(task: Reminder, *, linked=False) -> str:
    if not _private(task) or not task.id.startswith("Reminder/") or task.deleted:
        return "identity"
    if not task.record_change_tag:
        return "version"
    # Never allow a blank editor to replace a document PyiCloud could not decode.
    if task.server_title is None or task.server_desc is None or task.undecodable_text_fields:
        return "document"
    if len(task.desc) > 4000:
        return "notes_limit"
    if task.recurrence_rule_ids and (not linked or task.completed):
        return "recurrence"
    if task.parent_reminder_id:
        return "subtask"
    if task.attachment_ids or task.hashtag_ids:
        return "linked"
    if task.urgent is not None and not isinstance(task.urgent, UrgentPresentationAlarms):
        return "document"
    return ""


def _urgent_state(task: Reminder) -> int:
    # A checksum-only PyiCloud object has enabled=False by default. That
    # default says nothing about the alarm. Never fetch assets on list reads.
    alarm = task.urgent
    if alarm is None:
        return 0
    if (not isinstance(alarm, UrgentPresentationAlarms) or "enabled" not in alarm.model_fields_set
            or not alarm.person_id):
        return 2
    return int(alarm.enabled)


def _alarm_config(service, record):
    """Only on an explicit toggle. Never persist the per-account person ID."""
    asset = record.fields.get_value(URGENT_ASSET)
    if asset is None:
        return None
    data = asset.downloadedData
    if data is None:
        if not asset.downloadURL or not asset.downloadURL.startswith("https://"):
            return None
        data = service._raw.download_asset_bytes(asset.downloadURL)
    try:
        # Upstream decodes just the first account. Do not replace compound
        # documents or interpret a default False as an explicit disabled flag.
        doc = json.loads(data)
        accounts = doc.get("account") if isinstance(doc, dict) else None
        if (not isinstance(accounts, list) or len(accounts) != 1 or not isinstance(accounts[0], dict)
                or type(accounts[0].get("isEnabled")) is not bool
                or not isinstance(accounts[0].get("personID"), str)):
            return None
        alarm = _decode_urgent_presentation_alarms(data)
        return alarm if alarm.person_id else None
    except (ValueError, TypeError):
        return None


def _alarm_identity(service, parent, current, snapshot):
    if current.urgent is not None:
        config = _alarm_config(service, parent)
        return config.person_id if config else None
    # Only existing, validated personal rows from this request may seed an
    # alarm. Never use account input, a shared list or a cached identifier.
    candidates = sorted((r for r in snapshot.editable.values() if r.urgent is not None),
                        key=lambda r: not bool(r.urgent.person_id))[:3]
    if not candidates:
        return None
    records = service._raw.lookup(record_names=[r.id for r in candidates], zone_id=ZONE).records
    for rec in records:
        if (not isinstance(rec, CKRecord) or rec.deleted or rec.recordType != "Reminder"
                or rec.share or rec.owner or rec.participants or rec.currentUserParticipant
                or (rec.zoneID and (rec.zoneID.zoneName != ZONE.zoneName or rec.zoneID.ownerRecordName))):
            continue
        old = snapshot.editable.get(rec.recordName)
        if (not old or old not in candidates or old.record_change_tag != rec.recordChangeTag
                or old.urgent is None or old.list_id != service._mapper.record_to_reminder(
                    rec, download_assets=False).list_id):
            continue
        config = _alarm_config(service, rec)
        if config:
            return config.person_id
    return None


def _ordinary(task: Reminder, *, linked=False) -> bool:
    return not _record_reason(task, linked=linked)


class _Reconcile(Exception):
    """Discard a partial delta and rediscover the complete workspace once."""


@dataclass(repr=False)
class _Entry:
    list_id: str
    parent: str | None
    version: str | None
    row: dict
    has_notes: bool = False


@dataclass(repr=False)
class _Cursor:
    """Private zone projection. Note text stays out of persisted checkpoints."""
    scope: tuple
    window: tuple[date, date]
    token: str
    expires: float
    origin: float = field(default_factory=a.wall_time)
    entries: dict[str, _Entry] = field(default_factory=dict)
    linked: set[str] = field(default_factory=set)
    lists_covered: bool = False

    notes: dict[str, str] = field(default_factory=dict)

    def store(self, task: Reminder, wide: a.Query, detail=None) -> None:
        row = a.reminder_item(task, "", wide)
        if row is not None:
            detail = detail or {}
            self.notes.pop(task.id, None)
            if task.desc:
                self.notes[task.id] = task.desc
            reason = _record_reason(task, linked=bool(detail.get("rule_key")))
            if task.urgent is not None:
                row["urgent"] = _urgent_state(task)
            if reason:
                row["restriction"] = reason
            self.entries[task.id] = _Entry(
                task.list_id, task.parent_reminder_id,
                None if reason else task.record_change_tag,
                {**row, "priority": task.priority, **detail}, bool(task.desc),
            )

    def project(self, service, targets: dict[str, dict]) -> list[dict]:
        start, end = (day.isoformat() for day in self.window)
        # Restore only visible notes missing after a restart. Never mix a
        # newer document with metadata from an earlier checkpoint.
        missing = [rid for rid, e in self.entries.items() if e.has_notes and rid not in self.notes
                   and (not e.row["date"] or start <= e.row["date"] < end)]
        for i in range(0, len(missing), 100):
            names = missing[i:i+100]
            records = service._raw.lookup(record_names=names, zone_id=ZONE).records
            if len(records) != len(names):
                raise _Reconcile
            for rec in records:
                if (not isinstance(rec, CKRecord) or rec.recordName not in names
                        or rec.recordName in self.notes or rec.recordType != "Reminder"):
                    raise _Reconcile
                e = self.entries[rec.recordName]
                task = service._mapper.record_to_reminder(rec, download_assets=False)
                if (not e.version or task.record_change_tag != e.version or task.list_id != e.list_id
                        or task.deleted or not task.desc):
                    raise _Reconcile
                self.notes[rec.recordName] = task.desc
        parents = {entry.parent for entry in self.entries.values() if entry.parent}
        rows = []
        for rid, entry in self.entries.items():
            day = entry.row["date"]
            if day and not start <= day < end:
                continue
            if len(rows) >= a.MAX_ITEMS:
                raise a.LimitExceeded
            source = targets[entry.list_id]
            row = {**entry.row, "list": source["name"], "source_id": source["id"]}
            if entry.has_notes:
                row["notes"] = self.notes[rid]
            if rid in parents:
                row["restriction"] = "parent"
            elif rid in self.linked:
                row.setdefault("restriction", "linked")
            elif entry.version:
                row["ref"] = {"id": rid, "version": entry.version, "target": _edit_target(source)}
            else:
                row.setdefault("restriction", "unverified")
            rows.append(row)
        return rows


def export_checkpoint(service: RemindersService) -> dict | None:
    state = vars(service).get("_orchard_cursor")
    if not isinstance(state, _Cursor):
        return None
    # A zone delta can move an off-screen reminder into view or change a parent.
    # Keep the minimal projection, never the library's full records.
    return dict(details=1, groups=[list(group) for group in state.scope[3]], token=state.token, origin=state.origin,
                lists_covered=state.lists_covered,
                linked=sorted(state.linked),
                entries={rid: [e.list_id, e.parent, e.version, e.row, e.has_notes]
                         for rid, e in state.entries.items()})


def restore_checkpoint(service: RemindersService, query: a.Query, checkpoint: dict) -> None:
    try:
        if checkpoint.get("details") != 1:
            stages.count("invalid_checkpoint")
            return
        if len(checkpoint["groups"]) > a.MAX_COLLECTIONS:
            stages.count("invalid_checkpoint")
            return
        groups = tuple(tuple(g) for g in checkpoint["groups"])
        scope = (query.account.lower(), query.china, query.zone, groups)
        origin, token = checkpoint["origin"], checkpoint["token"]
        if not a.valid_origin(origin) or not isinstance(token, str) or not token:
            stages.count("expired" if not a.valid_origin(origin) else "invalid_checkpoint")
            return
        state = _Cursor(scope, (query.start, query.end), token,
                        monotonic() + RECONCILE_SECONDS, origin)
        state.lists_covered = checkpoint.get("lists_covered") is True
        state.linked = set(checkpoint["linked"])
        targets = {g[0] for g in groups if g[6]}
        if len(checkpoint["entries"]) > MAX_CACHED:
            return
        for rid, fields in checkpoint["entries"].items():
            entry = _Entry(*fields)
            if entry.row.get("restriction") == "urgent":
                # Alpha 13.3 dropped the version for otherwise ordinary rows.
                stages.count("invalid_checkpoint")
                return
            if (entry.list_id not in targets or any(not isinstance(entry.row.get(k), str)
                    for k in ("title", "date", "time"))):
                return
            state.entries[rid] = entry
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError):
        stages.count("invalid_checkpoint")
        return
    service._orchard_cursor = state


@stages.phase("delta")
def _advance(service: RemindersService, state: _Cursor, targets: dict[str, dict],
             wide: a.Query) -> bool:
    """Read all record types: iter_changes() drops links and the final page token.

    The caller detaches state before the first request and publishes it again
    only after all pages AND non-private lists have been validated.
    """
    seen = {state.token}
    changed = False
    for _ in range(MAX_DELTA_PAGES):
        request = CKZoneChangesZoneReq(
            zoneID=CKZoneID(zoneName=ZONE.zoneName, zoneType=ZONE.zoneType),
            syncToken=state.token, reverse=False,
        )
        pages = service._raw.changes(zone_req=request, results_limit=200).zones
        if len(pages) != 1:
            raise _Reconcile
        page = pages[0]
        if (page.zoneID.zoneName != ZONE.zoneName or page.zoneID.ownerRecordName
                or page.zoneID.zoneType not in (None, ZONE.zoneType)
                or not page.syncToken or "records" not in page.model_fields_set
                or (page.syncToken in seen and (
                    page.moreComing or page.records or page.syncToken != state.token))):
            raise _Reconcile
        for record in page.records:
            changed = True
            if isinstance(record, CKErrorItem):
                raise _Reconcile
            if not record.recordName.startswith("Reminder/"):
                stages.count("list_changed" if record.recordName.startswith("List/") else "linked")
                raise _Reconcile
            if record.zoneID and (record.zoneID.zoneName != ZONE.zoneName
                                  or record.zoneID.ownerRecordName):
                raise _Reconcile
            if isinstance(record, CKTombstoneRecord):
                state.entries.pop(record.recordName, None)
                state.notes.pop(record.recordName, None)
                continue
            if not isinstance(record, CKRecord) or record.recordType != "Reminder":
                raise _Reconcile
            if record.deleted or record.fields.get_value("Deleted"):
                state.entries.pop(record.recordName, None)
                state.notes.pop(record.recordName, None)
                continue
            task = service._mapper.record_to_reminder(record, download_assets=False)
            if (task.list_id not in targets or not task.record_change_tag
                    or not record.fields.get_value("TitleDocument")):
                raise _Reconcile
            if task.recurrence_rule_ids or (task.id in state.entries and state.entries[task.id].row.get("frequency")):
                stages.count("linked")
                raise _Reconcile
            state.store(task, wide)
            if len(state.entries) > MAX_CACHED:
                raise _Reconcile
        state.token = page.syncToken
        if not page.moreComing:
            if changed and any(count > a.MAX_ITEMS for count in
                               Counter(entry.list_id for entry in state.entries.values()).values()):
                raise _Reconcile
            return changed
        seen.add(state.token)
    raise _Reconcile


@stages.phase("delta")
def _checkpoint(service: RemindersService, scope: tuple, window: tuple) -> _Cursor | None:
    # Take the checkpoint BEFORE fetching records. A concurrent change can be
    # replayed by id on the next refresh, but cannot fall between two reads.
    try:
        token = service._raw.current_sync_token(zone_id=ZONE)
    except PyiCloudAPIResponseException as exc:
        if str(exc.code) not in {"400", "404", "410"}:
            raise
        return None
    if not isinstance(token, str) or not token:
        return None
    return _Cursor(scope, window, token, monotonic() + RECONCILE_SECONDS)


def _refresh(service: RemindersService, query: a.Query, previous: _Cursor | None) -> Snapshot:
    try:
        return _snapshot(service, query, {}, refresh=True, previous=previous)
    except _Reconcile:
        stages.count("reconcile")
        return _snapshot(service, query, {}, refresh=True)


@stages.phase("discovery")
def _lists(service, reuse_records, seed_window):
    # In the locked PyiCloud release, private discovery maps complete List
    # records before discarding their share metadata. Observe that mapping on
    # this single worker only. Writes always do an independent fresh lookup.
    records = []
    seed = _UNSEEDED
    reads = vars(service).get("_reads")
    hook = "_iter_zone_change_pages"
    original = getattr(reads, hook, None) if reuse_records else None
    if original is not None:
        def capture(**kwargs):
            nonlocal seed
            # Only a token taken before the private list scan also covers
            # changes racing with that scan. Alpha 7 cursors lack this proof.
            if seed is _UNSEEDED and seed_window and kwargs.get("desired_record_types") == ["List"]:
                seed = _checkpoint(service, (), seed_window)
            for zone in original(**kwargs):
                if (kwargs.get("desired_record_types") == ["List"] and not kwargs.get("desired_keys")
                        and zone.zoneID.zoneName == ZONE.zoneName and not zone.zoneID.ownerRecordName):
                    for record in zone.records:
                        if (isinstance(record, CKRecord) and record.recordType == "List"
                                and not record.deleted and len(records) <= a.MAX_COLLECTIONS):
                            records.append(record)
                yield zone
        setattr(reads, hook, capture)
    try:
        groups = []
        for i, group in enumerate(service.lists()):
            if i >= a.MAX_COLLECTIONS:
                raise a.LimitExceeded
            if not group.deleted and not group.is_group:
                groups.append(group)
        return groups, records, seed
    finally:
        if original is not None:
            setattr(reads, hook, original)


@stages.phase("discovery")
def _known_lists(service, previous):
    """Skip replaying private list history. Check current shares separately.

    The caller batch-validates all known private IDs, then must consume the
    complete unfiltered private delta before publishing. A List change,
    tombstone, incomplete reply or stale token invalidates this whole plan.
    """
    groups = []
    try:
        for rid, scope, zone, owner, title, version, _ in previous.scope[3]:
            if scope == "private":
                group = RemindersList(id=rid, title=title, scope=scope, zone_name=zone,
                                      zone_owner=owner, record_change_tag=version)
                if not _private(group) or not rid.startswith("List/"):
                    raise _Reconcile
                groups.append(group)
    except (TypeError, ValueError) as exc:
        raise _Reconcile from exc
    if not groups or len(groups) > a.MAX_COLLECTIONS:
        raise _Reconcile
    state = ListDiscoveryState()
    for group in service._reads._shared_lists(routing_only=False, state=state):
        if not group.deleted and not group.is_group:
            groups.append(group)
        if len(groups) > a.MAX_COLLECTIONS:
            raise a.LimitExceeded
    if not state.complete:
        raise a.Unsupported
    return groups


class _PagedReads:
    """Keep PyiCloud's mappers, routing and native continuations.

    The pinned client can silently accept empty /changes envelopes and loop
    indefinitely on repeated tokens. Reject those before yielding partial data.
    Only the single worker's read calls use this wrapper.
    """

    def __init__(self, client):
        self.client = client
        self.markers: set[str] = set()

    def __getattr__(self, name):
        return getattr(self.client, name)

    def _next(self, previous, marker):
        if not previous:
            self.markers.clear()
        if marker:
            if marker in self.markers:
                raise a.Unsupported
            if len(self.markers) >= MAX_READ_PAGES:
                raise a.LimitExceeded
            self.markers.add(marker)

    def zones_list(self):
        response = self._request(self.client.zones_list)
        if "zones" not in response.model_fields_set:
            raise a.Unsupported
        if len(response.zones) > a.MAX_COLLECTIONS:
            raise a.LimitExceeded
        return response

    def _request(self, method, **kwargs):
        try:
            return method(**kwargs)
        except RemindersApiError as exc:
            if isinstance(exc.payload, dict) and "retry_after" in exc.payload:
                raise a.LimitExceeded from exc
            raise
        except PyiCloudAPIResponseException as exc:
            # Shared discovery normally falls back to changes when query is
            # unsupported. Do not start a second scan for rate limits/outages.
            status = str(exc.response.status_code if exc.response is not None else exc.code)
            if status == "429":
                raise a.LimitExceeded from exc
            if status.startswith("5") or status == "408":
                raise ConnectionError from exc
            raise

    def query(self, **kwargs):
        page = self._request(self.client.query, **kwargs)
        if "records" not in page.model_fields_set:
            raise a.Unsupported
        self._next(kwargs.get("continuation"), page.continuationMarker)
        return page

    def changes(self, *, zone_req, **kwargs):
        # Incremental reads have their own stricter validation and recovery.
        if zone_req.desiredRecordTypes != ["List"]:
            return self.client.changes(zone_req=zone_req, **kwargs)
        response = self._request(self.client.changes, zone_req=zone_req, **kwargs)
        if len(response.zones) != 1:
            raise a.Unsupported
        page = response.zones[0]
        if ("records" not in page.model_fields_set or not page.syncToken
                or page.zoneID.zoneName != zone_req.zoneID.zoneName
                or page.zoneID.ownerRecordName != zone_req.zoneID.ownerRecordName):
            raise a.Unsupported
        self._next(zone_req.syncToken, page.syncToken)
        return response


@stages.phase("mapping")
def _snapshot(service: RemindersService, query: a.Query, owned: dict[str, str],
              selected: str = "", **options) -> Snapshot:
    # PyiCloud's read helpers resolve both clients lazily. Always restore them
    # before a write, a subsequent request or a retry after a failed page.
    clients = {k: vars(service)[k] for k in ("_raw", "_shared_raw") if k in vars(service)}
    try:
        for name, client in clients.items():
            setattr(service, name, _PagedReads(client))
        return _read_snapshot(service, query, owned, selected, **options)
    finally:
        for name, client in clients.items():
            setattr(service, name, client)


def _read_snapshot(service: RemindersService, query: a.Query, owned: dict[str, str],
                   selected: str = "", *, verify_id: str = "", target_only: bool = False,
                   refresh: bool = False, previous: _Cursor | None = None) -> Snapshot:
    snap = Snapshot(sync_mode="full" if query.workspace else "")
    window = (query.start, query.end)
    if previous:
        if previous.scope[:3] != (query.account.lower(), query.china, query.zone):
            stages.count("scope_changed")
            previous = None
        elif previous.expires <= monotonic() or not a.valid_origin(previous.origin):
            stages.count("expired")
            previous = None
    # An interrupted PyiCloud iterator leaves the routing snapshot uncommitted.
    # Retry discovery before accepting a restored checkpoint in this worker.
    routing_complete = (vars(service).get("_discovery_order")
                        == vars(service).get("_committed_discovery_order"))
    fast = bool(refresh and previous and previous.lists_covered and routing_complete)
    seed = _UNSEEDED
    if fast:
        groups, discovered = _known_lists(service, previous), ()
    else:
        if refresh:
            stages.count("list_scan")
        groups, discovered, seed = _lists(service, refresh and query.workspace,
                                         window if refresh and previous is None else None)
    candidates = [g for g in groups if a.clean(g.title, "") == TARGET]
    targets = {}
    if query.workspace:
        # PyiCloud suppresses some shared-zone errors. An incomplete discovery
        # cannot prove a list was removed, nor authorize a write.
        if vars(service).get("_discovery_order") != vars(service).get("_committed_discovery_order"):
            raise a.Unsupported
        snap.sources = _sources(service, groups, query, discovered, fast=fast)
        targets = {g.id: source for g, source in zip(groups, snap.sources, strict=True)
                   if _edit_target(source)}
        if fast and not targets:
            stages.count("scope_changed")
            raise _Reconcile
        snap.targets = [dict(id=t["target"], name=t["name"]) for t in targets.values() if t["writable"]]
        snap.group = next((g for g in groups if _private(g) and g.id in targets
                           and _edit_target(targets[g.id]) == selected), None)
        snap.edit_only = bool(snap.group and targets[snap.group.id].get("edit_target"))
    elif len(candidates) != 1:
        snap.blocked = "duplicate" if candidates else "missing"
    # PyiCloud skips inaccessible shared zones. Never assume uniqueness after a partial discovery.
    elif (service._discovery_order != service._committed_discovery_order
          or candidates[0].title != TARGET):
        snap.blocked = "permissions"
    else:
        snap.blocked = _permission(service, candidates[0])
        if not snap.blocked:
            snap.group = candidates[0]

    state = None
    reuse = False
    if refresh and targets:
        wide = replace(query, start=date.min, end=date.max)
        scope = (query.account.lower(), query.china, query.zone, tuple(
            (g.id, g.scope, g.zone_name, g.zone_owner, g.title, g.record_change_tag,
             _private(g) and g.id in targets and (targets[g.id].get("restriction") or True)) for g in groups
        ))
        if previous and previous.scope != scope:
            stages.count("scope_changed")
            if fast:
                raise _Reconcile
        if previous and previous.scope == scope:
            try:
                changed = _advance(service, previous, targets, wide)
            except RemindersZoneNotFoundError:
                raise
            except RemindersApiError as exc:
                if isinstance(exc.payload, dict) and "retry_after" in exc.payload:
                    raise a.LimitExceeded from exc
                if "CHANGE_TOKEN_EXPIRED" in str(exc.payload):
                    stages.count("token_rejected")
                raise _Reconcile from exc
            except PyiCloudAPIResponseException as exc:
                if str(exc.code) not in {"400", "404", "410"}:
                    raise
                stages.count("token_rejected")
                raise _Reconcile from exc
            except (ValueError, TypeError, OverflowError) as exc:
                raise _Reconcile from exc
            snap.sync_mode = "delta" if changed or previous.window != window else "unchanged"
            if fast:
                stages.count("list_delta")
            # An Alpha 7 token predates the fresh scan. A complete delta
            # with the same scope also covers changes during that scan.
            if discovered:
                previous.lists_covered = True
            state, reuse = previous, True
            state.window = window
            snap.items = state.project(service, targets)
        else:
            if seed is _UNSEEDED:
                state = _checkpoint(service, scope, window)
            elif seed is not None:
                state = seed
                state.scope = scope
                state.lists_covered = bool(discovered)
            if not state:
                stages.count("no_revision")

    for index, group in enumerate(groups):
        source = snap.sources[index] if snap.sources is not None else None
        # Before changing an existing record, only its own list can supply
        # the task and linked records. Discovery/permissions still cover all
        # groups. The post-write snapshot reconciles every list as usual.
        if target_only and group is not snap.group:
            continue
        target = targets.get(group.id) if _private(group) else None
        if reuse and target:
            continue
        if reuse:  # Shared/readonly lists never use the private zone checkpoint.
            stages.count("readonly")
            snap.sync_mode = "delta"
        with stages.phase("full"):
            batch = service.list_reminders(
                list_id=group, include_completed=True, download_assets=False, max_reminders=a.MAX_ITEMS + 1,
            )
        if len(batch.reminders) > a.MAX_ITEMS:
            raise a.LimitExceeded
        parents = {r.parent_reminder_id for r in batch.reminders}
        protected = set(parents)
        by_task = defaultdict(list)
        for rule in batch.recurrence_rules.values():
            by_task[rule.reminder_id].append(rule)
        editable = bool(target) if query.workspace else group is snap.group
        if editable:
            links = [batch.attachments, batch.hashtags]
            if query.workspace:
                snap.alarm_links.update(alarm.reminder_id for alarm in batch.alarms.values())
            else:
                links.extend([batch.alarms, batch.recurrence_rules])
            for linked in links:
                protected.update(obj.reminder_id for obj in linked.values())
                if state and target:
                    state.linked.update(obj.reminder_id for obj in linked.values())
        for task in batch.reminders:
            detail = rules.describe(task, by_task[task.id]) if query.workspace else {}
            linked = bool(detail.get("rule_key"))
            if detail and not linked:
                protected.add(task.id)
                if state and target:
                    state.linked.add(task.id)
            if linked and target:
                snap.linked_rules[task.id] = by_task[task.id][0]
            if editable and not task.deleted:
                if task.id in snap.live or task.list_id != group.id:
                    raise a.Unsupported
                snap.live.add(task.id)
                if state and target:
                    if len(state.entries) >= MAX_CACHED:
                        stages.count("oversized")
                        state = None
                    else:
                        state.store(task, wide, detail)
            row = a.reminder_item(task, source["name"] if source else a.clean(group.title, "未命名清单"), query)
            if row is None:
                # list_reminders already fetched all dates. Verify an item moved
                # outside the visible window without exposing off-screen rows.
                if (target and task.id == verify_id and task.id not in protected
                        and group is snap.group and _ordinary(task, linked=linked)):
                    snap.editable[task.id] = task
                continue
            if source is not None:
                row["source_id"] = source["id"]
                row["priority"] = task.priority
                if task.urgent is not None:
                    row["urgent"] = _urgent_state(task)
                row.update(detail)
                if task.desc:
                    row["notes"] = task.desc
            if len(snap.items) >= a.MAX_ITEMS:
                raise a.LimitExceeded
            if editable and task.list_id == group.id and task.id not in protected:
                if target and _ordinary(task, linked=linked):
                    snap.editable[task.id] = task
                    row["ref"] = {"id": task.id, "version": task.record_change_tag,
                                  "target": _edit_target(target)}
                elif not query.workspace and owned.get(task.id) == task.record_change_tag and _simple(task):
                    snap.editable[task.id] = task
                    row["ref"] = {"id": task.id, "version": task.record_change_tag}
            if source and "ref" not in row:
                row["restriction"] = (
                    source.get("restriction", "permissions") if not target
                    else "parent" if task.id in parents
                    else _record_reason(task, linked=linked) or "linked"
                )
            snap.items.append(row)

    snap.items.sort(key=lambda row: (row["date"], row["time"], row["title"]))
    if state:
        service._orchard_cursor = state
    return snap


def _due(
    day: str, clock: str, query: a.Query, *, moving: bool = False,
) -> tuple[datetime | None, bool, str | None]:
    if not day and not clock:
        return None, False, None
    try:
        parsed = date.fromisoformat(day)
        if parsed.isoformat() != day or (not moving and not query.start <= parsed < query.end):
            raise a.Unsupported
        if not clock:
            return datetime.combine(parsed, time.min, UTC), True, None
        if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", clock):
            raise a.Unsupported
        moment = datetime.combine(parsed, time.fromisoformat(clock), query.zone)
        zone = getattr(query.zone, "key", "UTC" if query.zone == UTC else None)
        # Ambiguous and nonexistent local wall times both have differing fold offsets.
        if not zone or moment.utcoffset() != moment.replace(fold=1).utcoffset():
            raise a.Unsupported
        moment.astimezone(UTC)  # Check representability before dispatch.
        return moment, False, zone
    except (TypeError, ValueError, OverflowError) as exc:
        raise a.Unsupported from exc


def _priority(change: dict, default: int = 0) -> int:
    value = change.get("priority", str(default))
    if value not in PRIORITIES:
        raise a.Unsupported
    return int(value)


def _edit(task: Reminder, change: dict, query: a.Query, alarm_links: set[str]) -> list[str]:
    """Mutate the private copy only. A full editor submission is not a field mask."""
    shown = a.reminder_item(task, "", query)
    if not shown or change["end"] or str(task.priority) not in PRIORITIES:
        raise a.Unsupported
    keys = []
    # The UI normalizes whitespace and only shows minute precision. An unchanged
    # value must preserve the original CRDT document and exact timestamp.
    if change["title"] != shown["title"]:
        task.title = change["title"]
        keys.append("TitleDocument")
    if "frequency" in change and _notes(change["notes"]) != task.desc:
        task.desc = change["notes"]
        keys.append("NotesDocument")
    priority = _priority(change, task.priority)
    if priority != task.priority:
        task.priority = priority
        keys.append("Priority")
    if (change["date"], change["time"]) == (shown["date"], shown["time"]):
        return keys

    # Alarm nonces refer to due-date conflict counters. Retargeting them needs
    # additional records. Do not silently break an alarm or drop a start date.
    if task.alarm_ids or task.id in alarm_links or task.early_reminders or task.start_date:
        raise a.Unsupported
    due, all_day, zone = _due(change["date"], change["time"], query, moving=True)
    if task.due_date and not task.all_day:
        if not task.time_zone:  # floating times cannot be reconstructed from local display
            raise a.Unsupported
        try:
            ZoneInfo(task.time_zone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise a.Unsupported from exc
        if due and zone:
            # The display and submitted clock are local. Keep the original zone
            # on the remote record, with the new instant encoded by PyiCloud.
            zone = task.time_zone
            due = due.replace(second=task.due_date.second, microsecond=task.due_date.microsecond)
    for name, attr, value in (("DueDate", "due_date", due), ("AllDay", "all_day", all_day),
                              ("TimeZone", "time_zone", zone)):
        if getattr(task, attr) != value:
            setattr(task, attr, value)
            keys.append(name)
    return keys


def _merge_tokens(existing: str | None, keys: list[str]) -> str:
    """Reject damaged counters instead of letting PyiCloud silently reset them."""
    names = [key[0].lower() + key[1:] for key in keys]
    if existing is not None:
        try:
            tokens = json.loads(existing)["map"]
        except (TypeError, ValueError, KeyError) as exc:
            raise a.Unsupported from exc
        if not isinstance(tokens, dict):
            raise a.Unsupported
        for name in names:
            if name in tokens:
                token = tokens[name]
                if (not isinstance(token, dict) or type(token.get("counter")) is not int
                        or token["counter"] < 0):
                    raise a.Unsupported
    return _merge_resolution_token_map(existing, names)


def _restrict_fields(fields: dict, keys: list[str], tokens: str) -> dict:
    """Filter PyiCloud's generic update to the exact prevalidated field mask."""
    result = {key: fields[key] for key in keys}
    result["ResolutionTokenMap"] = {"type": "STRING", "value": tokens}
    return result


@contextmanager
def _single_dispatch(service: RemindersService, group: RemindersList, change: dict,
                     *, keys: list[str] | None = None, tokens: str | None = None, mutation=None):
    """Use PyiCloud's own single-dispatch transport only for the authorized mutation."""
    raw = service._raw
    transport = raw._client._http
    post, upload, post_bytes = transport.post, raw.upload_asset, transport.post_bytes
    sent = False

    toggling = change["op"] in URGENT_OPS
    uploading = uploaded = False

    def send_asset(url, data, **kwargs):
        if not uploading:
            raise a.Unsupported
        # The reserved HTTPS URL is self-authorizing. Never send account
        # cookies or web authentication headers to asset storage.
        with Session() as ephemeral:
            ephemeral.trust_env = False
            ephemeral.max_redirects = 0
            isolated = copy(transport)
            isolated._session = ephemeral
            return type(transport).post_bytes(isolated, url, data, **kwargs)

    def guarded_upload(**kwargs):
        nonlocal uploading, uploaded
        if (not toggling or sent or uploading or uploaded or kwargs.get("record_type") != "Reminder"
                or kwargs.get("field_name") != URGENT_ASSET or kwargs.get("zone_id") != ZONE
                or kwargs.get("record_name") != change["id"]):
            raise a.Unsupported
        uploading = True
        try:
            receipt = upload(**kwargs)
            uploaded = True
            return receipt
        finally:
            uploading = False

    def guarded(path, payload, **kwargs):
        nonlocal sent
        if path == "/records/lookup":
            return post(path, payload, **kwargs)
        if path == "/assets/upload" and uploading and payload.get("tokens") == [
            dict(recordType="Reminder", fieldName=URGENT_ASSET, recordName=change["id"])
        ]:
            return post_once(path, payload)
        if path != "/records/modify" or sent:
            raise a.Unsupported
        ops = payload["operations"]
        main = ops[0]["record"]
        if mutation:
            mutation.validate(payload, main)
            ops = ops[:-1]
        if main["recordType"] != "Reminder" or payload["zoneID"]["zoneName"] != "Reminders":
            raise a.Unsupported
        if change["op"] == "create":
            if (ops[0]["operationType"] != "create" or len(ops) > 2
                    or main["fields"]["List"]["value"]["recordName"] != group.id):
                raise a.Unsupported
            if len(ops) == 2:
                # PyiCloud appends the new ID to a manual list in the same atomic request.
                order = ops[1]["record"]
                if (not payload.get("atomic") or ops[1]["operationType"] != "update"
                        or order["recordName"] != group.id or order["recordType"] != "List"
                        or order["recordChangeTag"] != group.record_change_tag):
                    raise a.Unsupported
        elif (len(ops) != 1 or ops[0]["operationType"] != "update"
              or main["recordName"] != change["id"] or main["recordChangeTag"] != change["version"]):
            raise a.Unsupported

        if keys is not None:
            if not keys or not tokens:
                raise a.Unsupported
            if toggling and (not uploaded or keys != [URGENT_ASSET, URGENT_SUM, "LastModifiedDate"]):
                raise a.Unsupported
            main["fields"] = _restrict_fields(main["fields"], keys, tokens)

        sent = True
        return post_once(path, payload)

    def post_once(path, payload):
        # The pinned single-send helper calls PyiCloudSession._save_session_data
        # directly on the class, bypassing the instance's no-disk policy. Borrow
        # headers and cookies in a plain, memory-only requests.Session instead.
        with Session() as ephemeral:
            ephemeral.trust_env = False
            ephemeral.headers.update(transport._session.headers)
            # The account worker is serial. Share only its in-memory jar so
            # requests applies rotated and expired cookies to the next read.
            # The plain Session still bypasses PyiCloud's disk persistence.
            ephemeral.cookies = transport._session.cookies
            isolated = copy(transport)
            isolated._session = ephemeral
            send_once = isolated._send_mutation_once
            update = getattr(transport._session, "_update_session_data", None)

            def dispatch(*args, **kwargs):
                response = send_once(*args, **kwargs)
                # Keep the library's allowlisted session headers in memory.
                # The bridge persists a trusted session only after success.
                if callable(update):
                    update(response)
                return response

            isolated._send_mutation_once = dispatch
            stages.observe(isolated, "_send_mutation_once")
            with stages.phase("write"):
                return type(transport).post(
                    isolated, path, payload, allow_redirects=False, require_no_retry=True,
                )

    transport.post, raw.upload_asset = guarded, guarded_upload
    if toggling:
        transport.post_bytes = send_asset
    try:
        yield
    finally:
        transport.post, raw.upload_asset = post, upload
        if toggling:
            transport.post_bytes = post_bytes


def _matches(item: Reminder, expected: Reminder, *, toggle=False) -> bool:
    if not toggle:
        if (item.urgent is None) != (expected.urgent is None):
            return False
        if item.urgent and (item.urgent.checksum != expected.urgent.checksum
                            or (2 not in (_urgent_state(item), _urgent_state(expected))
                                and item.urgent.enabled != expected.urgent.enabled)):
            return False
    return all(getattr(item, key) == getattr(expected, key) for key in (
        "list_id", "title", "completed", "due_date", "all_day", "time_zone",
        "priority", "desc", "flagged", "start_date", "alarm_ids", "early_reminders",
    ))


def sync(query: a.Query, change: dict | None, ask_code: Callable[[], str],
         owned: dict[str, str] | None = None, *, service: RemindersService | None = None) -> dict:
    allowed = dict(owned or {})
    unknown = {"status": "error", "error": "unknown"}
    conflict = {"status": "error", "error": "conflict"}
    attempted = False

    @stages.phase("verify")
    def run(service: RemindersService) -> dict:
        nonlocal attempted
        # A write, failure, scope switch, or closed pipe invalidates the cursor.
        # Validation and readback always use fresh server data, never cached rows.
        previous = vars(service).pop("_orchard_cursor", None)
        if query.workspace and change is None:
            if previous is None:
                stages.count("no_baseline")
            return _refresh(service, query, previous).result()
        toggle = change is not None and change["op"] in URGENT_OPS
        if toggle and not query.workspace:
            raise a.Unsupported
        before = _snapshot(service, query, allowed, change["target"] if change else "",
                           target_only=query.workspace and change is not None
                           and change["op"] not in {"create", "urgent_on"})
        if change is None:
            return before.result()
        group = before.group
        if not group or (not query.workspace and change["target"] != group.id):
            return conflict
        op = change["op"]
        if not toggle and op not in {"create", "rename", "complete", "reopen", "delete", "edit"}:
            raise a.Unsupported
        if before.edit_only and op in {"create", "delete"}:
            return conflict
        if op == "edit" and not query.workspace:
            raise a.Unsupported
        keys = None
        mutation = old_rule = None
        if op in {"create", "rename", "edit"}:
            title = change["title"]
            if not title or len(title) > 200 or a.clean(title, "") != title or not title.isprintable():
                raise a.Unsupported
        if op == "create":
            if change["id"] or change["version"] or change["end"]:
                raise a.Unsupported
            due, all_day, zone = _due(change["date"], change["time"], query)
            priority = _priority(change)
            if priority and not query.workspace:
                raise a.Unsupported
            expected = Reminder(id="", list_id=group.id, title=title, due_date=due,
                                scope=group.scope, zone_name=group.zone_name, zone_owner=group.zone_owner,
                                all_day=all_day, time_zone=zone, priority=priority)
            if query.workspace and "frequency" in change:
                if change.get("rule_key"):
                    raise a.Unsupported
                expected.desc = _notes(change["notes"])
                mutation = rules.requested(change, expected, None)
            source_id = _source_id(query, group) if query.workspace else None
            if any((r.get("source_id") == source_id if query.workspace else r["list"] == group.title)
                   and r["title"] == title and r["date"] == change["date"]
                   and r["time"] == change["time"] for r in before.items):
                return conflict
            if len(before.items) >= a.MAX_ITEMS:
                raise a.LimitExceeded
        else:
            task = before.editable.get(change["id"])
            if not task or task.list_id != group.id or task.record_change_tag != change["version"]:
                return conflict
            expected = task.model_copy(deep=True)
            old_rule = before.linked_rules.get(task.id)
            if rules.key(old_rule) != change.get("rule_key", "") or (old_rule and op != "edit"):
                return conflict
            if op == "edit":
                keys = _edit(expected, change, query, before.alarm_links)
                mutation = rules.requested(change, expected, old_rule)
                if not keys and mutation is None:
                    return conflict
                if mutation and mutation.changes_link:
                    keys.append("RecurrenceRuleIDs")
            elif toggle:
                if (op == "urgent_on" and (task.completed or not task.due_date or task.all_day)
                        or any(value for key, value in change.items() if key not in {"op", "target", "id", "version"})):
                    raise a.Unsupported
                if op == "urgent_off" and task.urgent is None:
                    return conflict
                keys = [URGENT_ASSET, URGENT_SUM]
            elif op == "rename":
                if expected.title == title:
                    return conflict
                expected.title = title
                keys = ["TitleDocument"]
            elif op in {"complete", "reopen"}:
                if expected.completed == (op == "complete"):
                    return conflict
                expected.completed = op == "complete"
                expected.completed_date = None
                keys = ["Completed", "CompletionDate"]
            else:
                keys = ["Deleted"]

        # Lists and compound queries may take several seconds. Recheck the list
        # at the last practical point, even when no manual ordering is needed.
        if _permission(service, group) != ("order" if before.edit_only else ""):
            return conflict
        tokens = None
        if query.workspace and op != "create":
            # Fetch the reminder and its rule in one round trip. CloudKit can
            # return records out of order or include per-record errors.
            names = [task.id, old_rule.id] if old_rule else [task.id]
            records = service._raw.lookup(record_names=names, zone_id=ZONE).records
            by_id = {r.recordName: r for r in records if isinstance(r, CKRecord)}
            if len(records) != len(names) or by_id.keys() != set(names):
                return conflict
            parent = by_id[task.id]
            if (parent.recordType != "Reminder" or parent.deleted
                    or parent.recordChangeTag != change["version"]):
                return conflict
            current = service._mapper.record_to_reminder(parent, download_assets=False)
            if (not _ordinary(current, linked=bool(old_rule)) or not _matches(current, task)
                    or current.recurrence_rule_ids != task.recurrence_rule_ids):
                return conflict
            if toggle:
                if (parent.share or parent.owner or parent.participants or parent.currentUserParticipant
                        or (parent.zoneID and (parent.zoneID.zoneName != ZONE.zoneName or parent.zoneID.ownerRecordName))):
                    return conflict
                person_id = _alarm_identity(service, parent, current, before)
                if not person_id:
                    return {"status": "error", "error": "urgent_config" if current.urgent else "urgent_identity"}
                if _permission(service, group) != ("order" if before.edit_only else ""):
                    return conflict
            if old_rule:
                linked = by_id[old_rule.id]
                if (not rules.simple_fields(linked)
                        or service._mapper.record_to_recurrence_rule(linked) != old_rule):
                    return conflict
            if "NotesDocument" in keys and current.server_desc is None:
                return conflict
            if (op == "edit" and any(key in keys for key in ("DueDate", "AllDay", "TimeZone"))
                    and parent.fields.get_value("DueDateDeltaAlertsData")):
                raise a.Unsupported
            keys.append("LastModifiedDate")
            tokens = _merge_tokens(parent.fields.get_value("ResolutionTokenMap"), keys)
        compose = mutation.compose(service, expected) if mutation else nullcontext()
        with compose, _single_dispatch(service, group, change, keys=keys if query.workspace else None,
                                       tokens=tokens, mutation=mutation):
            attempted = True
            if op == "create":
                written = service.create(list_id=group, title=title, due_date=due,
                                         all_day=all_day, time_zone=zone, priority=priority, desc=expected.desc)
            else:
                written = expected.model_copy(deep=True)
                if op == "delete":
                    service.delete(written)
                elif toggle:
                    service.set_urgent(written, op == "urgent_on", person_id=person_id)
                else:
                    service.update(written)

        if (not written.record_change_tag or written.record_change_tag == change["version"]
                or written.list_id != group.id):
            return unknown
        if op == "delete":
            tombstone = service.get(written.id, list_context=group)
            if (not tombstone.deleted or tombstone.id != written.id or tombstone.list_id != group.id
                    or tombstone.record_change_tag != written.record_change_tag):
                return unknown
            allowed.pop(written.id, None)
        else:
            allowed[written.id] = written.record_change_tag
        after = _snapshot(service, query, allowed, change["target"],
                          verify_id=written.id if op == "edit" else "")
        if not after.group or after.group.id != group.id:
            return unknown
        if op == "delete":
            if written.id in after.live:
                return unknown
        else:
            found = after.editable.get(written.id)
            if (not found or found.record_change_tag != written.record_change_tag
                    or not _matches(found, expected, toggle=toggle)):
                return unknown
            if toggle:
                records = service._raw.lookup(record_names=[written.id], zone_id=ZONE).records
                if (len(records) != 1 or not isinstance(records[0], CKRecord) or records[0].deleted
                        or records[0].recordName != written.id or records[0].recordType != "Reminder"
                        or records[0].recordChangeTag != written.record_change_tag):
                    return unknown
                config = _alarm_config(service, records[0])
                if not config or config.person_id != person_id or config.enabled != (op == "urgent_on"):
                    return unknown
                for row in after.items:
                    if row.get("ref", {}).get("id") == written.id and row["ref"]["target"] == change["target"]:
                        row["urgent"] = int(config.enabled)
            new_rule = after.linked_rules.get(written.id)
            if mutation:
                if not mutation.verified(new_rule, found):
                    return unknown
            elif old_rule != new_rule or found.recurrence_rule_ids != expected.recurrence_rule_ids:
                return unknown
            if op == "edit" and found.completed_date != expected.completed_date:
                return unknown
        return {**after.result(), "verified": True}

    try:
        return run(service) if service is not None else a.with_reminders(query, ask_code, run)
    except Exception:
        if attempted:
            return unknown
        raise
