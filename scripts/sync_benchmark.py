"""Compare isolated calendar process startup costs. No login or network requests."""
import argparse
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
GUARD = """
import sys
def offline(event, args):
    # urllib3 reads OS buffer sizes from unconnected sockets during import.
    # Still refuse bind, DNS, connect and datagram sends.
    if event.startswith('socket.') and event != 'socket.__new__':
        raise OSError('offline benchmark')
sys.addaudithook(offline)
"""
CASES = {
    "eager": "import calendar_sync, pyicloud; from pyicloud.services.reminders.models.domain import Reminder",
    "calendar": "import calendar_sync; assert 'pyicloud' not in sys.modules",
    "cache": "import cache",
}


# Execute the packaged bridge and client against one stable fake CalDAV collection.
# The fixture counts detail queries separately from discovery and permission checks.
SESSION = GUARD + r"""
from io import BytesIO
import json
from types import SimpleNamespace
import adapters, bridge, calendar_sync as c
from caldav.elements import cdav, dav
host = "https://caldav.icloud.com"
calls = {"details":0, "properties":0}
def detail(**kwargs):
    calls["details"] += 1
    return []
def properties(*args, **kwargs):
    calls["properties"] += 1
    return {dav.Owner.tag:"/123/principal/", dav.ResourceType.tag:list(c.BASE_TYPES),
            dav.SyncToken.tag:"urn:sync:one", cdav.SupportedCalendarComponentSet.tag:["VEVENT"],
            dav.CurrentUserPrivilegeSet.tag:["{DAV:}read"]}
source = SimpleNamespace(url=host + "/123/calendars/Demo/", get_display_name=lambda:"Example",
    get_properties=properties, get_supported_components=lambda:["VEVENT"], search=detail)
if hasattr(adapters, "CalendarReader"):
    reader = adapters.CalendarReader
else:
    from dav_reader import CalendarReader as reader
reader.principal = lambda self: SimpleNamespace(
    url=host+"/123/principal/", calendars=lambda:[source])
persistent = hasattr(c, "CalendarSession")
req = dict(account="offline@example.invalid",password="mock-only-test-code",china=False,
           kind="calendar",sync=True,workspace=True,persistent=persistent,timings=True,
           start="2026-12-01", end="2027-01-01")
restart = len(sys.argv) > 1 and sys.argv[1] == "restart"
instrumented = hasattr(bridge, "stages")
if restart or instrumented:
    import vault
    assert vault.command(dict(vault="save", account=req["account"],china=False,
                              password=req["password"]))["status"] == "saved"
    req.update(cache=True, remember=False)
count = 3 if persistent and not restart else 1
out = BytesIO()
bridge.run(BytesIO(((json.dumps(req)+"\n")*count).encode()),out)
results = [json.loads(line) for line in out.getvalue().splitlines()]
assert len(results) == count and all(r["status"]=="ok" and not r["items"] for r in results)
if restart:
    assert results[0]["cache_saved"]
    assert results[0]["sync_mode"] == ("full" if calls["details"] else "unchanged")
elif persistent:
    assert [r["sync_mode"] for r in results] == ["full","unchanged","unchanged"]
if instrumented:
    assert all("discovery" in r["timings"] and "permissions" in r["timings"] for r in results)
    if not restart:
        assert [r["timings"]["reused"] for r in results] == [False, True, True]
assert calls["properties"] == count and (restart or calls["details"] == 1)
print(json.dumps(dict(**calls, reads=count)))
"""


def refresh_probe(probes, rounds: int, restart: bool) -> dict:
    samples = {name: [] for name in probes}
    counters = {}
    with TemporaryDirectory(prefix="orchard-refresh-") as temp:
        for n in range(rounds):
            names = list(probes)
            for name in names[n % len(names):] + names[:n % len(names)]:
                python, folder, _ = probes[name]
                folder_data = Path(temp) / f"{name}-{n}"
                folder_data.mkdir()
                counts = dict(reads=0, details=0, properties=0, processes=0)
                started = perf_counter()
                while counts["reads"] < 3:
                    output = subprocess.run(
                        [python, "-E", "-s", "-B", "-X", "utf8", "-c", SESSION, "restart" if restart else "refresh"],
                        cwd=folder, env=dict(os.environ, LOCALAPPDATA=str(folder_data)),
                        capture_output=True, check=True, timeout=45)
                    counts["processes"] += 1
                    for key, value in json.loads(output.stdout).items():
                        counts[key] += value
                samples[name].append(round((perf_counter() - started) * 1000, 1))
                assert counters.setdefault(name, counts) == counts
    return dict(counts=counters, samples_ms=samples, median_ms={k: median(v) for k,v in samples.items()})


