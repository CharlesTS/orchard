"""Bounded iCloud access. Each pipe belongs to a single connected view."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from importlib.metadata import version
import re
from tempfile import TemporaryDirectory
from time import time as wall_time
from typing import TYPE_CHECKING, TypedDict
from urllib.parse import urlsplit

import stages
from requests.cookies import create_cookie
from requests.exceptions import RequestException
from tzlocal import get_localzone

import vault

if TYPE_CHECKING:
    from icalendar import Event
    from pyicloud import PyiCloudService
    from pyicloud.services.reminders.models.domain import Reminder

MAX_ITEMS = 2_000
# A runaway discovery guard, independent of provider page sizes and item count.
# Exceeding it aborts the entire read; never publish a prefix as the catalog.
MAX_COLLECTIONS = 4_096
DAY = timedelta(days=1)
PYICLOUD = "2026.12.4"


def valid_origin(origin: float) -> bool:
    """A restart must never turn an old full read into a fresh baseline."""
    return type(origin) in (float, int) and 0 <= wall_time() - origin < 86400


class Unsupported(Exception):
    pass


class LimitExceeded(Exception):
    pass


class AuthenticationError(Exception):
    pass


class WebConsentRequired(Exception):
    """An authenticated device must approve PCS, independently of sign-in."""


@dataclass(frozen=True, repr=False)
class Query:
    kind: str
    account: str
    password: str
    china: bool
    start: date
    end: date
    zone: tzinfo = field(default_factory=get_localzone)
    workspace: bool = False


class Item(TypedDict):
    title: str
    date: str
    time: str
    end: str
    list: str
    done: bool


def parse(data: dict, *, passwordless: bool = False) -> Query:
    kind, account, password = data.get("kind"), data.get("account"), data.get("password")
    if kind not in ("calendar", "reminder") or not isinstance(data.get("china"), bool):
        raise Unsupported
    if not isinstance(account, str) or not account.strip():
        raise AuthenticationError
    if passwordless:
        if kind != "reminder" or password != "":
            raise AuthenticationError
    elif not isinstance(password, str) or not password.strip():
        raise AuthenticationError
    if kind == "calendar" and not vault.APP_PASSWORD.fullmatch(password):
        raise AuthenticationError
    try:
        start, end = date.fromisoformat(data["start"]), date.fromisoformat(data["end"])
    except (KeyError, ValueError, TypeError) as exc:
        raise Unsupported from exc
    if (start.isoformat(), end.isoformat()) != (data["start"], data["end"]):
        raise Unsupported
    if not 0 < (end - start).days <= (110 if data.get("workspace") is True else 62):
        raise LimitExceeded
    return Query(kind, account.strip(), password, data["china"], start, end,
                 workspace=data.get("workspace") is True)


def clean(value: object, fallback: str) -> str:
    return " ".join(str(value or "").split()) or fallback


def local(value: date, zone: tzinfo) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(zone) if value.tzinfo else value.replace(tzinfo=zone)
    return datetime.combine(value, time.min, zone)


def event_days(event: Event, name: str, query: Query) -> Iterator[Item]:
    """Expand each occurrence to its occupied dates. DTEND is exclusive."""
    if event.get("STATUS") == "CANCELLED":
        return
    start, end = event.start, event.end
    if end < start:
        raise Unsupported
    first, stop = local(start, query.zone), local(end, query.zone)
    timed = isinstance(start, datetime)
    day = max(query.start, first.date())
    last = stop.date() if stop.time() != time.min or start == end else stop.date() - DAY
    while day <= last and day < query.end:
        clock = ""
        if timed:
            clock = first.strftime("%H:%M") if day == first.date() else "00:00"
        yield Item(
            title=clean(event.get("SUMMARY"), "无标题事件"),
            date=day.isoformat(),
            time=clock,
            end=stop.strftime("%H:%M") if timed and day == stop.date() and start != end else "",
            list=name,
            done=False,
        )
        day += DAY


def calendar(query: Query) -> Iterator[Item]:
    host = "https://caldav.icloud.com.cn" if query.china else "https://caldav.icloud.com"
    # Ask for the boundary days too so a floating date in the server's zone
    # still appears on its intended local date. event_days trims the result.
    from dav_reader import CalendarReader
    with CalendarReader(
        url=host, username=query.account, password=query.password, timeout=15,
        enable_rfc6764=False, ssl_verify_cert=True, rate_limit_handle=False,
    ) as client:
        client.session.trust_env = False
        for index, source in enumerate(client.principal().calendars()):
            if index >= MAX_COLLECTIONS:
                raise LimitExceeded
            if "VEVENT" not in source.get_supported_components():
                continue
            name = clean(source.get_display_name(), "未命名日历")
            occurrences = source.search(
                start=local(query.start - DAY, query.zone),
                end=local(query.end + DAY, query.zone),
                event=True, expand=True, split_expanded=True,
            )
            for occurrence in occurrences:
                yield from event_days(occurrence.icalendar_component, name, query)


def reminder_item(record: Reminder, name: str, query: Query) -> Item | None:
    if record.deleted:
        return None
    due = record.due_date
    day = clock = ""
    if due is not None:
        # All-day dates use the UTC calendar fields of the CloudKit timestamp.
        instant = due if due.tzinfo else due.replace(tzinfo=UTC)
        moment = instant.astimezone(UTC if record.all_day else query.zone)
        if not query.start <= moment.date() < query.end:
            return None
        day = moment.date().isoformat()
        if not record.all_day:
            clock = moment.strftime("%H:%M")
    title = "标题无法解码" if "TitleDocument" in record.undecodable_text_fields else record.title
    return Item(title=clean(title, "无标题提醒"), date=day, time=clock,
                end="", list=name, done=record.completed)


def memory_only(api: PyiCloudService) -> None:
    # PyiCloud 2026.12.4 persists tokens and cookies after each HTTP request.
    # Only change this isolated session, before authenticate() makes any request.
    session = api.session
    if not callable(session._save_session_data):
        raise Unsupported
    session._save_session_data = lambda *, raise_errors=False: None
    session.trust_env = False


def reminders(query: Query, ask_code: Callable[[], str]) -> Iterator[Item]:
    from reminder_sync import sync
    yield from sync(query, None, ask_code)["items"]


def verify(api: PyiCloudService, prompt: Callable) -> None:
    from pyicloud import exceptions

    # authenticate() already tried delivery. request_2fa_code() can simply
    # report an in-flight challenge without sending anything.
    method = api.two_factor_delivery_method
    if method == "security_key":
        raise Unsupported
    if method not in ("trusted_device", "sms") or not api._two_factor_code_requested:
        method = "unknown"
    sms = method != "sms" and api._can_request_sms_2fa_code() is True
    answer = prompt(method, sms)
    if sms and answer == {"request_sms": True}:
        if not api._can_request_sms_2fa_code() or not api._request_sms_2fa_code():
            raise exceptions.PyiCloudNoTrustedNumberAvailable()
        answer = prompt("sms", False)
    code = answer.get("code")
    if not isinstance(code, str) or not re.fullmatch("[0-9]{6}", code) or not api.validate_2fa_code(code):
        raise AuthenticationError


# Save only selected iCloud web cookies for server-side session validation.
# Exclude IDMS, Find My, and challenge or password fields from the vault.
WEB_COOKIES = {
    "X-APPLE-WEBAUTH-TOKEN", "X-APPLE-WEBAUTH-USER", "X-APPLE-WEBAUTH-VALIDATE",
}


def _cookie_allowed(name: str, domain: str, china: bool) -> bool:
    host = "icloud.com.cn" if china else "icloud.com"
    return name in WEB_COOKIES and (domain == host or domain.endswith("." + host))


def _snapshot_session(query: Query, api: PyiCloudService) -> dict | None:
    """Whitelist only trusted web credentials needed by the pinned client."""
    if api.is_trusted_session is not True:
        stages.count("session_untrusted")
        return None
    data = {k: api.session.data[k] for k in ("client_id", "session_token", "trust_token", "account_country")
            if isinstance(api.session.data.get(k), str) and api.session.data[k]}
    cookies = [
        dict(name=c.name, value=c.value, domain=c.domain, domain_specified=c.domain_specified,
             path=c.path, expires=c.expires)
        for c in api.session.cookies
        if c.value and not c.is_expired() and _cookie_allowed(c.name, c.domain, query.china)
    ]
    # accountLogin can renew a short-lived web cookie using the trusted
    # token pair. Do not throw away that pair merely because the cookie
    # expired or was removed while CloudKit was reading the lists.
    if (not {"client_id", "session_token"} <= data.keys()
            or ("trust_token" not in data and
                not any(c["name"] == "X-APPLE-WEBAUTH-TOKEN" for c in cookies))):
        stages.count("session_missing")
        return None
    return {"version": PYICLOUD, "data": data, "cookies": cookies}


def _save_session(query: Query, api: PyiCloudService) -> bool:
    try:
        payload = _snapshot_session(query, api)
        if not payload:
            return False
        vault.save_session(query.account, query.china, payload)
        if not payload["data"].get("trust_token"):
            stages.count("session_cookie_only")
        stages.count("session_saved")
        return True
    except (vault.VaultError, KeyError, TypeError, ValueError, OSError):
        stages.count("session_store_failed")
        return False


def _has_challenge(body: object) -> bool:
    """Separate an explicit challenge from PyiCloud's inferred MFA flag."""
    return isinstance(body, dict) and (
        bool(body.get("hsaChallengeRequired"))
        or "hsaChallenge" in body
        or body.get("authType") in ("hsa", "hsa2")
        or body.get("authenticationType") in ("hsa", "hsa2")
    )


