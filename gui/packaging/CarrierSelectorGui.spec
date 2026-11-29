# -*- mode: python ; coding: utf-8 -*-
"""Экспериментальная сборка CarrierSelector.app (этап C, прототип).

Собирается из `gui/launcher.py`: тот же файл работает и окном, и
дочерним CLI (`--cs-cli`). Ядро `carrier_app.py` не изменяется.

Каталог операторских пакетов (`embedded_catalog`, 437 МБ) входит в сборку
всегда: автономная сборка без него непригодна, вариантов сборки нет.
"""

import os
import sys
import tempfile
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

HERE = os.path.abspath(os.path.dirname(SPEC))  # noqa: F821
GUI = os.path.dirname(HERE)
REPO = os.path.dirname(GUI)
CORE = REPO

datas = [
    (os.path.join(GUI, "assets", name), "assets")
    for name in (
        "logo-dark.png",
        "logo-light.png",
        "logo-dark-2x.png",
        "logo-light-2x.png",
        "logo-64.png",
        "logo-96.png",
        "logo-128.png",
        "logo-144.png",
        "logo-192.png",
        "CarrierSelector.icns",
    )
]
# Снимок исходников ядра: по нему `--build-report` сверяет готовое приложение
# с исходниками (манифест + байткод загруженного carrier_app).
SNAPSHOT = os.environ.get("CS_SOURCE_SNAPSHOT") or os.path.join(tempfile.gettempdir(), "cs-build-sources")
if not os.path.isfile(os.path.join(SNAPSHOT, "SOURCE-SHA256.txt")):
    raise SystemExit(f"нет снимка исходников: {SNAPSHOT} (см. packaging/snapshot_sources.py)")
datas.append((SNAPSHOT, "sources"))

# Каталог профилей обязателен: без него пункты 1–3 и 7 работать не могут.
# Путь задаёт `build_app.sh` (CS_CATALOG): проверяется и собирается один каталог,
# иначе preflight мог бы проверить не тот каталог, который попадёт в бандл.
CATALOG = os.path.abspath(os.environ.get("CS_CATALOG") or os.path.join(CORE, "embedded_catalog"))
if not os.path.isdir(CATALOG) or not os.path.isfile(os.path.join(CATALOG, "catalog.json")):
    raise SystemExit(f"нет каталога операторских пакетов: {CATALOG} (см. tools/fetch_catalog.py)")
datas.append((CATALOG, "embedded_catalog"))

binaries = []
hiddenimports = ["carrier_app"]
packages = ["pymobiledevice3", "cryptography"]
if sys.platform == "win32":
    # Псевдоконсоль окна: pywinpty несёт свои DLL, их нужно собрать целиком.
    packages.append("winpty")
for package in packages:
    data, bins, hidden = collect_all(package)
    if package == "winpty":
        # Пакет несёт собственные тесты: в поставке они не нужны, а гейт
        # чистоты архива отвергает любые пути с tests/.
        data = [item for item in data
                if "winpty/tests" not in item[0].replace("\\", "/")]
        hidden = [name for name in hidden if not name.startswith("winpty.tests")]
    datas += data
    binaries += bins
    hiddenimports += hidden

a = Analysis(
    [os.path.join(GUI, "launcher.py")],
    pathex=[GUI, CORE],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "IPython", "matplotlib"],
    noarchive=False,
    optimize=0,
)
# Уведомления сторонних компонентов. Список выводится из TOC самой сборки, а не
# из отдельного перечня: новая зависимость не может остаться без правового
# текста, а удалённая — не тянет за собой лишнюю запись.
sys.path.insert(0, HERE)
import notices  # noqa: E402

_notice_modules = notices.module_names(list(a.pure))
_NOTICE = notices.write(
    Path(tempfile.gettempdir()) / "cs-notices" / notices.NOTICE_NAME,
    _notice_modules, "6.5.2")
a.datas.append((notices.NOTICE_NAME, str(_NOTICE), "DATA"))
# Инвентарь сборки кладётся рядом: он записывает соответствие «модуль →
# дистрибутив → версия» на момент сборки, поэтому проверка видит и чистый Python
# из PYZ, и не зависит от метаданных на машине проверки. Модуль без
# соответствия останавливает сборку: молча пропустить его нельзя.
try:
    _INVENTORY = notices.write_inventory(
        Path(tempfile.gettempdir()) / "cs-notices" / notices.INVENTORY_NAME,
        _notice_modules)
except notices.InventoryError as exc:
    raise SystemExit(f"уведомления: {exc}")
a.datas.append((notices.INVENTORY_NAME, str(_INVENTORY), "DATA"))

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CarrierSelector",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=os.environ.get("CARRIER_SELECTOR_TARGET_ARCH"),
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(GUI, "assets", "CarrierSelector.icns"),
)

# На Windows окно не может быть консолью, поэтому рядом кладётся отдельный
# консольный бинарник: его запускает ConPTY как дочерний CLI.
exe_cli = None
if sys.platform == "win32":
    exe_cli = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="CarrierSelector-cli",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,
        disable_windowed_traceback=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )

targets = [exe] + ([exe_cli] if exe_cli is not None else [])
coll = COLLECT(
    *targets,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="CarrierSelector",
)

# BUNDLE существует только на macOS: на Linux и Windows COLLECT уже готов.
app = None
if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="CarrierSelector.app",
        icon=os.path.join(GUI, "assets", "CarrierSelector.icns"),
        bundle_identifier="com.carrierselector.app",
        version="6.5.2",
        info_plist={
            "CFBundleName": "CarrierSelector",
            "CFBundleDisplayName": "CarrierSelector",
            "CFBundleShortVersionString": "6.5.2",
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
        },
    )
