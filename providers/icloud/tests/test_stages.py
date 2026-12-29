"""Offline instrumentation tests. No live sessions or user files."""
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

# Match the bridge suite's collection order. urllib3 probes SO_RCVBUF on
# import. Requests made by each test stay blocked by pytest-socket.
import adapters  # noqa: F401
import bridge
import stages


def test_private_exclusive_intervals_and_http(monkeypatch):
    now = 0
    monkeypatch.setattr(stages, "perf_counter_ns", lambda: now * 1_000_000)

    def request(secret):
        nonlocal now
        now += 7
        raise TimeoutError(secret)

    with stages.measure(True) as sample:
        session = SimpleNamespace(request=request)
        stages.observe(session)
        now += 2
        with stages.phase("discovery"):
            now += 3
            with stages.phase("permissions"):
                with pytest.raises(TimeoutError):
                    session.request("not-for-output")
    result = sample.report()
    assert result["provider"] == 12 and result["init"] == 2
    assert result["discovery"] == 3 and result["permissions"] == 7
    assert result["http"] == 7 and result["calls"] == 1
    assert "not-for-output" not in json.dumps(result)


def test_error_has_timings_without_secrets():
    output = BytesIO()
    bridge.run(BytesIO(b'{"kind":"calendar","account":"test","password":"invalid","china":true,"timings":true}\n'), output)
    result = json.loads(output.getvalue())
    assert result["error"] == "auth"
    assert "provider" in result["timings"]
    assert all(isinstance(v, int) for v in result["timings"].values())


@pytest.mark.parametrize(("module", "excluded"), [("reminder_sync", "caldav"), ("calendar_sync", "pyicloud")])
def test_cold_workers_do_not_load_unrelated_stack(tmp_path, module, excluded):
    code = f"import sys, {module}; assert '{excluded}' not in sys.modules"
    subprocess.run([sys.executable, "-B", "-c", code], timeout=45, check=True,
                   cwd=Path(__file__).resolve().parents[1],
                   env=dict(os.environ, LOCALAPPDATA=str(tmp_path)))