def _check_validation_error(exc: Exception) -> None:
    """An expired-cookie HTTP status can still carry a verification request."""
    response = getattr(exc, "response", None)
    if response is None:
        return
    try:
        body = response.json()
    except (ValueError, TypeError):
        return
    if _has_challenge(body):
        stages.count("session_challenge")
        stages.count("session_untrusted")
        raise AuthenticationError from None


def _renew(api: PyiCloudService, trusted: dict, *, expected_id: str | None = None) -> None:
    # This PyiCloud method only exchanges existing tokens at accountLogin.
    # Never call authenticate(), request a code or trust a device on restore.
    if not all(trusted.get(k) for k in ("trust_token", "session_token")):
        stages.count("session_missing")
        raise AuthenticationError
    stages.count("session_exchange")
    # PyiCloud updates its header cache *before* raising for a failed HTTP
    # response. Never exchange token values supplied by that rejected request.
    for key in ("session_token", "trust_token", "account_country"):
        if key in trusted:
            api.session.data[key] = trusted[key]
        else:
            api.session.data.pop(key, None)
    from pyicloud import exceptions
    try:
        api._authenticate_with_token(require_trust=True)
    except exceptions.PyiCloud2FARequiredException as exc:
        response = getattr(exc, "response", None)
        # The pinned client also uses this exception for an untrusted 200.
        stages.count("session_challenge" if getattr(response, "status_code", None) == 409
                     else "session_exchange_untrusted")
        stages.count("session_rejected")
        raise
    except exceptions.PyiCloudAuthRequiredException:
        stages.count("session_rejected")
        raise
    except exceptions.PyiCloudAPIResponseException as exc:
        if str(exc.code).isdigit() and 500 <= int(exc.code) <= 599:
            raise ConnectionError from exc
        raise
    except exceptions.PyiCloudFailedLoginException as exc:
        # The pinned client wraps a throttled accountLogin as a failed login.
        cause = exc.__cause__
        response = getattr(cause, "response", None)
        if str(getattr(cause, "code", "")) == "429" or getattr(response, "status_code", None) == 429:
            raise LimitExceeded from exc
        if (isinstance(cause, exceptions.PyiCloudAPIResponseException)
                and cause.code is None and response is None):
            raise ConnectionError from exc
        stages.count("session_rejected")
        raise
    if (api.is_trusted_session is not True or api.requires_2fa or api.requires_2sa
            or _has_challenge(api.data)):
        stages.count("session_challenge" if api.is_trusted_session else "session_exchange_untrusted")
        stages.count("session_untrusted")
        raise AuthenticationError
    if expected_id is not None:
        renewed = api.data.get("dsInfo")
        if not isinstance(renewed, dict) or str(renewed.get("dsid", "")) != expected_id:
            stages.count("session_identity")
            raise AuthenticationError
    stages.count("session_renewed")


