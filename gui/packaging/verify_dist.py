# -*- coding: utf-8 -*-
"""Проверка собранного бандла: содержимое, снимок исходников, подпись, каталог.

    python packaging/verify_dist.py dist/CarrierSelector.app

Каталог операторских пакетов обязателен: проверяется его полный состав.

Код 2 — бандл не годится в поставку.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import plistlib
import subprocess
import sys
from pathlib import Path

MANIFEST = "SOURCE-SHA256.txt"
# Снимок обязан содержать ровно эти файлы: пустой манифест — не доказательство.
EXPECTED_SOURCES = (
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
FULL_FILES = 69544
FULL_ROOTS = 57


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def find(root: str, relative: str) -> str:
    for base in (os.path.join(root, "Contents", "Frameworks"),
                 os.path.join(root, "Contents", "Resources"),
                 os.path.join(root, "Contents", "MacOS"),
                 root):
        candidate = os.path.join(base, relative)
        if os.path.exists(candidate):
            return candidate
    return ""


def check_snapshot(root: str, problems: list[str]) -> int:
    manifest = find(root, os.path.join("sources", MANIFEST))
    if not manifest:
        problems.append("нет снимка исходников (sources/SOURCE-SHA256.txt)")
        return 0
    folder = os.path.dirname(manifest)
    checked = 0
    seen: set[str] = set()
    with open(manifest, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            digest, _, rel = line.partition("  ")
            path = os.path.join(folder, rel)
            if not os.path.isfile(path):
                problems.append(f"в снимке нет файла: {rel}")
                continue
            actual = sha256_file(path)
            if actual != digest:
                problems.append(f"хэш снимка не совпадает: {rel}")
                continue
            seen.add(rel)
            checked += 1
    for rel in EXPECTED_SOURCES:
        if rel not in seen:
            problems.append(f"снимок неполный, нет записи: {rel}")
    return checked


def check_catalog_tree(tree: str, problems: list[str]) -> None:
    """Полнота исходного каталога: столько же файлов и версий, сколько в бандле."""
    files = sum(len(names) for _, _, names in os.walk(tree))
    roots = sum(1 for name in os.listdir(tree) if os.path.isdir(os.path.join(tree, name)))
    if files != FULL_FILES or roots != FULL_ROOTS:
        problems.append(f"каталог неполный: файлов {files} (ожидалось {FULL_FILES}), "
                        f"версий {roots} (ожидалось {FULL_ROOTS})")


def check_catalog(root: str, problems: list[str]) -> str:
    catalog = find(root, os.path.join("embedded_catalog", "catalog.json"))
    if not catalog:
        problems.append("нет embedded_catalog/catalog.json")
        return ""
    check_catalog_tree(os.path.dirname(catalog), problems)
    return catalog


def check_signature(root: str, problems: list[str]) -> None:
    """Подпись Apple есть только у .app: на Linux и Windows проверять нечего."""
    if sys.platform != "darwin":
        return
    result = subprocess.run(["codesign", "--verify", "--deep", "--strict", root],
                            capture_output=True, text=True)
    if result.returncode != 0:
        problems.append("подпись не проходит проверку: " + (result.stderr.strip() or result.stdout.strip()))


def check_bundle_metadata(root: str, problems: list[str]) -> str:
    """Версия и исполняемый файл из Info.plist — только у .app (macOS).

    У onedir-сборок Linux и Windows ни plist, ни «Contents/MacOS» не бывает:
    версию там проверяют приёмка архива и `--build-report`.
    """
    if sys.platform != "darwin" or not root.endswith(".app"):
        return ""
    info = os.path.join(root, "Contents", "Info.plist")
    if not os.path.isfile(info):
        problems.append("нет Contents/Info.plist")
        return ""
    with open(info, "rb") as fh:
        data = plistlib.load(fh)
    version = str(data.get("CFBundleShortVersionString", ""))
    if not version:
        problems.append("в Info.plist нет CFBundleShortVersionString")
    executable = os.path.join(root, "Contents", "MacOS", str(data.get("CFBundleExecutable", "")))
    if not os.path.isfile(executable):
        problems.append("нет исполняемого файла бандла")
    return version


def check_notices(root: str, problems: list[str]) -> int:
    """Правовые тексты упакованных компонентов: файл есть и покрывает их все.

    Проверка независима от сборки: она берёт записанный на сборке инвентарь
    модулей чистого Python (`BUILD-INVENTORY.txt`, включая PYZ), требует
    содержательный раздел для каждого дистрибутива и отказывает, если инвентаря
    нет или он пуст. Именно так отсутствие Pillow, psutil и qh3 и было
    пропущено. Нативные библиотеки покрываются через дистрибутив своего модуля.
    """
    try:
        import notices
    except ImportError:  # pragma: no cover - packaging всегда рядом
        problems.append("нет модуля packaging/notices.py")
        return 0
    path = notices.find_notice(Path(root))
    if path is None:
        problems.append(f"нет {notices.NOTICE_NAME} в бандле")
        return 0
    text = path.read_text(encoding="utf-8", errors="replace")
    if len(text) < 5000:
        problems.append(f"{notices.NOTICE_NAME} подозрительно короткий: {len(text)} символов")
    # Сверка идёт с инвентарём сборки (включая PYZ) и с записанным на сборке
    # соответствием «модуль → дистрибутив»: обход файлов не видел чистый Python,
    # а без соответствия потеря метаданных молча убирала бы компонент.
    # Отсутствие или пустота инвентаря — отказ, а не переход к обходу файлов.
    problems.extend(notices.notice_problems(Path(root)))
    components, _ = notices.inventory_components(Path(root))
    return len(components)


def check_links(root: str, problems: list[str]) -> int:
    dangling = 0
    for folder, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(folder, name)
            if os.path.islink(path) and not os.path.exists(path):
                dangling += 1
                if dangling <= 5:
                    problems.append(f"битая ссылка: {os.path.relpath(path, root)}")
    if dangling > 5:
        problems.append(f"битых ссылок всего: {dangling}")
    return dangling


def verify(root: str) -> tuple[list[str], dict]:
    problems: list[str] = []
    if not os.path.isdir(root):
        return [f"нет каталога {root}"], {}
    version = check_bundle_metadata(root, problems)
    checked = check_snapshot(root, problems)
    catalog = check_catalog(root, problems)
    check_signature(root, problems)
    dangling = check_links(root, problems)
    components = check_notices(root, problems)
    stats = {
        "version": version,
        "sources": checked,
        "catalog": catalog,
        "dangling": dangling,
        "components": components,
        "files": sum(len(files) for _, _, files in os.walk(root)),
    }
    return problems, stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Проверка собранного бандла CarrierSelector")
    parser.add_argument("bundle")
    args = parser.parse_args(argv)
    problems, stats = verify(args.bundle)
    if stats:
        print(f"BUNDLE {os.path.basename(args.bundle)} version={stats['version']} "
              f"files={stats['files']} sources={stats['sources']} dangling={stats['dangling']} "
              f"components={stats.get('components', 0)}")
    for problem in problems:
        print(f"ПРОБЛЕМА {problem}")
    if problems:
        print("VERIFY-DIST mismatch")
        return 2
    print("VERIFY-DIST ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
