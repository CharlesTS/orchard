"""Run repeatable offline Slint UI regression on Windows without controlling the desktop."""
import argparse
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import zlib

ROOT = Path(__file__).resolve().parents[1]


def build() -> Path:
    env = os.environ.copy()
    tools = ROOT / ".tools"
    if (tools / "cargo/bin/cargo.exe").is_file():
        env.update(CARGO_HOME=str(tools / "cargo"), RUSTUP_HOME=str(tools / "rustup"),
                   PATH=str(tools / "cargo/bin") + os.pathsep + env["PATH"])
    result = subprocess.run(
        ["cargo", "test", "--locked", "--bin", "orchard", "--no-run",
         "--message-format=json-render-diagnostics"], cwd=ROOT, env=env,
        stdout=subprocess.PIPE, encoding="utf-8", check=True,
    )
    for line in result.stdout.splitlines():
        entry = json.loads(line)
        if entry.get("executable") and entry["target"]["name"] == "orchard" and entry["profile"]["test"]:
            return Path(entry["executable"])
    raise RuntimeError("No UI test executable was produced")


def png(snapshot: Path, out: Path) -> None:
    """Encode an unchanged Slint RGBA test frame without a new image dependency."""
    name, dimensions = snapshot.stem.rsplit("-", 1)
    w, h = map(int, dimensions.split("x"))
    rgba = snapshot.read_bytes()
    if len(rgba) != w * h * 4:
        raise ValueError("Unexpected screenshot size")

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    rows = b"".join(b"\x00" + rgba[i:i+w*4] for i in range(0, len(rgba), w*4))
    header = struct.pack(">2I5B", w, h, 8, 6, 0, 0, 0)
    (out / f"{name}.png").write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                                       + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=2, choices=range(1, 51))
    parser.add_argument("--ai-only", action="store_true", help="Only run the offline planner workflow")
    args = parser.parse_args()
    if sys.platform != "win32" or not (ROOT / "providers/icloud/.venv/Scripts/python.exe").exists():
        parser.error("Requires Windows and uv sync --locked in providers/icloud")
    exe = build()
    out = ROOT / "target" / "ui-regression" / str(time.time_ns())
    out.mkdir(parents=True)
    print(f"UI test artifacts: {out}", flush=True)
    results = []
    for index in range(1, args.repeat + 1):
        with TemporaryDirectory(prefix="orchard-qa-", dir=out) as staging:
            base = Path(staging)
            (base / ".orchard-qa").touch()
            phases = ("ai",) if args.ai_only else ("login", "restore", "signed_out", "ai")
            for phase in phases:
                if phase == "ai":
                    base = base / "isolated-ai"
                    base.mkdir()
                    (base / ".orchard-qa").touch()
                env = dict(os.environ, LOCALAPPDATA=str(base), ORCHARD_QA_PHASE=phase)
                command = [exe, "--exact", "ui_tests::desktop_flow", "--ignored", "--nocapture"]
                started = time.monotonic()
                try:
                    run = subprocess.run(command, cwd=ROOT, env=env, capture_output=True,
                                         encoding="utf-8", errors="replace", timeout=125)
                    output = run.stdout + run.stderr
                    passed = "QA PASS " in output and run.returncode == 0
                except subprocess.TimeoutExpired:
                    output, passed = "UI test timed out", False
                for snapshot in base.glob("*.rgba"):
                    png(snapshot, out)
                (out / f"{index}-{phase}.log").write_text(output, encoding="utf-8")
                cases = [s.split("QA PASS ", 1)[1] for s in output.splitlines() if "QA PASS " in s]
                timings = [s.removeprefix("PERF ") for s in output.splitlines() if s.startswith("PERF ")]
                results.append(dict(run=index, phase=phase, passed=passed, checks=cases, timings=timings,
                                    seconds=round(time.monotonic()-started, 2)))
                (out / "results.json").write_text(json.dumps(results, indent=2), "utf-8")
                print(f"[{index}/{args.repeat}] {phase}: {'PASS' if passed else 'FAIL'}", *cases, flush=True)
                if not passed:
                    print(output[-1800:])
                    return 1
    print(sum(len(r["checks"]) for r in results), "checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