def _probe(api: PyiCloudService, trusted: dict) -> bool:
    """Return whether this startup has already used its one token exchange."""
    from pyicloud import exceptions

    # get_auth_status() returns authenticated=False even for /validate 5xx
    # and 429. Retain its no-interaction semantics without losing the cause.
    original = api._validate_token
    failure = None

    def validate():
        nonlocal failure
        stages.count("session_probe")
        try:
            return original()
        except exceptions.PyiCloudAPIResponseException as exc:
            failure = exc
            raise

    api._validate_token = validate
    try:
        status = api.get_auth_status()
    except exceptions.PyiCloudAuthRequiredException as exc:
        # The pinned session maps HTTP 450 to a separate exception, not
        # PyiCloudAPIResponseException. get_auth_status lets it escape.
        _check_validation_error(exc)
        _renew(api, trusted)
        return True
    except exceptions.PyiCloud2FARequiredException:
        stages.count("session_challenge")
        stages.count("session_untrusted")
        raise
    finally:
        api._validate_token = original
    if failure and str(failure.code) not in {"401", "421", "450"}:
        if str(failure.code) == "403":
            stages.count("session_forbidden")
        if str(failure.code).isdigit() and 500 <= int(failure.code) <= 599:
            raise ConnectionError from failure
        raise failure
    if failure:
        _check_validation_error(failure)
    # The pinned client infers MFA from a false or missing browser trust
    # flag. Its normal login then tries accountLogin before password auth.
    # Only use the token step here, never the interactive fallback.
    body = api.data
    if status["authenticated"] and isinstance(body, dict):
        if _has_challenge(body) or api._requires_mfa or api._auth_data:
            stages.count("session_challenge")
            stages.count("session_untrusted")
            raise AuthenticationError
        if not status["trusted_session"]:
            stages.count("session_browser_rejected" if "hsaTrustedBrowser" in body else "session_no_flag")
            info = body.get("dsInfo")
            dsid = info.get("dsid") if isinstance(info, dict) else None
            if (body.get("hsaTrustedBrowser", False) is not False
                    or type(dsid) not in (int, str) or not dsid
                    or body.get("authType") or body.get("authenticationType")):
                stages.count("session_untrusted")
                raise AuthenticationError
            _renew(api, trusted, expected_id=str(dsid))
            return True
    if status["requires_2fa"] or status["requires_2sa"]:
        if status["trusted_session"]:
            stages.count("session_challenge")
        stages.count("session_untrusted")
        raise AuthenticationError
    if not status["authenticated"]:
        _renew(api, trusted)
        return True
    if status["trusted_session"] is not True:
        stages.count("session_untrusted")
        raise AuthenticationError
    stages.count("session_restored")
    return False


