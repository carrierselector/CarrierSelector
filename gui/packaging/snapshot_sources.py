# -*- coding: utf-8 -*-
"""Снимок исходников ядра для проверки «сборка собрана из этих исходников».

Кладёт в целевой каталог копии 12 файлов ядра с сохранением путей и манифест
`SOURCE-SHA256.txt` (`<sha256>  <путь>`). PyInstaller вкладывает каталог в
бандл (`sources`), а `build_report.py --build-report` сверяет с ним загруженный
код целиком: модуль и все вложенные объекты кода.

    python packaging/snapshot_sources.py "$TMPDIR/cs-build-sources"
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CORE = os.path.normpath(os.path.join(HERE, "..", ".."))
MANIFEST = "SOURCE-SHA256.txt"

FILES = (
    "carrier_app.py",
    "tools/__init__.py",
    "tools/build_selector_ipcc.py",
    "tools/build_windows_runtime.py",
    "tools/check_test_discovery.py",
    "tools/device_lock.py",
    "tools/fetch_catalog.py",
    "tools/install_prepared_pair.py",
    "tools/merge_carrier_sets.py",
    "tools/package_release.py",
    "tools/read_phone_carrier_state.py",
    "tools/verify_model_binding.py",
)


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot(target: str, core: str = CORE) -> list[tuple[str, str]]:
    """Пересоздаёт снимок и возвращает [(путь, sha256)]."""
    if os.path.isdir(target):
        shutil.rmtree(target)
    os.makedirs(target)
    rows = []
    for rel in FILES:
        src = os.path.join(core, rel)
        if not os.path.isfile(src):
            raise SystemExit(f"нет файла ядра: {src}")
        dst = os.path.join(target, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(src, dst)
        rows.append((rel, sha256_file(dst)))
    with open(os.path.join(target, MANIFEST), "w", encoding="utf-8", newline="\n") as fh:
        for rel, digest in rows:
            fh.write(f"{digest}  {rel}\n")
    return rows


def main(argv: list[str]) -> int:
    target = argv[1] if len(argv) > 1 else os.path.join(os.environ.get("TMPDIR", "/tmp"), "cs-build-sources")
    rows = snapshot(target)
    for rel, digest in rows:
        print(f"{digest}  {rel}")
    print(f"снимок исходников: {target} ({len(rows)} файлов)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