BATCH = GUARD + r"""
from time import perf_counter
import json
from caldav.lib.http_sync import requests as dav_http
sys.path.append(sys.argv[1])
from dav_scenario import QUERY, dav_transport, c
dav_http.Session.request, state = dav_transport(delay=0.06)
state["concurrent"] = False  # No barrier. Let the client choose its own concurrency.
session = c.CalendarSession()
samples = {}
try:
    for mode in ("full", "unchanged"):
        state["calls"].clear()
        state["peak"] = 0
        started = perf_counter()
        result = session.sync(QUERY)
        elapsed = round((perf_counter() - started) * 1000, 1)
        assert result["sync_mode"] == mode
        assert len(result["targets"]) == len(result["items"]) == 5
        assert state["calls"].count("report") == (5 if mode == "full" else 0)
        samples[mode] = dict(ms=elapsed, calls=len(state["calls"]), peak_reports=state["peak"])
finally:
    session.close()
print(json.dumps(samples))
"""


def batch_probe(probes, rounds):
    samples = {name: [] for name in probes}
    with TemporaryDirectory(prefix="orchard-dav-") as temp:
        for n in range(rounds):
            for name in (list(probes) if n % 2 == 0 else reversed(probes)):
                executable, cwd, _ = probes[name]
                run = subprocess.run(
                    [executable, "-E", "-s", "-B", "-X", "utf8", "-c", BATCH,
                     str(ROOT / "providers/icloud/tests")],
                    cwd=cwd, env=dict(os.environ, LOCALAPPDATA=temp),
                    stdout=subprocess.PIPE, check=True, timeout=45)
                samples[name].append(json.loads(run.stdout))
    return dict(calendars=5, delay_ms=60, samples=samples, median_ms={
        name: {mode: median(row[mode]["ms"] for row in rows) for mode in ("full", "unchanged")}
        for name, rows in samples.items()
    })


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=5, choices=range(1, 31))
    parser.add_argument("--runtime", type=Path, help="Extracted Orchard icloud directory")
    parser.add_argument("--baseline", type=Path, help="Optional trusted earlier Orchard icloud directory")
    reads = parser.add_mutually_exclusive_group()
    reads.add_argument("--batch", action="store_true",
                       help="Measure five offline CalDAV collections with 60 ms per request")
    reads.add_argument("--reminders", action="store_true",
                       help="Compare reminders worker cold imports without signing in")
    reads.add_argument("--restart", action="store_true",
                       help="Three isolated bridge processes sharing one encrypted test cache")
    reads.add_argument("--refresh", action="store_true",
                        help="Measure three consecutive offline reads with stable collection metadata")
    args = parser.parse_args()
    folder = (args.runtime or ROOT / "providers/icloud").resolve()
    python = folder / ("python.exe" if args.runtime else ".venv/Scripts/python.exe")
    if sys.platform != "win32" or not python.is_file():
        parser.error("Use Windows with a synced venv or a bundled runtime")
    probes = {case: (python, folder, code) for case, code in CASES.items()}
    if args.refresh or args.restart or args.batch:
        probes = {"current": probes["calendar"]}
    if args.baseline:
        old = args.baseline.resolve()
        probes["baseline"] = (old / "python.exe", old, "import calendar_sync")
    if args.batch:
        print(json.dumps(batch_probe(probes, args.rounds), indent=2))
        return
    if args.reminders:
        statement = "import bridge, adapters, cache, reminder_sync"
        probes = {"current": (python, folder, statement)}
        if args.baseline:
            probes["baseline"] = (old / "python.exe", old, statement)
    if args.refresh or args.restart:
        print(json.dumps(refresh_probe(probes, args.rounds, args.restart), indent=2))
        return
    times = {case: [] for case in probes}
    with TemporaryDirectory(prefix="orchard-timing-") as temp:
        for n in range(args.rounds):
            cases = list(probes)
            for name in cases[n % len(cases):] + cases[:n % len(cases)]:
                executable, cwd, statement = probes[name]
                started = perf_counter()
                subprocess.run([executable, "-E", "-s", "-B", "-X", "utf8", "-c", GUARD + statement],
                               cwd=cwd, env=dict(os.environ, LOCALAPPDATA=temp),
                               capture_output=True, check=True, timeout=45)
                times[name].append(round((perf_counter() - started) * 1000, 1))
    print(json.dumps({"samples_ms": times, "median_ms": {k: median(v) for k, v in times.items()}}, indent=2))


if __name__ == "__main__":
    main()