def _guard_consent(api: PyiCloudService) -> None:
    # PyiCloud can otherwise request device consent during service discovery.
    check = api._check_pcs_consent

    def existing_consent():
        state = check()
        if state.get("isICDRSDisabled") and state.get("isDeviceConsentedForPCS") is not True:
            stages.count("session_consent")
            raise WebConsentRequired
        return state

    api._check_pcs_consent = existing_consent


def _restore(api: PyiCloudService, payload: dict, china: bool) -> None:
    data = payload["data"]
    for key in ("session_token", "trust_token", "account_country"):
        if key in data:
            if not isinstance(data[key], str) or not data[key]:
                raise AuthenticationError
            api.session.data[key] = data[key]
    if not data.get("session_token"):
        raise AuthenticationError
    if not data.get("trust_token"):
        stages.count("session_cookie_only")
    active = False
    for item in payload["cookies"]:
        if not _cookie_allowed(item["name"], item["domain"], china):
            raise AuthenticationError
        cookie = create_cookie(name=item["name"], value=item["value"], domain=item["domain"],
                               path=item["path"], expires=item["expires"], secure=True)
        cookie.domain_specified = item["domain_specified"]
        if not cookie.is_expired():
            api.session.cookies.set_cookie(cookie)
            active |= item["name"] == "X-APPLE-WEBAUTH-TOKEN"
    if not active:
        stages.count("session_no_cookie")
    api._orchard_renewed_on_restore = _probe(api, data)
    _guard_consent(api)


