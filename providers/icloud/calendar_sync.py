"""Read a calendar window or submit one conditional change to a discovered calendar."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_EXCEPTION
from threading import local, Lock
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from itertools import batched
import re
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from caldav import Calendar as DAVCalendar
from caldav.elements import cdav, dav, ical
from caldav.elements.base import BaseElement
from caldav.lib.error import AuthorizationError, DAVError, RateLimitError
from icalendar import Calendar, Event
from icalendar.parser import Contentlines
import requests

import adapters as a
import dav_reader
import stages


NAME = "Orchard 测试日历"
UID = re.compile(r"Orchard-[0-9a-f]{32}")
ETAG = re.compile(r'"[!#-~]{1,512}"')
PRODID = "-//Orchard//Windows Calendar//EN"
RECONCILE_SECONDS = 15 * 60
MAX_DELTA = 64
# Calendar-home PROPFIND returns one catalog. Bound the local work plan in
# multiples of the three-reader wave; never expose page-local names or cursors.
CATALOG_BATCH = 48
BASE_TYPES = {"{DAV:}collection", "{urn:ietf:params:xml:ns:caldav}calendar"}
SHARE_TYPES = {f"{{http://calendarserver.org/ns/}}{tag}" for tag in
               ("shared", "shared-owner", "shared-url")}


class CTag(BaseElement):
    tag = "{http://calendarserver.org/ns/}getctag"


@dataclass
class Source:
    calendar: DAVCalendar
    name: str
    key: str
    writable: bool = False
    permissions: tuple = ()
    token: str = ""
    ctag: str = ""
    color: str = ""
    shared: bool = False
    default: bool = False

    def descriptor(self) -> dict:
        return dict(id=self.key, name=self.name, color=self.color, writable=self.writable,
                    shared=self.shared, default=self.default)

    @property
    def prefix(self) -> str:
        return str(self.calendar.url).rstrip("/") + "/"


class Conflict(Exception):
    pass


def _address(client, url: str):
    # Reuse the read client's TLS and hostname checks; never accept a URL from the GUI.
    client._prepare_request(url, "GET", "", None)
    parsed = urlsplit(url)
    if parsed.query or parsed.fragment or not parsed.path.startswith("/"):
        raise a.Unsupported
    return parsed


def _metadata(incremental, color=True):
    props = [dav.DisplayName(), cdav.SupportedCalendarComponentSet(), dav.Owner(), dav.ResourceType(),
             dav.CurrentUserPrivilegeSet()]
    if color:
        props.append(ical.CalendarColor())
    if incremental:
        props.extend([dav.SyncToken(), CTag()])
    return props


@stages.phase("permissions")
def _properties(source, incremental=False, color=True) -> dict:
    try:
        return source.get_properties(_metadata(incremental, color))
    except RateLimitError:
        raise
    except AuthorizationError:
        return {}
    except DAVError:
        # A server may reject unknown optional properties instead of returning
        # individual 404 propstats. Fall back to the original metadata query.
        if incremental or color:
            return _properties(source, color=False)
        return {}
    except (dav_reader.DAVRequestError, requests.RequestException, TimeoutError,
            ConnectionError, ValueError, TypeError, SyntaxError):
        # Retry just the original read-only capabilities lookup in _discover.
        return {}


def _owner(client, props):
    owner = props.get(dav.Owner.tag)
    if not isinstance(owner, str) or not owner:
        return ""
    if not owner.startswith("/") or owner.startswith("//"):
        try:
            owner = _address(client, owner).path
        except (ValueError, a.Unsupported):
            return ""
    return owner.rstrip("/")


def _eligible(client, principal, source, workspace: bool, props: dict) -> str:
    path = _address(client, str(source.url)).path
    if not re.fullmatch(r"/[0-9]+/calendars/[A-Za-z0-9_-]+/?", path):
        return "permissions"
    owner = _owner(client, props)
    if not owner:
        return "permissions"
    current = _address(client, str(principal.url)).path.rstrip("/")
    own = bool(current and owner == current
               and path.split("/")[1] == current.split("/")[1])
    kinds = set(props.get(dav.ResourceType.tag) or [])
    shared = not own or bool(kinds & SHARE_TYPES)
    if shared and not workspace:
        return "shared"
    if not BASE_TYPES <= kinds <= BASE_TYPES | SHARE_TYPES:
        return "permissions"
    rights = props.get(dav.CurrentUserPrivilegeSet.tag)
    if rights is None:
        # Only the legacy, explicitly named test calendar may rely on ownership.
        # The workspace requires explicit write permissions.
        return "permissions" if workspace or shared else ""
    if not (
        set(rights) & {"{DAV:}write", "{DAV:}all"}
        or set(rights) >= {"{DAV:}bind", "{DAV:}unbind", "{DAV:}write-content"}
    ):
        return "permissions"
    return ""


def _revision(view: Source, props: dict) -> None:
    # A broken or ambiguously parsed validator must never suppress a REPORT.
    token, ctag = props.get(dav.SyncToken.tag), props.get(CTag.tag)
    for value in (token, ctag):
        if value is not None and (
                not isinstance(value, str) or not value or len(value) > 2048
                or not value.isprintable() or value != value.strip()):
            return
    if token and not re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*:\S+", token):
        return
    if not (token or ctag) or not props.get(dav.Owner.tag) or not props.get(dav.ResourceType.tag):
        return
    view.token, view.ctag = token or "", ctag or ""
    view.permissions = (
        props[dav.Owner.tag], tuple(sorted(props[dav.ResourceType.tag])),
        tuple(sorted(props.get(dav.CurrentUserPrivilegeSet.tag) or ())),
    )


@stages.phase("discovery")
def _discover(client, query, incremental=False):
    with stages.phase("auth"):
        principal = client.principal()
    calendars = []
    matches = []
    batch = {}
    client.collect_sources = query.workspace
    if incremental:
        client.batch_properties = {}
        client.batch_body = str(dav.Propfind() + (dav.Prop() + _metadata(True)))
    try:
        sources = principal.calendars()
        if incremental:
            batch = client.batch_properties
    finally:
        client.batch_body = client.batch_properties = None
        client.collect_sources = False
    default = client.default_path(principal) if query.workspace else ""
    owner_path = urlsplit(str(principal.url)).path.rstrip("/")
    for index, source in enumerate(sources):
        if index >= a.MAX_COLLECTIONS:
            raise a.LimitExceeded
        path = urlsplit(str(source.url)).path.rstrip("/")
        props = batch.get(path)
        color = (props or {}).get(ical.CalendarColor.tag)
        if (props and props.get(dav.Owner.tag) and props.get(dav.ResourceType.tag)
                and props.get(cdav.SupportedCalendarComponentSet.tag)
                and dav.CurrentUserPrivilegeSet.tag in props
                and (props.get(dav.SyncToken.tag) or props.get(CTag.tag))):
            stages.count("batched")
        else:
            if incremental:
                stages.count("individual")
            props = _properties(source, incremental) if query.workspace else {}
        raw = props.get(dav.DisplayName.tag) or source.get_display_name()
        name = a.clean(raw, "未命名日历")
        if name == NAME:
            # Never offer writes where two labels render identically in the GUI.
            matches.append((source, raw))
        support = props.get(cdav.SupportedCalendarComponentSet.tag) or source.get_supported_components()
        if "VEVENT" in support:
            scope = [query.account.casefold(), str(query.china), path]
            key = sha256("\0".join(scope).encode()).hexdigest()
            writable = (query.workspace and not _eligible(client, principal, source, True, props)
                        and path not in client.subscriptions)
            view = Source(source, name, key, writable)
            if query.workspace:
                color = props.get(ical.CalendarColor.tag) or color
                if isinstance(color, str) and re.fullmatch(r"#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?", color):
                    view.color = color[:7].upper()
                owner = _owner(client, props)
                view.shared = bool((owner and owner != owner_path)
                                   or SHARE_TYPES.intersection(props.get(dav.ResourceType.tag) or ()))
                view.default = bool(default and path == default)
            if incremental:
                _revision(view, props)
            calendars.append(view)
    if query.workspace:
        keys = Counter(c.key for c in calendars)
        # A repeated DAV href is one ambiguous collection, never two targets.
        calendars = list({c.key: c for c in calendars}.values())
        counts = Counter(c.name for c in calendars)
        reserved = set(counts)
        for view in calendars:
            if counts[view.name] > 1:
                label = f"{view.name} · {view.key[:6]}"
                while label in reserved:
                    label += "·"
                reserved.add(label)
                view.name = label
            view.writable = view.writable and keys[view.key] == 1
        return calendars, "" if any(c.writable for c in calendars) else "permissions"
    if len(matches) != 1:
        return calendars, "duplicate" if matches else "missing"
    source, raw = matches[0]
    view = next((c for c in calendars if c.calendar is source), None)
    if raw != NAME or view is None:
        return calendars, "permissions"
    reason = _eligible(client, principal, source, False, _properties(source))
    view.writable = not reason
    return calendars, reason


def _simple(cal: Calendar, uid: str, workspace: bool = False) -> Event:
    events = cal.walk("VEVENT")
    if (
        any(component.errors for component in cal.walk()) or "METHOD" in cal
        or len(events) != 1 or not uid or not uid.isprintable()
        or any(component.name not in ("VEVENT", "VTIMEZONE") for component in cal.subcomponents)
        or (not workspace and (
            len(cal.subcomponents) != 1 or not UID.fullmatch(uid)
            or cal.get("PRODID") != PRODID or events[0].subcomponents
        ))
    ):
        raise a.Unsupported
    event = events[0]
    if (
        event.get("UID") != uid or cal.get("VERSION") != "2.0"
        or any(child.name != "VALARM" or "ATTENDEE" in child or child.subcomponents
               for child in event.subcomponents)
        or not isinstance(event.get("SUMMARY"), str)
        or not isinstance(event.get("DESCRIPTION", ""), str)
        or not all(key in event and not isinstance(event[key], list)
                   for key in ("DTSTART", "DTEND", "DTSTAMP"))
        or any(key in event for key in (
            "ORGANIZER", "ATTENDEE", "RRULE", "RDATE", "EXDATE", "EXRULE",
            "RECURRENCE-ID", "DURATION", "ATTACH", "RELATED-TO", "CONFERENCE",
        ))
        or event.get("STATUS") == "CANCELLED"
    ):
        raise a.Unsupported
    start, end = event.start, event.end
    if type(start) is not type(end) or end <= start:
        raise a.Unsupported
    if workspace:
        return event
    if isinstance(start, datetime):
        if not start.tzinfo or not end.tzinfo or end - start >= a.DAY:
            raise a.Unsupported
    elif end - start != a.DAY:
        raise a.Unsupported
    return event


@stages.phase("full")
def _resources(view: Source, query: a.Query):
    # caldav 3.7 copies and drops ETags when splitting expanded resources.
    return view.calendar.search(
        start=a.local(query.start - a.DAY, query.zone),
        end=a.local(query.end + a.DAY, query.zone),
        event=True, expand=True, split_expanded=False,
    )


def _member_filename(view: Source, url: str) -> str:
    if not url.startswith(view.prefix):
        raise a.Unsupported
    filename = url[len(view.prefix):]
    if not re.fullmatch(r"[A-Za-z0-9_@.+~-]+\.ics", filename):
        raise a.Unsupported
    return filename


def _key(view: Source, url: str, uid: str, workspace: bool) -> str:
    if not workspace:
        if url != view.prefix + uid + ".ics":
            raise a.Unsupported
        return uid
    # iPhone may use a resource filename unrelated to its UID. Keep the path
    # out of the GUI and resolve it afresh inside the selected collection.
    filename = _member_filename(view, url)
    return sha256("\0".join((view.key, filename, uid)).encode()).hexdigest()


def _one_day(event: Event, query: a.Query) -> bool:
    first = a.local(event.start, query.zone)
    end = a.local(event.end, query.zone)
    return (first.date() == end.date()
            or (end.time() == time.min and end.date() - first.date() == a.DAY))


def _reference(view, resource, event, query):
    version = resource.props.get(dav.GetEtag.tag)
    if not isinstance(version, str) or not ETAG.fullmatch(version):
        return None
    uid = str(event.get("UID", ""))
    try:
        # Inspect the original series, even if one expanded occurrence is visible.
        raw = getattr(resource, "raw_data", None)
        cal = Calendar.from_ical(raw) if raw else resource.icalendar_instance
        if not _one_day(_simple(cal, uid, query.workspace), query):
            return None
        key = _key(view, str(resource.url), uid, query.workspace)
    except (a.Unsupported, ValueError, TypeError, AttributeError):
        return None
    ref = {"id": key, "version": version}
    if query.workspace:
        ref["target"] = view.key
    return ref


@stages.phase("mapping")
def _rows(view, query, resource) -> list[dict]:
    items = []
    events = resource.icalendar_instance.walk("VEVENT")
    for event in events:
        rows = list(a.event_days(event, view.name, query))
        if query.workspace:
            notes = _notes(event.get("DESCRIPTION", ""))
            for row in rows:
                row["notes"] = notes
        if len(items) + len(rows) > a.MAX_ITEMS:
            raise a.LimitExceeded
        if view.writable and len(rows) == len(events) == 1:
            ref = _reference(view, resource, event, query)
            if ref:
                rows[0]["ref"] = ref
        items.extend(rows)
    return items


@dataclass
class Snapshot:
    """One authorized window. Store display rows only, never raw iCalendar bodies."""
    scope: tuple
    token: str
    ctag: str
    scanned_at: float
    members: list[tuple[str, list[dict]]]
    origin: float


def _full(view, query):
    for resource in _resources(view, query):
        rows = _rows(view, query, resource)
        if rows:
            yield str(resource.url), rows


@stages.phase("delta")
def _delta(view: Source, query: a.Query, old: Snapshot) -> list[tuple[str, list[dict]]] | None:
    """Apply a complete, unambiguous RFC 6578 change set or request a window scan."""
    if not (old.token and view.token and view.token != old.token and old.members):
        return None
    if bool(old.ctag) != bool(view.ctag) or (old.ctag and old.ctag == view.ctag):
        return None
    try:
        changes = view.calendar.get_objects_by_sync_token(
            old.token, load_objects=False, disable_fallback=True,
        )
        if (changes.truncated or changes.sync_token != view.token
                or not 0 < len(changes) <= MAX_DELTA):
            stages.count("incomplete")
            return None
        members = dict(old.members)
        if len(members) != len(old.members):
            return None
        pending, removed = {}, set(changes.deleted_urls)
        for update in changes:
            url = str(update.url)
            # The sync report spans the whole calendar. Do not download bodies
            # for unknown URLs that may be years outside the selected window.
            if url not in members or url in pending:
                stages.count("new_resource")
                return None
            _member_filename(view, url)
            etag = update.props.get(dav.GetEtag.tag)
            canonical = update.url.canonical()
            if canonical in removed:
                if etag is not None:
                    return None
                removed.remove(canonical)
                del members[url]
            elif isinstance(etag, str) and ETAG.fullmatch(etag):
                pending[url] = (update.url, etag)
            else:
                return None
        if removed:
            return None
        if pending:
            resources = view.calendar.multiget([obj for obj, _ in pending.values()],
                                               raise_notfound=True)
            for resource in resources:
                url = str(resource.url)
                if url not in pending or resource.props.get(dav.GetEtag.tag) != pending.pop(url)[1]:
                    return None
                # multiget does not expand recurrence. Only ordinary VEVENTs
                # can be mapped without the bounded calendar-query expansion.
                cal = resource.icalendar_instance
                event = cal.walk("VEVENT")[0]
                _simple(cal, str(event["UID"]), True)
                members[url] = _rows(view, query, resource)
            if pending:
                return None
        return [(url, rows) for url, rows in members.items() if rows]
    except RateLimitError:
        raise
    except AuthorizationError as exc:
        if not {dav.ValidSyncToken.tag, dav.SupportedReport.tag}.intersection(exc.preconditions):
            raise
        stages.count("token_rejected")
    except (DAVError, a.Unsupported, TypeError, ValueError, AttributeError, KeyError,
            SyntaxError, IndexError, OverflowError):
        pass
    return None


def _reader(host, query, auth_type=None):
    client = dav_reader.CalendarReader(
        url=host, username=query.account, password=query.password, timeout=15,
        enable_rfc6764=False, ssl_verify_cert=True, rate_limit_handle=False,
        auth_type=auth_type,
    )
    client.session.trust_env = False
    stages.observe(client.session)
    return client


def _members(view, query, old):
    if old:
        rows = _delta(view, query, old)
        if rows is not None:
            stages.count("patched")
            return rows, True
        stages.count("delta_fallback" if old.token and view.token else "ctag_only")
    stages.count("scanned")
    rows, size = [], 0
    for url, entries in _full(view, query):
        size += len(entries)
        if size > a.MAX_ITEMS:
            raise a.LimitExceeded
        rows.append((url, entries))
    return rows, False


class ReadPool:
    """Three independent DAV sessions, scoped to this account. No concurrent writes."""
    width = 3

    def __init__(self):
        self.executor = ThreadPoolExecutor(max_workers=self.width, thread_name_prefix="caldav")
        self.local = local()
        self.lock = Lock()
        self.readers = []

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)
        for reader in self.readers:
            reader.close()

    def _fetch(self, view, query, old, sample, host, auth_type):
        # DAVClient has mutable auth and URL state. Never share it between threads.
        with stages.using(sample):
            if getattr(self.local, "host", None) != host:
                if hasattr(self.local, "reader"):
                    self.local.reader.close()
                    with self.lock:
                        self.readers.remove(self.local.reader)
                reader = _reader(host, query, auth_type)
                self.local.reader, self.local.host = reader, host
                with self.lock:
                    self.readers.append(reader)
            calendar = DAVCalendar(client=self.local.reader, url=view.prefix, name=view.name)
            return _members(replace(view, calendar=calendar), query, old)

    @stages.phase("parallel")
    def fetch(self, batch, query):
        samples = [stages.Sample() if stages.enabled() else None for _ in batch]
        jobs = []
        for (_, view, old), sample in zip(batch, samples):
            base = view.calendar.client
            host = "https://" + _address(base, view.prefix).netloc
            jobs.append((view, query, old, sample, host, "basic" if base.auth_type == "basic" else None))
        futures = [self.executor.submit(self._fetch, *job) for job in jobs]
        # Submit at most one wave at a time. On auth/rate limits finish only
        # already running requests and discard the entire partial update.
        try:
            _, pending = wait(futures, return_when=FIRST_EXCEPTION)
            for future in pending:
                future.cancel()
            wait(futures)
            for future in futures:
                if not future.cancelled() and future.exception():
                    future.result()
            return [f.result() for f in futures]
        finally:
            for sample in samples:
                stages.merge(sample)


@stages.phase("mapping")
def _read(calendars, query, previous: dict[str, Snapshot], pool=None):
    items, current = [], {}
    now = monotonic()
    counts = Counter(view.key for view in calendars)
    reused = patched = 0
    for page in batched(calendars, CATALOG_BATCH):
        hits, changes = _read_page(page, query, previous, pool, counts, now, items, current)
        reused += hits
        patched += changes
    items.sort(key=lambda row: (row["date"], row["time"], row["title"]))
    mode = "full"
    if reused or patched:
        mode = "unchanged" if reused == len(calendars) and current.keys() == previous.keys() else "delta"
    # Nothing leaves this function until every batch succeeds. Keep the
    # response independent of the checkpoint retained for the next request.
    return deepcopy(items) if current else items, current, mode


def _read_page(calendars, query, previous, pool, counts, now, items, current):
    reused = patched = 0
    planned, pending, results = [], [], {}
    for i, view in enumerate(calendars):
        scope = (query.start, query.end, query.zone, view.prefix, view.name,
                 view.permissions, view.writable)
        usable = bool(view.token or view.ctag) and counts[view.key] == 1
        old = previous.get(view.key) if usable else None
        if not usable:
            stages.count("no_revision")
        elif old and old.scope != scope:
            stages.count("scope_changed")
            old = None
        elif old and (not a.valid_origin(old.origin) or not 0 <= now - old.scanned_at < RECONCILE_SECONDS):
            stages.count("expired")
            old = None
        elif not old and previous:
            stages.count("new_source")
        if old and (old.token, old.ctag) == (view.token, view.ctag):
            reused += 1
            stages.count("unchanged")
            results[i] = old.members, True
        else:
            pending.append((i, view, old))
        planned.append((view, scope, usable, old))

    # Only independent reads use the pool. Preserve discovery order and the
    # global row budget across all workers, including previously cached rows.
    parallel = pool and len(pending) > 1 and all(isinstance(v.calendar, DAVCalendar) for _, v, _ in pending)
    width = pool.width if parallel else 1
    total = len(items) + sum(len(rows) for members, _ in results.values() for _, rows in members)
    if total > a.MAX_ITEMS:
        raise a.LimitExceeded
    for start in range(0, len(pending), width):
        batch = pending[start:start + width]
        if parallel:
            values = pool.fetch(batch, query)
        else:
            values = [_members(view, query, old) for _, view, old in batch]
        for (i, _, _), (members, applied) in zip(batch, values):
            total += sum(len(rows) for _, rows in members)
            if total > a.MAX_ITEMS:
                raise a.LimitExceeded
            patched += applied
            results[i] = members, applied

    for i, (view, scope, usable, old) in enumerate(planned):
        members, retained = results[i]
        for _, rows in members:
            # Also decorates rows restored from pre-catalogue checkpoints.
            if query.workspace:
                for row in rows:
                    row["source_id"] = view.key
            items.extend(rows)
        if usable:
            current[view.key] = Snapshot(scope, view.token, view.ctag,
                                         old.scanned_at if retained else now, members,
                                         old.origin if retained else a.wall_time())
    return reused, patched


def _title(change):
    title = change.get("title")
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 200 or not title.isprintable():
        raise a.Unsupported
    return title.strip()


def _notes(value) -> str:
    return str(value).replace("\r\n", "\n").replace("\r", "\n")


def _input_notes(value: str) -> str:
    if not isinstance(value, str) or len(value) > 4000 or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value):
        raise a.Unsupported
    return _notes(value)


def _instant(day, clock, zone):
    wall = datetime.combine(day, time.fromisoformat(clock))
    if wall.strftime("%H:%M") != clock:
        raise a.Unsupported
    local = wall.replace(tzinfo=zone)
    # Reject both gaps and folds instead of guessing at a daylight-saving boundary.
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        raise a.Unsupported
    return local.astimezone(UTC)


def _new(query, change, uid):
    day = date.fromisoformat(change["date"])
    if day.isoformat() != change["date"] or not query.start <= day < query.end:
        raise a.Unsupported
    start, end = day, day + a.DAY
    if change["time"] != "" or change["end"] != "":
        start = _instant(day, change["time"], query.zone)
        end = _instant(day, change["end"], query.zone)
    cal = Calendar()
    cal.add("version", "2.0")
    cal.add("prodid", PRODID)
    event = Event()
    event.add("uid", uid)
    event.add("dtstamp", datetime.now(UTC))
    event.add("summary", _title(change))
    if query.workspace and change.get("notes"):
        event.add("description", _input_notes(change["notes"]))
    event.add("dtstart", start)
    event.add("dtend", end)
    cal.add_component(event)
    _simple(cal, uid)
    return cal


def _get(session, url, version=None):
    headers = {"Cache-Control": "no-cache"}
    if version is not None:
        headers["If-Match"] = version
    response = session.get(url, headers=headers, timeout=15, allow_redirects=False)
    if response.status_code in (404, 412):
        raise Conflict
    if response.status_code in (401, 403):
        raise a.AuthenticationError
    etag = response.headers.get("ETag", "")
    if response.status_code != 200 or not ETAG.fullmatch(etag):
        raise a.Unsupported
    if version is not None and etag != version:
        raise Conflict
    return response.content, etag


def _resolve(view, query, key, version):
    if not query.workspace:
        if not UID.fullmatch(key):
            raise a.Unsupported
        return view.prefix + key + ".ics", key
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise a.Unsupported
    for resource in _resources(view, query):
        events = resource.icalendar_instance.walk("VEVENT")
        if len(events) == 1:
            # Only parse the original document for the selected row.
            uid = str(events[0].get("UID", ""))
            try:
                if _key(view, str(resource.url), uid, True) != key:
                    continue
            except a.Unsupported:
                continue
            ref = _reference(view, resource, events[0], query)
            if ref and ref["version"] == version:
                return str(resource.url), uid
    raise Conflict


def _in_source_zone(day, clock, original, zone):
    """Resolve edited Windows wall time, retaining floating vs UTC vs TZID."""
    instant = _instant(day, clock, zone)
    if original.tzinfo is None:
        return instant.astimezone(zone).replace(tzinfo=None)
    result = instant.astimezone(original.tzinfo)
    if result.utcoffset() != result.replace(fold=1).utcoffset():
        # A TZID wall time cannot encode which side of a fold the user chose.
        raise a.Unsupported
    return result


def _schedule(event, query, change) -> dict:
    day = date.fromisoformat(change["date"])
    if day.isoformat() != change["date"]:
        raise a.Unsupported
    start, end = event.start, event.end
    first = a.local(start, query.zone)
    stop = a.local(end, query.zone)
    if not isinstance(start, datetime):
        if change["time"] or change["end"]:
            raise a.Unsupported
        if day == start:
            return {}
        new_start, new_end = day, day + a.DAY
    else:
        old_end = stop.strftime("%H:%M") if first.date() == stop.date() else ""
        if (day, change["time"], change["end"]) == (
                first.date(), first.strftime("%H:%M"), old_end):
            return {}  # Keep seconds and the original serialization on a text-only edit.
        if not change["time"] or not change["end"] or change["time"] >= change["end"]:
            raise a.Unsupported
        if any(prop.params.get("TZID") and not prop.dt.tzinfo
               for prop in (event["DTSTART"], event["DTEND"])):
            raise a.Unsupported
        new_start = _in_source_zone(day, change["time"], start, query.zone)
        new_end = _in_source_zone(day, change["end"], end, query.zone)
    # Relative alarms naturally follow the event. Never guess whether a fixed
    # alarm was intended to move with it.
    if any(not isinstance(getattr(alarm.get("TRIGGER"), "dt", None), timedelta)
           for alarm in event.walk("VALARM")):
        raise a.Unsupported
    if isinstance(start, datetime):
        # A minute-resolution editor must not silently erase hidden seconds
        # on a field that the user did not change.
        if change["time"] == first.strftime("%H:%M"):
            new_start = new_start.replace(second=start.second, microsecond=start.microsecond)
        if change["end"] == stop.strftime("%H:%M"):
            new_end = new_end.replace(second=end.second, microsecond=end.microsecond)
    return {name: new for name, old, new in (
        ("DTSTART", start, new_start), ("DTEND", end, new_end)
    ) if new != old}


def _edit(raw, cal, event, query, change):
    updates = {}
    title = _title(change)
    if title != a.clean(event["SUMMARY"], "无标题事件"):
        updates["SUMMARY"] = title
    if change["op"] == "edit":
        updates.update(_schedule(event, query, change))
        existing = event.get("DESCRIPTION", "")
        if "notes" in change and _notes(change["notes"]) != _notes(existing):
            if "X-ALT-DESC" in event or "ALTREP" in getattr(existing, "params", {}):
                raise a.Unsupported
            updates["DESCRIPTION"] = _input_notes(change["notes"]) or None
    if not updates:
        raise a.Unsupported

    # Restrict replacement to direct VEVENT properties. A VTIMEZONE can have
    # its own DTSTART, and VALARM can have DESCRIPTION and SUMMARY.
    lines = Contentlines.from_ical(raw.decode("utf-8"))
    path = []
    kept = Contentlines()
    for line in lines:
        name, _, value = line.partition(":")
        key = name.split(";", 1)[0].upper()
        if key == "BEGIN":
            path.append(value.upper())
        elif key == "END":
            if not path or path.pop() != value.upper():
                raise a.Unsupported
        elif path == ["VCALENDAR", "VEVENT"] and key in updates:
            continue
        kept.append(line)
        if key == "BEGIN" and path == ["VCALENDAR", "VEVENT"]:
            for prop, new_value in updates.items():
                old = event.pop(prop, None)
                if new_value is not None:
                    event.add(prop, new_value, parameters=dict(getattr(old, "params", {})))
                    kept.append(event.content_line(prop, event[prop]))
    body = kept.to_ical()
    if path or Calendar.from_ical(body).to_ical() != cal.to_ical():
        raise a.Unsupported
    return body


@stages.phase("verify")
def _prepare(session, view, query, change):
    op = change["op"]
    key, version = change["id"], change["version"]
    if op == "create" and key == version == "":
        uid = "Orchard-" + uuid4().hex
        body = _new(query, change, uid).to_ical()
        return view.prefix + uid + ".ics", uid, body, {"If-None-Match": "*"}
    editable = op in ("rename", "delete") or (op == "edit" and query.workspace)
    if not editable or not ETAG.fullmatch(version):
        raise a.Unsupported
    url, uid = _resolve(view, query, key, version)
    raw, _ = _get(session, url, version)
    cal = Calendar.from_ical(raw)
    event = _simple(cal, uid, query.workspace)
    if not _one_day(event, query) or len(list(a.event_days(event, view.name, query))) != 1:
        raise Conflict
    body = None if op == "delete" else _edit(raw, cal, event, query, change)
    return url, uid, body, {"If-Match": version}


@stages.phase("verify")
def _commit(session, view, query, url, uid, body, headers, refresh):
    key = _key(view, url, uid, query.workspace)
    if body is not None:
        headers["Content-Type"] = "text/calendar; charset=utf-8"
        expected = _simple(Calendar.from_ical(body), uid, query.workspace)
    # No redirects, environment proxies, auth negotiation or retries for writes.
    # From dispatch through GET verification and refresh, ambiguity must be visible.
    try:
        with stages.phase("write"):
            response = session.request(
                "DELETE" if body is None else "PUT", url, headers=headers, data=body,
                timeout=15, allow_redirects=False,
            )
        if response.status_code in (404, 409, 412):
            return {"status": "error", "error": "conflict"}
        if response.status_code in (401, 403):
            return {"status": "error", "error": "auth"}
        if response.status_code == 429:
            return {"status": "error", "error": "limit"}
        if response.status_code not in (200, 201, 204):
            raise a.Unsupported
        if body is None:
            check = session.get(url, headers={"Cache-Control": "no-cache"},
                                timeout=15, allow_redirects=False)
            if check.status_code != 404:
                raise Conflict
        else:
            result, version = _get(session, url)
            actual = _simple(Calendar.from_ical(result), uid, query.workspace)
            if (actual.start, actual.end, actual["SUMMARY"]) != (
                    expected.start, expected.end, expected["SUMMARY"]):
                raise Conflict
            if _notes(actual.get("DESCRIPTION", "")) != _notes(expected.get("DESCRIPTION", "")):
                raise Conflict
            if any(actual[k].params.get("TZID") != expected[k].params.get("TZID")
                   for k in ("DTSTART", "DTEND")):
                raise Conflict
            returned_alarms = Counter(alarm.to_ical() for alarm in actual.walk("VALARM"))
            if not Counter(alarm.to_ical() for alarm in expected.walk("VALARM")) <= returned_alarms:
                raise Conflict
        snapshot = refresh()
        matches = [r for r in snapshot["items"] if r.get("ref", {}).get("id") == key]
        visible = list(a.event_days(expected, view.name, query)) if body is not None else []
        if not visible:
            if matches:
                raise Conflict
        elif len(matches) != 1 or matches[0]["ref"]["version"] != version:
            raise Conflict
        elif any(matches[0][k] != v for k, v in visible[0].items()):
            raise Conflict
        elif query.workspace and matches[0]["notes"] != _notes(expected.get("DESCRIPTION", "")):
            raise Conflict
        snapshot["verified"] = True
        return snapshot
    except Exception:
        return {"status": "error", "error": "unknown"}


class CalendarSession:
    """Serial use by one stdio worker. Revalidate discovery on every operation."""

    def __init__(self):
        self._stack = ExitStack()
        self._reader = self._writer = self._pool = None
        self._china = None
        self._snapshots: dict[str, Snapshot] = {}

    def close(self) -> None:
        self._snapshots.clear()
        self._reader = self._writer = self._pool = None
        self._china = None
        self._stack.close()

    def _connect(self, query):
        if self._reader is not None and (
                self._reader.username != query.account or self._reader.password != query.password
                or self._china != query.china):
            self.close()
        if self._reader is None:
            host = "https://caldav.icloud.com.cn" if query.china else "https://caldav.icloud.com"
            self._reader = self._stack.enter_context(_reader(host, query))
            self._china = query.china
        return self._reader

    def export_checkpoint(self) -> dict | None:
        saved = {}
        for key, s in self._snapshots.items():
            prefix, name, (owner, types, privileges), writable = s.scope[3:]
            saved[key] = dict(binding=[prefix, name, [owner, list(types), list(privileges)], writable],
                              token=s.token, ctag=s.ctag, origin=s.origin,
                              members=[[url, rows] for url, rows in s.members])
        return saved or None

    def restore_checkpoint(self, query: a.Query, checkpoint: dict) -> None:
        # cache.restore has already matched identity, zone, interval and generation.
        # _read still matches the freshly discovered identity and ACL of each source.
        snapshots = {}
        try:
            if len(checkpoint) > a.MAX_COLLECTIONS:
                stages.count("invalid_checkpoint")
                return
            for key, saved in checkpoint.items():
                origin = saved["origin"]
                if not a.valid_origin(origin):
                    stages.count("expired")
                    continue
                prefix, name, permissions, writable = saved["binding"]
                owner, types, privileges = permissions
                scope = (query.start, query.end, query.zone, prefix, name,
                         (owner, tuple(types), tuple(privileges)), writable)
                token, ctag = saved["token"], saved["ctag"]
                members = [(url, rows) for url, rows in saved["members"]]
                if (not isinstance(token, str) or not isinstance(ctag, str)
                        or any(not url.startswith(prefix) or not isinstance(rows, list)
                               for url, rows in members)
                        or any(not isinstance(row.get(k), str) for _, rows in members
                               for row in rows for k in ("title", "date", "time"))):
                    continue
                snapshots[key] = Snapshot(scope, token, ctag, monotonic(), members, origin)
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            stages.count("invalid_checkpoint")
            return
        self._snapshots = snapshots

    def sync(self, query: a.Query, change: dict | None = None) -> dict:
        try:
            result = self._run(query, change, persistent=True)
        except Exception:
            self.close()
            raise
        if result["status"] != "ok":
            self.close()
        return result

    def _run(self, query, change, *, persistent):
        if query.kind != "calendar":
            raise a.Unsupported
        client = self._connect(query)
        incremental = persistent and query.workspace and change is None
        # Never use a saved revision for conflict checks, verification or a
        # subsequent read after a write whose outcome might be unknown.
        previous, self._snapshots = self._snapshots, {}
        if incremental and not previous:
            stages.count("no_baseline")
        # Persistent workspace writes also need fresh ACLs for every source.
        # Never retain these pre-write revisions as a post-write checkpoint.
        calendars, blocked = _discover(client, query, persistent and query.workspace)
        writable = {view.key: view for view in calendars if view.writable}

        def refresh():
            # Post-write reconciliation also reads a complete catalog. It can
            # use the same bounded pool, but must never use a pre-write cursor.
            parallel = persistent and query.workspace and len(calendars) > 1
            if parallel and self._pool is None:
                self._pool = ReadPool()
                self._stack.callback(self._pool.close)
            items, snapshots, mode = _read(calendars, query, previous if incremental else {},
                                           self._pool if parallel else None)
            result = {"status": "ok", "target": "", "blocked": blocked, "items": items}
            if persistent:
                result["sync_mode"] = mode
                if incremental:
                    self._snapshots = snapshots
            if query.workspace:
                result["targets"] = [{"id": v.key, "name": v.name} for v in writable.values()]
                result["sources"] = [v.descriptor() for v in calendars]
            else:
                result["target"] = next(iter(writable), "")
            return result

        if change is None:
            return refresh()
        if not writable:
            return {"status": "error", "error": "unsupported"}
        view = writable.get(change.get("target"))
        if view is None:
            return {"status": "error", "error": "conflict"}
        if self._writer is None:
            self._writer = self._stack.enter_context(requests.Session())
            self._writer.trust_env = False
            stages.observe(self._writer)
            self._writer.auth = (query.account, query.password)
        try:
            prepared = _prepare(self._writer, view, query, change)
        except Conflict:
            return {"status": "error", "error": "conflict"}
        except (a.Unsupported, ValueError, TypeError, KeyError, OverflowError):
            return {"status": "error", "error": "unsupported"}
        return _commit(self._writer, view, query, *prepared, refresh)


def sync(query: a.Query, change: dict | None) -> dict:
    """Compatibility entry point for a single operation with no retained state."""
    session = CalendarSession()
    try:
        return session._run(query, change, persistent=False)
    finally:
        session.close()
