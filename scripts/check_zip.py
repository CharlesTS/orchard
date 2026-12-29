"""Extract into a new directory and check the Windows package offline."""

import argparse
import hashlib
import json
import os
from tempfile import TemporaryDirectory
from pathlib import Path
import subprocess
from zipfile import ZipFile

from package import probe


def check_vault(runtime: Path, output: Path) -> None:
    """Use only the bundled runtime, a temporary DPAPI vault and fake inputs."""
    with TemporaryDirectory(dir=output) as temp:
        def call(data):
            result = subprocess.run(
                [runtime / "python.exe", "-E", "-s", "-B", "-X", "utf8", runtime / "bridge.py"],
                env=dict(os.environ, LOCALAPPDATA=temp),
                input=(json.dumps(data) + "\n").encode(), timeout=30, capture_output=True, check=True,
            )
            if result.stderr:
                raise ValueError("Unexpected provider diagnostics")
            return json.loads(result.stdout)

        data = dict(vault="save", account="offline@example.invalid", password="mock-only-test-code", china=True)
        if call(data) != {"status": "saved"}:
            raise ValueError("Bundled vault save failed")
        file = Path(temp) / "Orchard/icloud.dpapi"
        if any(data[key].encode() in file.read_bytes() for key in ("account", "password")):
            raise ValueError("Unexpected plaintext in test vault")
        loaded = call({"vault": "load"})
        if loaded.get("password") != data["password"] or loaded.get("account") != data["account"]:
            raise ValueError("Bundled vault restore failed")
        scope = dict(account=data["account"], china=True, start="2026-01-01", end="2026-04-01")
        probe_code = """
import cache,json,sys
req=json.load(sys.stdin)
for kind in ("calendar", "reminder"):
    ticket = cache.begin(dict(req, kind=kind))
    checkpoint = {"token": "offline-test-marker-" + kind}
    if sys.argv[1] == "write":
        if not cache.finish(ticket, dict(status="ok",items=[],targets=[],target=""), checkpoint):
            raise ValueError("cache write failed")
    elif cache.restore(ticket) != checkpoint:
        raise ValueError("checkpoint mismatch")
"""
        for action in ("write", "read"):
            subprocess.run([runtime / "python.exe", "-E", "-s", "-B", "-X", "utf8", "-c", probe_code, action],
                           env=dict(os.environ, LOCALAPPDATA=temp), input=json.dumps(scope).encode(),
                           capture_output=True, check=True, timeout=30)
        cache_file = file.with_name("icloud-cache.sqlite3")
        cached = call(dict(scope, cache="load"))
        if (not cached.get("calendar") or cached["calendar"]["data"]["status"] != "ok"
                or not cached.get("reminder") or cached["reminder"]["data"]["status"] != "ok"
                or "offline-test-marker" in json.dumps(cached)
                or b"offline-test-marker" in cache_file.read_bytes()
                or data["account"].encode() in cache_file.read_bytes()):
            raise ValueError("Packaged DPAPI snapshot failed")
        if call({"vault": "clear"}) != {"status": "saved"} or file.exists() or cache_file.exists():
            raise ValueError("Bundled vault clear failed")
        print("Packaged Windows DPAPI vault/cache and cross-process checkpoints passed")


def verify(zip_path: Path, output: Path) -> None:
    checksum = zip_path.with_suffix(".zip.sha256").read_text("ascii").split()[0]
    with zip_path.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != checksum:
            raise ValueError("SHA-256 mismatch")
    output.mkdir(parents=True, exist_ok=False)
    with ZipFile(zip_path) as bundle:
        for entry in bundle.namelist():
            parts = Path(entry).parts
            if not parts or parts[0] != zip_path.stem or ".." in parts:
                raise ValueError("Unexpected archive path")
            if Path(entry).suffix.lower() in {".db", ".sqlite", ".sqlite3", ".env", ".log", ".dpapi", ".cookies", ".session"}:
                raise ValueError("Unexpected private data file")
        bundle.extractall(output)
    app = output / zip_path.stem
    if list(app.rglob("vcruntime*.dll")):
        raise ValueError("The release uses Microsoft's separately installed x64 runtime")
    if len(list((app / "third-party/sources").glob("*.tar.gz"))) != 4:
        raise ValueError("Missing corresponding source")
    for name in ("LICENSE", "NOTICE", "THIRD-PARTY.md", "THIRD-PARTY-NOTICES.txt", "THIRD-PARTY-LICENSES.txt", "Orchard.ico"):
        if not (app / name).is_file():
            raise ValueError("Missing " + name)
    with (app / "Orchard.exe").open("rb") as file:
        file.seek(0x3C)
        file.seek(int.from_bytes(file.read(4), "little"))
        if file.read(6) != b"PE\x00\x00\x64\x86":
            raise ValueError("Expected an x86-64 PE executable")
    runtime = app / "icloud"
    probe(runtime)
    check_vault(runtime, output)
    # The invalid format is rejected in parse() before any network client is made.
    data = dict(kind="calendar", account="offline@example.invalid", password="invalid",
                china=False, start="2026-01-01", end="2026-02-01")
    result = subprocess.run(
        [runtime / "python.exe", "-E", "-s", "-B", "-X", "utf8", runtime / "bridge.py"],
        input=(json.dumps(data) + "\n").encode(), timeout=45, capture_output=True, check=True,
    )
    if json.loads(result.stdout) != {"status": "error", "error": "auth"} or result.stderr:
        raise ValueError("Expected a sanitized local validation failure")
    print(f"Verified {zip_path.name} ({zip_path.stat().st_size:,} bytes) SHA-256 {checksum}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("zip", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    verify(args.zip.resolve(), args.destination.resolve())