@contextmanager
def open_reminders(query: Query, ask_code: Callable, *, interactive: bool = False,
                   resume: bool = False, payload: dict | None = None,
                   connection: ReminderSession | None = None) -> Iterator:
    # CalDAV runs in short-lived processes and should never load CloudKit.
    from pyicloud import PyiCloudService

    if version("pyicloud") != PYICLOUD:
        raise Unsupported
    client_id = None
    if resume:
        if payload is None:
            payload = vault.load_session(query.account, query.china)
        if not isinstance(payload.get("data"), dict) or not isinstance(payload.get("cookies"), list):
            stages.count("session_missing")
            raise AuthenticationError
        client_id = payload["data"].get("client_id")
        if payload.get("version") != PYICLOUD or not isinstance(client_id, str) or not client_id:
            stages.count("session_missing")
            raise AuthenticationError
    # Empty, unique directory prevents loading a preexisting account or session.
    with TemporaryDirectory(prefix="orchard-") as directory:
        api = PyiCloudService(
            query.account, query.password, china_mainland=query.china,
            cookie_directory=directory, with_family=False, authenticate=False,
            verify=True, accept_terms=False, client_id=client_id,
        )
        with api.session:
            memory_only(api)
            stages.observe(api.session)
            try:
                if resume:
                    _restore(api, payload, query.china)
                    if connection is not None:
                        connection.rotate(query, api)
                    del payload
                else:
                    api.authenticate()
            finally:
                api._password_raw = None
            query = replace(query, password="")
            if api.requires_2fa:
                if resume:
                    raise AuthenticationError
                if interactive:
                    verify(api, ask_code)
                else:
                    code = ask_code()
                    if not re.fullmatch("[0-9]{6}", code) or not api.validate_2fa_code(code):
                        raise AuthenticationError
                    del code
            if api.requires_2sa or api.requires_2fa:
                raise Unsupported
            stages.count("session_service")
            try:
                service = api.reminders
            except Exception as exc:
                # The first PCS request may reject the CloudKit grant before
                # ReminderSession.bind has obtained a service to read from.
                if (not resume or connection is None or api._orchard_renewed_on_restore
                        or not _grant_rejected(exc)
                        or vault.load_session(query.account, query.china) != connection.saved):
                    raise
                _renew(api, connection.saved["data"])
                api._orchard_renewed_on_restore = True
                connection.rotate(query, api)
                service = api.reminders
            if not resume:
                _guard_consent(api)
            elif connection is not None:
                # Successful PCS discovery can itself rotate authorization.
                # Commit before a slow or interrupted CloudKit list read.
                connection.rotate(query, api)
            yield api, service


def with_reminders(query: Query, ask_code: Callable, action: Callable) -> dict:
    with open_reminders(query, ask_code) as (_, service):
        return action(service)


