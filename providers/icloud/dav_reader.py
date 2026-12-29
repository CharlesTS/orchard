"""CalDAV-only imports, isolated from the reminders worker."""
import re
from copy import copy
from dataclasses import replace
from time import monotonic
from urllib.parse import urljoin, urlsplit
import caldav
import stages
from caldav.elements import cdav, dav
from caldav.elements.base import BaseElement
from caldav.lib.error import DAVError
from caldav.lib.error import AuthorizationError, RateLimitError
from niquests.exceptions import RequestException as DAVRequestError
from adapters import LimitExceeded, Unsupported


class ScheduleDefault(BaseElement):
    tag = "{urn:ietf:params:xml:ns:caldav}schedule-default-calendar-URL"


SUBSCRIBED = "{http://calendarserver.org/ns/}subscribed"


def error_code(exc: Exception) -> str:
    if isinstance(exc, AuthorizationError):
        return "auth"
    if isinstance(exc, RateLimitError):
        return "limit"
    if isinstance(exc, DAVRequestError):
        return "network"
    return "failed"


class CalendarReader(caldav.DAVClient):
    """Guard the destination of authenticated requests, including discovered URLs."""

    batch_body = None
    batch_properties = None
    batch_unsupported = False
    collect_sources = False
    inbox = ""
    default_cache = ("", 0.0, "")
    subscriptions = frozenset()

    def request(self, url, method="GET", body="", headers=None, rate_limit_time_slept=0):
        response = super().request(url, method, body, headers, rate_limit_time_slept)
        if method in ("PROPFIND", "REPORT") and 200 <= response.status < 300:
            # A partial HTTP body cannot stand in for an empty calendar or
            # authorize removing the unreturned tail of the catalog. RFC 6578
            # sync-token continuation inside a 207 remains caldav's job.
            if response.status == 206 or response.headers.get("Content-Range"):
                raise LimitExceeded
            if response.tree is None or response.tree.tag not in (dav.MultiStatus.tag, dav.Response.tag):
                raise Unsupported
        return response

    def _build_calendars_from_propfind(self, list_response, guess=False):
        # caldav recognises only C:calendar resources. Let it also build its
        # normal URL-safe Calendar for an on-server subscription advertising
        # VEVENT. Never dereference its external CS:source feed. Leave the
        # original properties untouched for the permission check.
        if self.collect_sources:
            if any(row.status != 200 or not row.href for row in list_response.results or ()):
                raise Unsupported
            self.subscriptions = frozenset(
                urlsplit(row.href).path.rstrip("/") for row in list_response.results or ()
                if SUBSCRIBED in (row.properties.get(dav.ResourceType.tag) or ())
            )
        if self.collect_sources and self.subscriptions:
            rows = list(list_response.results)
            for index, row in enumerate(rows):
                kinds = row.properties.get(dav.ResourceType.tag) or []
                if (SUBSCRIBED in kinds and cdav.Calendar.tag not in kinds and row.status == 200
                        and "VEVENT" in (row.properties.get(cdav.SupportedCalendarComponentSet.tag) or [])):
                    props = {**row.properties, dav.ResourceType.tag: [*kinds, cdav.Calendar.tag]}
                    rows[index] = replace(row, properties=props)
            list_response = copy(list_response)
            list_response.results = rows
        return super()._build_calendars_from_propfind(list_response, guess=guess)

    def default_path(self, principal):
        # RFC 6638 puts this optional property on the user's schedule inbox.
        # Never infer a default from ordering, colour or the word "Calendar".
        if not self.inbox:
            return ""
        url, expires, path = self.default_cache
        if url == self.inbox and expires > monotonic():
            return path
        path = ""
        try:
            inbox = urljoin(str(principal.url), self.inbox)
            owner = urlsplit(str(principal.url)).path.lstrip("/").partition("/")[0]
            if not owner.isdecimal() or not urlsplit(inbox).path.startswith(f"/{owner}/"):
                return ""
            body = str(dav.Propfind() + (dav.Prop() + ScheduleDefault()))
            response = super().propfind(inbox, body, 0)
            if response.results and len(response.results) == 1 and response.results[0].status == 200:
                href = response.results[0].properties.get(ScheduleDefault.tag)
                if isinstance(href, str) and href:
                    target = urljoin(inbox, href)
                    self._prepare_request(target, "PROPFIND", "", None)
                    path = urlsplit(target).path.rstrip("/")
        except RateLimitError:
            raise
        except (DAVError, DAVRequestError, TimeoutError, ConnectionError, ValueError, Unsupported):
            pass  # Missing scheduling support doesn't invalidate calendar access.
        self.default_cache = (self.inbox, monotonic() + 900, path)
        return path

    def propfind(self, url=None, props=None, depth=0):
        if self.collect_sources and props is self.CALENDAR_HOME_SET_PROPS:
            self.inbox = ""
            try:
                response = super().propfind(url, [*props, cdav.ScheduleInboxURL.tag], depth)
            except (AuthorizationError, RateLimitError):
                raise
            except DAVError as exc:
                if getattr(exc, "status", None) not in (400, 405, 415, 422, 501):
                    raise
            else:
                if response.status not in (400, 405, 415, 422, 501):
                    for result in response.results or ():
                        href = result.properties.get(cdav.ScheduleInboxURL.tag)
                        if result.status == 200 and isinstance(href, str) and href:
                            self.inbox = href
                    return response
            return super().propfind(url, props, depth)
        # Reuse caldav's home-set redirects, validation, XML parsing and calendar
        # construction. Only extend the Depth: 1 collection listing.
        if (not self.batch_body or self.batch_unsupported or depth != 1
                or props is not self.CALENDAR_LIST_PROPS):
            return super().propfind(url, props, depth)
        self.batch_properties = {}
        try:
            with stages.phase("permissions"):
                response = super().propfind(url, self.batch_body, depth)
        except (AuthorizationError, RateLimitError):
            raise
        except DAVError as exc:
            if getattr(exc, "status", None) not in (400, 405, 415, 422, 501):
                raise
        else:
            if response.status in (200, 207) and response.results:
                for result in response.results:
                    path = urlsplit(result.href).path.rstrip("/")
                    if path in self.batch_properties or result.status != 200:
                        self.batch_properties[path] = None
                    else:
                        self.batch_properties[path] = result.properties
                return response
            if response.status not in (400, 405, 415, 422, 501, 200, 207):
                return response
        self.batch_unsupported = True
        stages.count("batch_rejected")
        return super().propfind(url, props, depth)

    def _prepare_request(self, url, method, body, headers):
        target, merged = super()._prepare_request(url, method, body, headers)
        address = urlsplit(str(target))
        if (
            method not in {"PROPFIND", "REPORT", "OPTIONS", "GET", "HEAD"}
            or address.scheme != "https"
            or address.port not in (None, 443)
            or address.username is not None
            or not re.fullmatch(r"(?:p\d+-)?caldav\.icloud\.com(?:\.cn)?", address.hostname or "")
        ):
            raise Unsupported
        return target, merged

    @staticmethod
    def _follows_redirects(method):
        # Let caldav apply its same-origin policy to GET and HEAD as well.
        return False
