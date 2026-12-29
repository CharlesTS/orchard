"""Run offline iCloud and AI regression against the extracted Orchard runtime.

Run with the packaged icloud/python.exe -B. Only pytest and its supporting
tools come from the project's locked development environment.
"""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    provider = root / "providers/icloud"
    runtime = Path(sys.executable).resolve().parent
    if runtime.name != "icloud" or not (runtime / "python312._pth").is_file():
        raise SystemExit("Use the extracted build's icloud/python.exe -B")
    with TemporaryDirectory(dir=root / ".tools/qa") as temp:
        os.environ.update(LOCALAPPDATA=temp, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
        import ai_provider
        import bridge
        import adapters
        import pyicloud
        import reminder_rules
        import reminder_sync
        import requests
        import urllib3

        for module in (ai_provider, bridge, adapters, pyicloud, reminder_rules, reminder_sync, requests, urllib3):
            if not Path(module.__file__).resolve().is_relative_to(runtime):
                raise SystemExit(f"{module.__name__} came from outside the build")
        sys.path.append(str(provider / ".venv/Lib/site-packages"))
        import pytest

        return pytest.main([
            "-p", "pytest_socket", "--disable-socket", "-p", "no:cacheprovider",
            "-o", "pythonpath=", "--import-mode=importlib", "-q", "--tb=short",
            str(provider / "tests/test_reminder_sync.py"),
            str(provider / "tests/test_connection.py"),
            str(provider / "tests/test_calendar_sync.py"),
            str(provider / "tests/test_vault.py"),
            str(provider / "tests/test_ai_provider.py"),
        ])


if __name__ == "__main__":
    raise SystemExit(main())