class ReminderSession:
    """Keep authentication and edit permissions on this pipe only."""

    def __init__(self, stack: ExitStack):
        self.stack = stack
        self.query: Query | None = None
        self.api = None
        self.service = None
        self.owned: dict[str, str] = {}
        self.saved: dict | None = None

    def persist(self, query: Query, result: dict, login: bool) -> None:
        if login:
            result["saved"] = _save_session(query, self.api)
            if result["saved"]:
                self.saved = _snapshot_session(query, self.api)
        elif self.saved and not self.rotate(query, self.api):
            result["session_warning"] = True

    def rotate(self, query: Query, api: PyiCloudService) -> bool:
        """Only an existing trusted login can be rotated before list I/O."""
        if self.saved:
            try:
                fresh = _snapshot_session(query, api)
                if fresh == self.saved:
                    return True
                if fresh and vault.rotate_session(query.account, query.china, self.saved, fresh):
                    self.saved = fresh
                    stages.count("session_rotated")
                    return True
                if fresh:
                    stages.count("session_changed")
            except (vault.VaultError, KeyError, TypeError, ValueError, OSError):
                stages.count("session_store_failed")
        return False

    def recover_read(self, query: Query) -> None:
        # The user already authenticated and completed the original read.
        # Rotate on trusted grant, even if the following list read times out.
        if (not self.saved or self.api.requires_2fa or self.api.requires_2sa
                or not self.saved["data"].get("trust_token")
                or vault.load_session(query.account, query.china) != self.saved):
            raise AuthenticationError
        _renew(self.api, self.saved["data"])
        self.rotate(query, self.api)
        self.api._reminders = None
        self.service = self.api.reminders
        self.rotate(query, self.api)

    def bind(self, data: dict, prompt: Callable) -> Query:
        if data.get("kind") != "reminder" or data.get("sync") is not True or data.get("persistent") is not True:
            raise Unsupported
        if self.query is None:
            if data.get("change") is not None:
                raise Unsupported
            resume = data.get("resume") is True
            query = parse(data, passwordless=resume)
            if resume:
                self.saved = vault.load_session(query.account, query.china)
            self.api, self.service = self.stack.enter_context(
                open_reminders(query, prompt, interactive=True, resume=resume, payload=self.saved,
                               connection=self)
            )
            self.query = replace(query, password="")
        else:
            q = self.query
            if (data.get("account") != q.account or data.get("china") is not q.china
                    or data.get("password") != "" or data.get("resume") is True
                    or (data.get("workspace") is True) != q.workspace):
                raise Unsupported
            query = parse(data, passwordless=True)
            if data.get("change") is not None and (query.start, query.end) != (q.start, q.end):
                raise Unsupported
            return replace(q, start=query.start, end=query.end)
        return self.query


