#!/usr/bin/env python3
"""Собирает пользовательский ZIP с графическим приложением.

  python make_zip.py CarrierSelector.app --label "macOS Apple Silicon" \
      --readme ../mac_assets/README-Apple-Silicon.txt --out ../release/zip
  python make_zip.py dist/CarrierSelector --label "Linux x64" --kind linux --out out
  python make_zip.py dist/CarrierSelector --label "Windows x64" --kind windows --out out

Раскладка релиза: только приложение и одна инструкция для этой платформы.

  CarrierSelector v<версия> - <платформа>/  CarrierSelector.app | CarrierSelector.exe
      README.txt      объединённая инструкция (GUI, CLI, установка, возврат)
      SHA256.txt      технический список контрольных сумм файлов

Инструкция собирается из общего текста README-base.txt и платформенных
фрагментов README-<kind>.txt: у каждой платформы свои требования, первый
запуск, ключи консоли и ограничения.

ZIP не сохраняет жёсткие ссылки: после распаковки каталог занимает больше места,
чем tar.gz. Это осознанный обмен на совместимость с любой ОС без архиваторов.
Дата внутри архива фиксирована, порядок записей отсортирован: повторная сборка
из тех же файлов даёт тот же ZIP.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import stat
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT.parent
JUNK = {"__pycache__", ".DS_Store", "Thumbs.db", "desktop.ini", "__MACOSX"}
DATE = (2026, 1, 1, 0, 0, 0)


def app_version() -> str:
    text = (CORE / "carrier_app.py").read_text(encoding="utf-8")
    match = re.search(r'^APP_VERSION = "([0-9.]+)"$', text, re.MULTILINE)
    if not match:
        raise SystemExit("APP_VERSION не найден в carrier_app.py")
    return match.group(1)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def layout(src: Path, kind: str) -> list[tuple[Path, str, bool, bool]]:
    """Возвращает (путь, имя в архиве, исполняемый, symlink)."""
    rows = []
    src = src.resolve()
    if src.is_dir() and src.suffix == ".app":
        base = src.name
        rows.append((src, base + "/", True, False))
        for path in sorted(src.rglob("*")):
            if any(part in JUNK or part.startswith("._") for part in path.relative_to(src).parts):
                continue
            name = f"{base}/{path.relative_to(src).as_posix()}"
            if path.is_symlink():
                rows.append((path, name, False, True))
            elif path.is_dir():
                rows.append((path, name + "/", True, False))
            else:
                executable = os.access(path, os.X_OK)
                rows.append((path, name, executable, False))
        return rows
    if src.is_dir():
        base = src.name
        rows.append((src, base + "/", True, False))
        for path in sorted(src.rglob("*")):
            if any(part in JUNK or part.startswith("._") for part in path.relative_to(src).parts):
                continue
            name = f"{base}/{path.relative_to(src).as_posix()}"
            if path.is_symlink():
                rows.append((path, name, False, True))
            elif path.is_dir():
                rows.append((path, name + "/", True, False))
            else:
                rows.append((path, name, os.access(path, os.X_OK), False))
        return rows
    base = src.name
    rows.append((src, base, True, False))
    return rows


def write_zip(folder: Path, archive: Path, rows: list[tuple[Path, str, bool, bool]]) -> None:
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zipped:
        written_dirs = set()
        for path, name, executable, is_link in rows:
            prefix = folder.name + "/"
            if name != prefix and not name.startswith(prefix):
                continue
            if name.endswith("/"):
                if name in written_dirs:
                    continue
                written_dirs.add(name)
                info = zipfile.ZipInfo(name, date_time=DATE)
                info.external_attr = (stat.S_IFDIR | 0o755) << 16
                zipped.writestr(info, b"")
                continue
            target = name[len(prefix):] if name.startswith(prefix) else name
            info = zipfile.ZipInfo(prefix + target, date_time=DATE)
            if is_link:
                link = os.readlink(path)
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                zipped.writestr(info, link)
            else:
                mode = 0o755 if executable else 0o644
                info.external_attr = (stat.S_IFREG | mode) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                with path.open("rb") as handle:
                    zipped.writestr(info, handle.read())
    with zipfile.ZipFile(archive) as zipped:
        bad = zipped.testzip()
        if bad:
            raise SystemExit(f"повреждённая запись в архиве: {bad}")


def read_fragments(path: Path) -> dict[str, str]:
    """Платформенный фрагмент: блоки вида «===имя===» и текст до следующего."""
    blocks: dict[str, list[str]] = {}
    current = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("===") and line.endswith("==="):
            current = line.strip("=").strip()
            blocks[current] = []
        elif current is not None:
            blocks[current].append(line)
    return {name: "\n".join(lines).strip("\n") for name, lines in blocks.items()}


def build_readme(assets: Path, kind: str, version: str, label: str,
                 app_name: str, launcher: str) -> str:
    """Общая инструкция плюс блоки, относящиеся к этой платформе."""
    base = (assets / "README-base.txt").read_text(encoding="utf-8")
    platform = read_fragments(assets / f"README-{kind}.txt")
    titles = {
        "mac": "2. ПЕРВЫЙ ЗАПУСК НА macOS",
        "windows": "2. ПЕРВЫЙ ЗАПУСК В WINDOWS",
        "linux": "2. ПЕРВЫЙ ЗАПУСК В LINUX",
    }
    # Должно совпадать с `carrier_app.state_root`: LOCALAPPDATA в Windows,
    # Application Support в macOS, XDG_STATE_HOME или ~/.local/state в Linux.
    log_dirs = {
        "mac": "~/Library/Application Support/CarrierSelector/logs",
        "windows": "%LOCALAPPDATA%\\CarrierSelector\\logs",
        "linux": "~/.local/state/CarrierSelector/logs (или $XDG_STATE_HOME/CarrierSelector/logs)",
    }
    text = base
    for name in ("requirements", "first_run", "gui_keys", "console", "limits"):
        if name not in platform:
            raise SystemExit(f"в README-{kind}.txt нет блока ==={name}===")
        text = text.replace("{" + name + "}", platform[name])
    # Что именно лежит в папке сборки: у Windows и Linux это вложенная папка
    # приложения (onedir), у macOS — пакет .app. Строка попадает в «СОСТАВ
    # АРХИВА», поэтому она обязана совпадать с фактической раскладкой ZIP.
    app_entry = {
        "mac": "CarrierSelector.app — программа (окно с журналом операций)",
        "windows": ("CarrierSelector\\CarrierSelector.exe — окно; рядом "
                    "CarrierSelector-cli.exe — консоль;\n"
                    "      папка CarrierSelector\\_internal\\ — библиотеки и каталог профилей"),
        "linux": ("CarrierSelector/CarrierSelector — окно (--cs-cli — консоль);\n"
                  "      папка CarrierSelector/_internal/ — библиотеки и каталог профилей"),
    }[kind]
    mac_arch, mac_ci = (
        ("Intel (x86_64)", "Intel") if "intel" in label.lower() else
        ("Apple Silicon (arm64)", "Apple Silicon") if "apple silicon" in label.lower() else
        ("выбранной сборки: Apple Silicon (arm64) или Intel (x86_64)", "Apple Silicon и Intel")
    )
    replacements = {
        "{version}": version, "{label}": label, "{launcher}": launcher,
        "{app_entry}": app_entry, "{first_run_title}": titles[kind],
        "{log_dir}": log_dirs[kind],
        "{mac_arch}": mac_arch, "{mac_ci}": mac_ci,
    }
    for token, value in replacements.items():
        text = text.replace(token, value)
    if "{" in text.replace("{{", ""):
        left = sorted({part.split("}", 1)[0] for part in text.split("{")[1:] if "}" in part})
        raise SystemExit(f"в README остались подстановки: {left[:5]}")
    return text


def write_sums(folder: Path) -> None:
    names = sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*")
                   if p.is_file() and p.name != "SHA256.txt")
    with open(folder / "SHA256.txt", "w", encoding="utf-8", newline="\n") as handle:
        for name in names:
            handle.write(f"{sha256(folder / name)}  {name}\n")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("source")
    parser.add_argument("--label", required=True, help="например 'macOS Apple Silicon'")
    parser.add_argument("--kind", default="mac", choices=("mac", "linux", "windows"))
    parser.add_argument("--readme", default="", help="свой README.txt вместо шаблона packaging/assets")
    parser.add_argument("--launcher", default="", help="команда запуска для README")
    parser.add_argument("--out", default="out")
    args = parser.parse_args(argv)

    version = app_version()
    source = Path(args.source)
    if not source.exists():
        raise SystemExit(f"нет {source}")

    work = Path(tempfile.mkdtemp(prefix="cs-zip-"))
    try:
        folder = work / f"CarrierSelector v{version} - {args.label}"
        folder.mkdir(parents=True)
        rows_src = layout(source, args.kind)
        for path, name, executable, is_link in rows_src:
            dest = folder / name
            if name.endswith("/"):
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            if is_link:
                os.symlink(os.readlink(path), dest)
            else:
                shutil.copy2(path, dest)
                os.chmod(dest, 0o755 if executable else 0o644)
        assets = Path(__file__).resolve().parent / "assets"
        launchers = {"mac": "{app}/Contents/MacOS/{stem}", "linux": "./{stem}", "windows": "{stem}.exe"}
        app_name = source.name
        launcher = args.launcher or launchers[args.kind].format(
            app=app_name, stem=app_name[: -len(".app")] if app_name.endswith(".app") else source.stem)
        if args.readme:
            shutil.copy2(args.readme, folder / "README.txt")
        else:
            (folder / "README.txt").write_text(
                build_readme(assets, args.kind, version, args.label, app_name, launcher),
                encoding="utf-8", newline="\n")
        write_sums(folder)

        out = Path(args.out) if Path(args.out).is_absolute() else (Path.cwd() / args.out)
        out.mkdir(parents=True, exist_ok=True)
        slug = "-".join(args.label.replace("/", " ").split())
        archive = out / f"CarrierSelector-v{version}-{slug}.zip"
        rows = layout(folder, args.kind)
        write_zip(folder, archive, rows)
        print(archive)
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
