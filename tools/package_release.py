#!/usr/bin/env python3
"""Lay out one release folder exactly like the hand-made 6.x releases and zip it.

  macOS:   CarrierSelector v.X - macOS <arch>/  CarrierSelector, CarrierSelector.command,
           README.txt, INSTRUCTION-RU.txt, SHA256.txt
  Linux:   CarrierSelector v.X - Linux x64/     CarrierSelector, CarrierSelector.sh, ...
  Windows: CarrierSelector v.X - Windows x64/   CarrierSelector.cmd, README.txt,
           INSTRUCTION-RU.txt, SHA256.txt, app/ (code + catalog), runtime/ (Python)

Usage:
  package_release.py mac     --label "macOS Apple Silicon" --readme mac_assets/README-Apple-Silicon.txt --binary dist/CarrierSelector --out out
  package_release.py linux   --binary dist/CarrierSelector --out out
  package_release.py windows --runtime build/runtime --out out
Prints the path of the zip it wrote.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import stat
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Every tools.* module carrier_app imports must be shipped: device_lock is an
# unconditional import (the cross-process device lock), so a Windows source
# layout without it cannot start at all.
APP_TOOLS = ("__init__.py", "build_selector_ipcc.py", "device_lock.py",
             "install_prepared_pair.py", "read_phone_carrier_state.py")
JUNK = {"__pycache__", ".DS_Store", "Thumbs.db", "desktop.ini"}


def app_version() -> str:
    text = (ROOT / "carrier_app.py").read_text(encoding="utf-8")
    match = re.search(r'^APP_VERSION = "([0-9.]+)"$', text, re.MULTILINE)
    if not match:
        raise SystemExit("APP_VERSION not found in carrier_app.py")
    return match.group(1)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def copy(src: Path, dst: Path, executable: bool = False) -> None:
    """Copy one release file, refusing a symlinked source.

    ``shutil.copyfile`` follows links, so a link placed where a binary, a README
    or a shipped source file is expected would turn external bytes into a normal
    release file — outside the ``copytree`` guard.  The check runs BEFORE the
    destination folder is created, so a refused copy leaves nothing behind.
    """
    if src.is_symlink():
        raise SystemExit(f"отказ: файл выпуска является символической ссылкой: {src.name}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    os.chmod(dst, 0o755 if executable else 0o644)


def reject_symlinks(root: Path) -> None:
    """Refuse a release input that contains symbolic links.

    ``shutil.copytree`` follows links by default, so a link in the catalog or
    the runtime tree silently pulls bytes from outside the audited folder into
    the archive.  The check runs BEFORE the destination exists, so a refused
    input leaves no partial output.  A ready macOS ``.app`` is never passed
    through here, so its intentional framework links are unaffected.
    """
    if root.is_symlink():
        raise SystemExit(f"отказ: вход выпуска является символической ссылкой: {root}")
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            relative = path.relative_to(root).as_posix()
            raise SystemExit(f"отказ: в папке выпуска найдена символическая ссылка: {relative}")


def copytree(src: Path, dst: Path) -> None:
    reject_symlinks(src)
    shutil.copytree(src, dst, ignore=lambda _d, names: [n for n in names if n in JUNK or n.startswith("._")])


def write_sums(folder: Path) -> None:
    names = sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*")
                   if path.is_file() and path != folder / "SHA256.txt")
    lines = [f"{sha256(folder / name)}  {name}" for name in names]
    # newline="\n": on Windows text mode would write \r\n and break `sha256sum -c`.
    # Use open() instead of write_text() for Python 3.9 compatibility (newline kwarg added in 3.10).
    with open(folder / "SHA256.txt", "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def zip_folder(folder: Path, archive: Path) -> None:
    base = folder.parent
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zipped:
        for path in sorted([folder, *folder.rglob("*")]):
            if any(part in JUNK or part.startswith("._") for part in path.relative_to(base).parts):
                continue
            name = path.relative_to(base).as_posix() + ("/" if path.is_dir() else "")
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            mode = 0o755 if path.is_dir() or os.access(path, os.X_OK) or path.suffix in {".sh", ".command"} \
                or path.name == "CarrierSelector" else 0o644
            info.external_attr = ((stat.S_IFDIR if path.is_dir() else stat.S_IFREG) | mode) << 16
            if path.is_dir():
                info.external_attr |= 0x10
                zipped.writestr(info, b"")
            else:
                info.compress_type = zipfile.ZIP_DEFLATED
                with path.open("rb") as handle:
                    zipped.writestr(info, handle.read())
    with zipfile.ZipFile(archive) as zipped:
        bad = zipped.testzip()
        if bad:
            raise SystemExit(f"broken entry in {archive.name}: {bad}")


def release_folder(out: Path, version: str, label: str) -> Path:
    """The release folder, proven to stay directly inside the output directory.

    ``--label`` comes from the command line, so a value such as ``../x`` or an
    absolute path must not place the tree (and the archive name derived from it)
    outside the requested output directory.
    """
    if not label or not label.strip():
        raise SystemExit("--label must not be empty")
    if any(separator in label for separator in ("/", "\\")) or "\x00" in label:
        raise SystemExit("отказ: метка выпуска не должна содержать разделители пути")
    if label in (".", "..") or label.startswith(".") or label.startswith("~"):
        raise SystemExit("отказ: метка выпуска не должна начинаться с точки или тильды")
    if Path(label).is_absolute() or Path(label).name != label:
        raise SystemExit("отказ: метка выпуска должна быть одним именем, а не путём")
    root = out.resolve()
    folder = (root / f"CarrierSelector v.{version} - {label}")
    resolved = folder.resolve()
    if resolved.parent != root:
        raise SystemExit("отказ: папка выпуска вышла за каталог назначения")
    return folder


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=["mac", "linux", "windows"])
    parser.add_argument("--label")
    parser.add_argument("--readme", type=Path)
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--runtime", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    version = app_version()
    label = args.label or {"linux": "Linux x64", "windows": "Windows x64"}.get(args.kind)
    if not label:
        raise SystemExit("--label is required for mac")
    folder = release_folder(args.out, version, label)
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    copy(ROOT / "INSTRUCTION-RU.txt", folder / "INSTRUCTION-RU.txt")

    if args.kind == "mac":
        copy(args.binary, folder / "CarrierSelector", executable=True)
        copy(ROOT / "mac_assets" / "CarrierSelector.command", folder / "CarrierSelector.command", executable=True)
        copy(args.readme, folder / "README.txt")
        write_sums(folder)
    elif args.kind == "linux":
        copy(args.binary, folder / "CarrierSelector", executable=True)
        copy(ROOT / "linux_assets" / "CarrierSelector.sh", folder / "CarrierSelector.sh", executable=True)
        copy(ROOT / "linux_assets" / "README.txt", folder / "README.txt")
        write_sums(folder)
    else:
        copy(ROOT / "windows_assets" / "CarrierSelector.cmd", folder / "CarrierSelector.cmd")
        copy(ROOT / "windows_assets" / "README.txt", folder / "README.txt")
        app = folder / "app"
        copy(ROOT / "carrier_app.py", app / "carrier_app.py")
        copy(ROOT / "windows_assets" / "launcher.py", app / "launcher.py")
        for name in APP_TOOLS:
            copy(ROOT / "tools" / name, app / "tools" / name)
        copytree(ROOT / "embedded_catalog", app / "embedded_catalog")
        copytree(args.runtime, folder / "runtime")
        write_sums(folder)

    slug = re.sub(r"[^A-Za-z0-9]+", "-", label).strip("-")
    archive = args.out / f"CarrierSelector-v{version}-{slug}.zip"
    zip_folder(folder, archive)
    print(archive)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