def read(data: dict, ask_code: Callable, session: ReminderSession | None = None,
         calendar_session=None, checkpoint: dict | None = None) -> dict:
    try:
        first = session is not None and session.query is None
        if data.get("kind") == "reminder" and data.get("resume") is True and session is None:
            # A malformed restore must never fall through to an interactive sign-in.
            raise AuthenticationError
        with stages.phase("auth"):
            query = session.bind(data, ask_code) if session else parse(data)
        # Alpha 1 clients stay strictly read-only. Never silently downgrade a write.
        if data.get("sync") is True:
            change = data.get("change")
            if change is not None:
                fields = {"op", "target", "id", "version", "title", "date", "time", "end"}
                allowed = [fields]
                if query.workspace:
                    allowed.append(fields | {"notes", "priority"})
                    if query.kind == "reminder":
                        allowed.append(fields | {"notes", "priority", "frequency", "every", "rule_key"})
                if (not isinstance(change, dict) or set(change) not in allowed
                        or (change.get("op") == "edit" and "notes" not in change)
                        or not all(isinstance(v, str) for v in change.values())
                        or not change["target"] or data.get("confirmed") is not True):
                    raise Unsupported
            if query.kind == "calendar":
                if calendar_session is not None:
                    if checkpoint and change is None:
                        calendar_session.restore_checkpoint(query, checkpoint)
                    return calendar_session.sync(query, change)
                import calendar_sync
                return calendar_sync.sync(query, change)
            import reminder_sync
            if session is None:
                if change is not None:
                    raise Unsupported
                return reminder_sync.sync(query, None, ask_code)
            if checkpoint and change is None:
                reminder_sync.restore_checkpoint(session.service, query, checkpoint)
            stages.count("session_lists")
            try:
                result = reminder_sync.sync(query, change, ask_code, session.owned, service=session.service)
            except Exception as exc:
                # Web validation and the CloudKit grant are independent. A
                # restored client can lose the latter even on its first read.
                if (change is not None or not session.saved or not _grant_rejected(exc)
                        or (first and vars(session.api).get("_orchard_renewed_on_restore"))):
                    raise
                with stages.phase("auth"):
                    session.recover_read(query)
                result = reminder_sync.sync(query, None, ask_code, session.owned, service=session.service)
            if result.get("status") == "ok":
                session.query = query
                session.persist(query, result, first and data.get("remember") is True
                                and data.get("resume") is not True)
                session.owned = {r["ref"]["id"]: r["ref"]["version"]
                                 for r in result["items"] if "ref" in r}
            return result
        if data.get("change") is not None:
            raise Unsupported
        rows = calendar(query) if query.kind == "calendar" else reminders(query, ask_code)
        items = []
        for item in rows:
            if len(items) >= MAX_ITEMS:
                raise LimitExceeded
            items.append(item)
        items.sort(key=lambda row: (row["date"], row["time"], row["title"]))
        return {"status": "ok", "items": items}
    except WebConsentRequired:
        error = "consent" if data.get("timings") else "auth"
    except AuthenticationError:
        error = "auth"
    except vault.IdentityMismatch:
        error = "auth"
    except vault.VaultError:
        error = "vault"
    except Unsupported:
        error = "unsupported"
    except LimitExceeded:
        error = "limit"
    except (TimeoutError, ConnectionError, RequestException):
        error = "network"
    except Exception as exc:
        # Upstream exceptions may contain personal data. Never serialize them.
        if data.get("kind") == "reminder":
            error = _reminder_error(exc)
            if (error == "auth" and data.get("timings") and data.get("change") is None
                    and session is not None and session.saved):
                from pyicloud import exceptions
                from pyicloud.services.reminders.exceptions import RemindersAuthError
                if (isinstance(exc, RemindersAuthError)
                        or (isinstance(exc, exceptions.PyiCloudAPIResponseException)
                            and str(exc.code) == "403")):
                    error = "access"
        else:
            from dav_reader import error_code
            error = error_code(exc)
    return {"status": "error", "error": error}


def _grant_rejected(exc: Exception) -> bool:
    from pyicloud import exceptions
    from pyicloud.services.reminders.exceptions import RemindersAuthError
    return (isinstance(exc, (RemindersAuthError, exceptions.PyiCloudAuthRequiredException))
            or (isinstance(exc, exceptions.PyiCloudAPIResponseException)
                and str(exc.code) in {"401", "421", "450"}))


def _reminder_error(exc: Exception) -> str:
    from pyicloud import exceptions
    from pyicloud.services.reminders.exceptions import RemindersAuthError, RemindersZoneNotFoundError

    if isinstance(exc, (exceptions.PyiCloudTrustedDevicePromptException,
                        exceptions.PyiCloudNoTrustedNumberAvailable)):
        return "delivery"
    if isinstance(exc, (RemindersAuthError, exceptions.PyiCloudNoStoredPasswordAvailableException,
                        exceptions.PyiCloudFailedLoginException, exceptions.PyiCloudAuthRequiredException,
                        exceptions.PyiCloud2FARequiredException, exceptions.PyiCloudTrustedDeviceVerificationException)):
        return "auth"
    if isinstance(exc, (RemindersZoneNotFoundError, exceptions.PyiCloudSecurityKeyException,
                        exceptions.PyiCloudServiceNotActivatedException, exceptions.PyiCloudAcceptTermsException,
                        exceptions.PyiCloud2SARequiredException, exceptions.PyiCloudEndpointGoneException)):
        return "unsupported"
    if isinstance(exc, (exceptions.PyiCloudConnectionException, exceptions.PyiCloudServiceUnavailable)):
        return "network"
    if isinstance(exc, exceptions.PyiCloudAPIResponseException):
        code = str(exc.code)
        return {"401": "auth", "403": "auth", "421": "auth", "450": "auth", "429": "limit"}.get(code, "failed")
    return "failed"
