#!/usr/bin/env bash
# Сборка бандла: PyInstaller -> дедупликация -> подпись -> проверка.
# Каталог операторских пакетов входит всегда: отдельных вариантов сборки нет.
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${PY:-../venv314build/bin/python}"
export PYINSTALLER_CONFIG_DIR="${PYINSTALLER_CONFIG_DIR:-${TMPDIR:-/tmp}/pyi-cfg}"
OUT="${1:-dist}"
# Снимок исходников: PyInstaller кладёт его в бандл, `--build-report` сверяет
# с ним байткод загруженного ядра.
export CS_SOURCE_SNAPSHOT="${CS_SOURCE_SNAPSHOT:-${TMPDIR:-/tmp}/cs-build-sources}"
"$PY" -B packaging/snapshot_sources.py "$CS_SOURCE_SNAPSHOT"

# Полнота исходного каталога проверяется до упаковки: сборка с усечённым
# каталогом не должна даже начаться. Готовая сборка проверяется отдельно —
# `packaging/verify_dist.py` (локально) и CI после упаковки архива.
# Проверяется и собирается один и тот же каталог: путь приводится к абсолютному
# и экспортируется, spec берёт его же (CS_CATALOG).
CATALOG_DIR="${CS_CATALOG:-../../embedded_catalog}"
if [ ! -f "$CATALOG_DIR/catalog.json" ]; then
    echo "нет каталога операторских пакетов: $CATALOG_DIR" >&2
    exit 2
fi
CS_CATALOG="$(cd "$CATALOG_DIR" && pwd -P)"
export CS_CATALOG
PYTHONPATH="" "$PY" -B - "$CS_CATALOG" <<'PY'
import sys

sys.path.insert(0, "packaging")
import verify_dist

problems = []
print("каталог: " + sys.argv[1])
verify_dist.check_catalog_tree(sys.argv[1], problems)
for problem in problems:
    print("ПРОБЛЕМА " + problem)
raise SystemExit(2 if problems else 0)
PY

"$PY" -B -m PyInstaller --noconfirm --clean --distpath "$OUT" \
    --workpath "${TMPDIR:-/tmp}/pyi-work" packaging/CarrierSelectorGui.spec

shopt -s nullglob
apps=("$OUT"/*.app)
if [ ${#apps[@]} -gt 0 ]; then
    # PyInstaller оставляет рядом распакованный COLLECT: он дублирует .app
    # и содержит те же файлы, поэтому в поставку не идёт.
    for plain in "$OUT"/CarrierSelector; do
        if [ -d "$plain" ] && [ "${plain##*.}" != "app" ]; then
            rm -rf "$plain"
        fi
    done
    for bundle in "${apps[@]}"; do
        # Дедупликация внутри одного бандла: артефакты остаются независимыми.
        PYTHONPATH="" "$PY" -B packaging/dedupe.py "$bundle"
        codesign --force --deep --sign - "$bundle"
        codesign --verify --deep --strict --verbose=2 "$bundle"
    done
else
    for plain in "$OUT"/CarrierSelector; do
        [ -d "$plain" ] || continue
        PYTHONPATH="" "$PY" -B packaging/dedupe.py "$plain"
    done
fi
