"""Build a Windows x64 ZIP from the locked Rust and uv projects."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile

from notices import generate

ROOT = Path(__file__).resolve().parents[1]
PROVIDER = ROOT / "providers/icloud"
PYTHON = "3.12.14"
TOOLS = ROOT / ".tools"
RUNTIME = TOOLS / "portable" / f"cpython-{PYTHON}-windows-x86_64-none"


def run(*args: str | Path, cwd: Path = ROOT) -> None:
    subprocess.run(args, cwd=cwd, check=True)


def corresponding_source(app: Path) -> None:
    out = app / "third-party/sources"
    out.mkdir()
    remaining = {"certifi", "fido2", "recurring-ical-events", "x-wr-timezone"}
    for p in tomllib.loads((PROVIDER / "uv.lock").read_text("utf-8"))["package"]:
        if p["name"] not in remaining:
            continue
        source = p["sdist"]
        url = source["url"]
        if not url.startswith("https://files.pythonhosted.org/"):
            raise ValueError("Unexpected package host")
        filename = url.rsplit("/", 1)[1]
        cache = TOOLS / "release" / filename
        if cache.exists():
            blob = cache.read_bytes()
        else:
            with urlopen(url, timeout=60) as response:
                blob = response.read()
        if "sha256:" + hashlib.sha256(blob).hexdigest() != source["hash"]:
            raise ValueError(f"Wrong source archive: {filename}")
        (out / filename).write_bytes(blob)
        remaining.remove(p["name"])
    if remaining:
        raise ValueError(f"Missing source packages: {remaining}")


def prepare_python(dest: Path, work: Path) -> None:
    if not (RUNTIME / "python.exe").exists():
        run("uv", "python", "install", PYTHON, "--install-dir", RUNTIME.parent,
            "--no-bin", "--no-registry")
    dest.mkdir()
    for name in ("LICENSE.txt", "python.exe", "python3.dll", "python312.dll"):
        shutil.copy2(RUNTIME / name, dest)
    shutil.copytree(RUNTIME / "DLLs", dest / "DLLs",
                    ignore=shutil.ignore_patterns("*test*", "_tkinter.pyd", "tcl*.dll", "tk*.dll"))
    shutil.copytree(RUNTIME / "Lib", dest / "Lib",
                    ignore=shutil.ignore_patterns("__pycache__", "site-packages", "ensurepip",
                                                  "idlelib", "tkinter", "*.pyc"))
    # A private search path excludes system/user site-packages and the working directory.
    (dest / "python312._pth").write_text(".\nDLLs\nLib\nLib/site-packages\n", encoding="ascii")
    requirements = work / "requirements.txt"
    run("uv", "export", "--locked", "--no-dev", "--no-emit-project", "--no-header",
        "--quiet", "--output-file", requirements, cwd=PROVIDER)
    site = dest / "Lib/site-packages"
    run("uv", "pip", "install", "--python", RUNTIME / "python.exe",
        "--target", site, "--link-mode", "copy", "--require-hashes", "--only-binary", ":all:",
        "-r", requirements)
    # Both wheels own urllib3/*. The embedded interpreter skips the upstream
    # urllib3_future.pth startup merge. Apply its precedence once at build time
    # so parallel installs cannot leave a mixture of incompatible modules.
    if (site / "urllib3_future.pth").is_file():
        shutil.copytree(site / "urllib3_future", site / "urllib3", dirs_exist_ok=True)
    for name in ("bridge.py", "ai_provider.py", "adapters.py", "calendar_sync.py", "reminder_sync.py",
                 "reminder_rules.py", "vault.py", "cache.py", "stages.py", "dav_reader.py"):
        shutil.copy2(PROVIDER / name, dest)
    generate(dest.parent, site)


def probe(dest: Path) -> None:
    # Import separately so a missing DLL or dependency is diagnosable without
    # exposing application errors or sending a login request.
    run(dest / "python.exe", "-E", "-s", "-B", "-X", "utf8", "-c",
        "import ai_provider, adapters, calendar_sync, reminder_sync, vault, cache, sqlite3; from tzlocal import get_localzone; get_localzone()")
    result = subprocess.run(
        [dest / "python.exe", "-E", "-s", "-B", "-X", "utf8", dest / "bridge.py"],
        input=b"{}\n", capture_output=True, check=True, timeout=40,
    )
    if json.loads(result.stdout) != {"status": "error", "error": "unsupported"}:
        raise RuntimeError("Offline adapter check failed")
    print("Offline iCloud adapter probe passed")


def package() -> None:
    if sys.platform != "win32" or sys.version_info[:2] != (3, 12):
        raise SystemExit("Run with Python 3.12 on Windows x64")
    os.chdir(ROOT)
    TOOLS.mkdir(exist_ok=True)
    os.environ.setdefault("UV_CACHE_DIR", str(TOOLS / "uv-cache"))
    os.environ["UV_PYTHON"] = "3.12"
    if (TOOLS / "cargo/bin/cargo.exe").exists():
        os.environ["CARGO_HOME"] = str(TOOLS / "cargo")
        os.environ["RUSTUP_HOME"] = str(TOOLS / "rustup")
        os.environ["PATH"] = str(TOOLS / "cargo/bin") + os.pathsep + os.environ["PATH"]
    version = tomllib.loads(Path("Cargo.toml").read_text("utf-8"))["package"]["version"]
    name = f"Orchard-{version}-windows-x64"
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    target = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target")).resolve()
    messages = subprocess.check_output(["cargo", "build", "--release", "--locked",
        "--message-format=json-render-diagnostics", "--target-dir", target], text=True)
    icons = [Path(m["out_dir"]) / "orchard.ico" for m in map(json.loads, messages.splitlines())
             if m["reason"] == "build-script-executed" and (Path(m["out_dir"]) / "orchard.ico").is_file()]
    if len(icons) != 1:
        raise RuntimeError("Expected one Orchard build icon")
    with tempfile.TemporaryDirectory(dir=TOOLS, prefix="stage-") as path:
        work = Path(path)
        app = work / name
        app.mkdir()
        shutil.copy2(target / "release/orchard.exe", app / "Orchard.exe")
        shutil.copy2(ROOT / "README.md", app / "README.txt")
        shutil.copy2(ROOT / "README.zh-CN.md", app / "README.zh-CN.txt")
        shutil.copy2(icons[0], app / "Orchard.ico")
        for doc in ("THIRD-PARTY.md", "CHANGELOG.md", "SECURITY.md", "LICENSE", "NOTICE"):
            shutil.copy2(ROOT / doc, app / doc)
        shutil.copytree(ROOT / "third-party", app / "third-party")
        corresponding_source(app)
        shutil.copy2(PROVIDER / "README.md", app / "iCloud.txt")
        prepare_python(app / "icloud", work)
        probe(app / "icloud")
        archive = work / f"{name}.zip"
        # uv's CLI launchers point at the build host and are not used by Orchard.
        launchers = app / "icloud/Lib/site-packages/bin"
        with ZipFile(archive, "w", ZIP_DEFLATED, compresslevel=6) as bundle:
            for file in sorted(app.rglob("*")):
                if file.is_file() and not file.is_relative_to(launchers):
                    bundle.write(file, file.relative_to(work))
        with ZipFile(archive) as bundle:
            if bundle.testzip() is not None:
                raise RuntimeError("ZIP checksum verification failed")
        with archive.open("rb") as content:
            digest = hashlib.file_digest(content, "sha256").hexdigest()
        output = dist / archive.name
        archive.replace(output)
        output.with_suffix(".zip.sha256").write_text(f"{digest}  {archive.name}\n", "ascii")
        print(output, digest)


if __name__ == "__main__":
    package()
