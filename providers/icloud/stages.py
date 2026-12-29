"""One local timing sample per request. Never retain HTTP arguments or bodies."""
from collections import Counter
from contextlib import contextmanager
from urllib.parse import urlsplit
from contextvars import ContextVar
from time import perf_counter_ns


_current = ContextVar("orchard_timing", default=None)


class Sample:
    def __init__(self):
        self.elapsed = {}
        self.phase = "init"
        self.start = self.last = perf_counter_ns()
        self.http = self.calls = 0
        self.counts = Counter()
        self.domains = Counter()
        self.in_request = False

    def switch(self, name: str) -> str:
        now = perf_counter_ns()
        old = self.phase
        self.elapsed[old] = self.elapsed.get(old, 0) + now - self.last
        self.phase, self.last = name, now
        return old

    def report(self) -> dict:
        self.switch("other")
        return {**{k: v // 1_000_000 for k, v in self.elapsed.items()},
                **self.counts, **{k: v // 1_000_000 for k, v in self.domains.items()},
                "provider": (self.last - self.start) // 1_000_000,
                "http": self.http // 1_000_000, "calls": self.calls}


@contextmanager
def using(sample):
    token = _current.set(sample)
    try:
        yield sample
    finally:
        _current.reset(token)


@contextmanager
def measure(enabled: bool):
    with using(Sample() if enabled else None) as sample:
        yield sample


@contextmanager
def phase(name: str):
    sample = _current.get()
    if sample is None:
        yield
        return
    previous = sample.switch(name)
    try:
        yield
    finally:
        sample.switch(previous)


def count(key, amount=1):
    sample = _current.get()
    if sample:
        sample.counts[key] += amount


def enabled():
    return _current.get() is not None


def merge(child):
    # Called by the coordinator after a worker has stopped measuring.
    parent = _current.get()
    if parent and child:
        parent.http += child.http
        parent.calls += child.calls
        parent.counts.update(child.counts)
        parent.domains.update(child.domains)


def _domain(url):
    try:
        host = (urlsplit(str(url)).hostname or "").lower().rstrip(".")
        for suffix, key in (("icloud.com.cn", "icloud_cn"), ("apple.com.cn", "apple_cn"),
                            ("icloud.com", "icloud_global"), ("apple.com", "apple_global")):
            if host == suffix or host.endswith("." + suffix):
                return key
    except (TypeError, ValueError):
        pass
    return "other_host"


def observe(session, method="request"):
    """Time outer client calls, including TLS/transport and library retries."""
    if _current.get() is None:
        return
    original = getattr(session, method)

    def timed(*args, **kwargs):
        sample = _current.get()
        if sample is None or sample.in_request:
            return original(*args, **kwargs)
        sample.in_request = True
        sample.calls += 1
        started = perf_counter_ns()
        try:
            return original(*args, **kwargs)
        finally:
            elapsed = perf_counter_ns() - started
            sample.http += elapsed
            sample.in_request = False
            url = kwargs.get("url", args[1] if len(args) > 1 else "")
            key = _domain(getattr(url, "url", "") if method != "request" else url)
            sample.counts[key + "_calls"] += 1
            sample.domains[key + "_ms"] += elapsed

    setattr(session, method, timed)
