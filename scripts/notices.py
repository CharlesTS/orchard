"""Collect local third-party license notices without downloading dependencies."""

import argparse
import os
import re
import subprocess
import tomllib
from collections import Counter
from email.parser import BytesHeaderParser
from hashlib import sha256
from pathlib import Path

CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
NOTICE = re.compile(
    r"^(?:unlicen[sc]e|licen[sc]es?|copying|notices?|copyright|patents?|authors)(?:[._-]|$)",
    re.I,
)
REVIEW = re.compile(r"LicenseRef|(?:^|\W)(?:A?GPL|LGPL|MPL|EPL|CDDL)\b", re.I)
PRIVATE = re.compile(
    r"(?i)(?:\b[A-Z]:[\\/]|/Users/|/home/|-----BEGIN [\w ]*PRIVATE KEY-----"
    r"|<html\b|(?:password|api[_-]?key|access[_-]?token)\s*[=:]\s*\S+)"
)


def license_files(root: Path, declared: set[str]):
    """Only inspect notice documents, never copy registry or installer metadata."""
    for folder, dirs, files in root.walk():
        dirs[:] = sorted(d for d in dirs if not (folder / d).is_junction())
        for name in sorted(files):
            path = folder / name
            rel = path.relative_to(root)
            if (
                NOTICE.match(name)
                or "licenses" in (d.lower() for d in rel.parts[:-1])
                or rel.as_posix() in declared
            ):
                yield path


def cargo_packages():
    # Lockfiles also describe optional backends and other target platforms.
    # Include proc macros and build dependencies conservatively.
    graph = subprocess.check_output([
        "cargo", "tree", "--locked", "--offline", "--target", "x86_64-pc-windows-msvc",
        "--edges", "normal,build", "--prefix", "none", "--format", "{p}",
    ], encoding="utf-8")
    selected = {tuple(line.split()[:2]) for line in graph.splitlines()}
    home = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo"))
    registries = sorted((home / "registry/src").glob("index.crates.io-*"))
    with Path("Cargo.lock").open("rb") as lock:
        packages = tomllib.load(lock)["package"]
    for pkg in packages:
        if (pkg["name"], "v" + pkg["version"]) not in selected:
            continue
        if not pkg.get("source") and pkg["name"] == "orchard":
            continue
        key = f'{pkg["name"]}-{pkg["version"]}'
        if pkg.get("source") != CRATES_IO or not re.fullmatch(r"[\w.+-]+", key):
            yield key, None, "", set()
            continue
        for registry in registries:
            root = registry / key
            manifest = root / "Cargo.toml"
            if not manifest.is_file() or root.is_symlink() or root.is_junction():
                continue
            with manifest.open("rb") as stream:
                meta = tomllib.load(stream)["package"]
            if (meta["name"], meta["version"]) == (pkg["name"], pkg["version"]):
                yield key, root, meta.get("license", ""), {meta.get("license-file", "")}
                break
        else:
            yield key, None, "", set()


def python_packages(site: Path):
    for root in sorted(site.glob("*.dist-info")):
        if root.is_symlink() or root.is_junction() or not (root / "METADATA").is_file():
            yield root.stem, None, "", set()
            continue
        with (root / "METADATA").open("rb") as stream:
            meta = BytesHeaderParser().parse(stream)
        label = meta.get("License-Expression") or meta.get("License", "")
        if not label or "\n" in label or len(label) > 180:
            label = ", ".join(
                value.split(" :: ")[-1]
                for value in meta.get_all("Classifier", [])
                if value.startswith("License :: ") and value.count(" :: ") >= 2
            )
        declared = set(meta.get_all("License-File", []))
        yield root.stem, root, label, declared | {"licenses/" + s for s in declared}


def generate(output: Path, site: Path) -> None:
    if not site.is_dir() or not any(site.glob("*.dist-info")):
        raise SystemExit("未找到 Python dist-info，请检查打包目录。")
    notes = [
        "Orchard | Third-party notices / 第三方许可声明",
        "",
        "Rust includes Windows x64 normal and build dependencies. See THIRD-PARTY.md for choices.",
        "Python 列出打包目录中的 dist-info。运行时许可另见 Python 自带 LICENSE.txt。",
        "方括号中的编号对应 THIRD-PARTY-LICENSES.txt 内的原始声明，同文只收录一次。",
        "Additional native, LGPL and installer notices are in third-party/.",
    ]
    texts = {}
    review = []
    counts = Counter()
    for kind, packages in [("Rust", cargo_packages()), ("Python", python_packages(site))]:
        notes.extend(["", f"=== {kind} ==="])
        for key, root, label, declared in packages:
            counts[kind] += 1
            title = f"{kind} {key}"
            notes.append(f"\n{title}  |  {label or '未标明'}")
            if root is None:
                review.append(f"{title}  本地缺少可核对的源码或元数据")
                counts["unavailable"] += 1
                continue
            supplements = {"clipboard-win": "clipboard-win", "taffy": "taffy", "rspolib": "rspolib",
                           "lyon_algorithms": "lyon1", "lyon_geom": "lyon1",
                           "lyon_extra": "lyon2", "lyon_path": "lyon2"}
            extra = supplements.get(key.rsplit("-", 1)[0]) if kind == "Rust" else None
            has_license = False
            if extra:
                supplemental = Path("third-party") / (extra + ".txt")
                if not supplemental.is_file():
                    raise SystemExit("Missing supplemental notice " + str(supplemental))
                notes.append("  " + supplemental.as_posix())
                has_license = True
            for path in license_files(root, declared):
                rel = path.relative_to(root).as_posix()
                if key == "tinyhtml-1.3.0" and rel == "LICENSE-MIT":
                    continue  # Upstream shipped an HTML page. Use LICENSE-APACHE.
                try:
                    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4_000_000:
                        raise ValueError
                    text = path.read_text(encoding="utf-8-sig")
                    if not text.strip() or "\0" in text or PRIVATE.search(text):
                        raise ValueError
                except (OSError, ValueError):
                    review.append(f"{title}  无法安全收录 {rel}")
                    continue
                number = sha256(text.encode("utf-8")).hexdigest()[:16]
                texts[number] = text
                notes.append(f"  [{number}] {rel}")
                if not path.name.lower().startswith(("authors", "notice", "copyright", "patent")):
                    has_license = True
            if not has_license:
                review.append(f"{title}  未找到可用许可正文")
                counts["missing"] += 1
            if not label:
                review.append(f"{title}  缺少许可证名称")
    if review:
        raise SystemExit("\n".join(review))
    index = "\n".join(notes) + "\n"
    if PRIVATE.search(index):
        raise SystemExit("清单中疑似含有本机路径或敏感字段，请人工检查。")
    output.mkdir(parents=True, exist_ok=True)
    (output / "THIRD-PARTY-NOTICES.txt").write_text(index, encoding="utf-8-sig")
    with (output / "THIRD-PARTY-LICENSES.txt").open("w", encoding="utf-8-sig") as file:
        for number, text in sorted(texts.items()):
            file.write(f"=== [{number}] ===\n{text}\n\n")
    print(f"Rust {counts['Rust']}, Python {counts['Python']}, texts {len(texts)}, "
          f"unavailable {counts['unavailable']}, missing licenses {counts['missing']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("site_packages", type=Path)
    args = parser.parse_args()
    generate(args.output, args.site_packages)
