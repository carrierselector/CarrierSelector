#!/usr/bin/env bash
# DMG для распространения.
#
# Образ собирается копированием в примонтированный HFS+ (`ditto` документированно
# сохраняет жёсткие ссылки, man ditto), а не напрямую `hdiutil create -srcfolder`:
# так результат можно проверить до публикации. ZIP жёсткие ссылки не сохраняет.
#
# Подпись остаётся ad-hoc (см. build_app.sh). Gatekeeper пропустит такой образ
# только после явного подтверждения пользователя — подробности и команды в
# _preview/release/DMG-AND-GATEKEEPER.md.
set -euo pipefail

APP="${1:?укажите путь к .app}"
OUT="${2:-$(basename "$APP" .app).dmg}"
VOLNAME="${3:-CarrierSelector}"

[ -d "$APP" ] || { echo "нет каталога $APP"; exit 1; }
APP="$(cd "$(dirname "$APP")" && pwd)/$(basename "$APP")"
case "$OUT" in /*) ;; *) OUT="$(pwd)/$OUT" ;; esac
OUT="${OUT%.dmg}.dmg"
mkdir -p "$(dirname "$OUT")"

WORK="$(mktemp -d "$TMPDIR/cs-dmg.XXXXXX")"
MOUNT="$WORK/mnt"
RW="$WORK/rw.dmg"
MOUNTED=""
cleanup() {
  # Смонтированный образ нельзя удалять: сначала отключаем и только потом
  # убираем рабочую папку. При неудачном отключении всё остаётся на месте.
  if [ -n "$MOUNTED" ]; then
    if hdiutil detach "$MOUNTED" -quiet; then
      MOUNTED=""
    else
      echo "ВНИМАНИЕ: образ остался смонтирован в $MOUNTED." >&2
      echo "Рабочая папка сохранена: $WORK" >&2
      return 0
    fi
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT

# Запас под метаданные HFS+: эвристика, а не гарантия ёмкости; нехватка места
# прерывает сборку через set -e.
SIZE_MB=$(( $(du -sm "$APP" | cut -f1) + 96 ))
mkdir -p "$MOUNT"
hdiutil create -size "${SIZE_MB}m" -fs HFS+ -volname "$VOLNAME" \
  -format UDRW -ov -quiet "$RW"
hdiutil attach "$RW" -mountpoint "$MOUNT" -nobrowse -noautoopen -quiet
MOUNTED="$MOUNT"

ditto "$APP" "$MOUNT/$(basename "$APP")"
ln -s /Applications "$MOUNT/Applications"
sync
hdiutil detach "$MOUNT" -quiet
MOUNTED=""

hdiutil convert "$RW" -format UDZO -imagekey zlib-level=9 -o "${OUT%.dmg}" -quiet
[ -f "$OUT" ] || { echo "образ не создан: $OUT"; exit 1; }
rm -f "$RW"

# Проверка образа: сравниваются не только счётчики, но и сами группы жёстких
# ссылок (наборы относительных путей), содержимое и цели symlink.
hdiutil attach "$OUT" -mountpoint "$MOUNT" -readonly -nobrowse -noautoopen -quiet
MOUNTED="$MOUNT"
SRC="$APP" DST="$MOUNT/$(basename "$APP")" python3 - <<'PY'
import hashlib
import os
import pathlib
import sys


def groups(root):
    root = pathlib.Path(root)
    by_inode = {}
    files = 0
    total = 0
    links = {}
    for path in root.rglob("*"):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            links[rel] = os.readlink(path)
            continue
        if not path.is_file():
            continue
        files += 1
        st = path.lstat()
        total += st.st_size
        if st.st_nlink > 1:
            by_inode.setdefault((st.st_dev, st.st_ino), []).append(rel)
    shared = {frozenset(v) for v in by_inode.values() if len(v) > 1}
    return files, total, shared, links


def digest(root, names):
    root = pathlib.Path(root)
    h = hashlib.sha256()
    for name in sorted(names):
        h.update(name.encode())
        with open(root / name, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    return h.hexdigest()


src = os.environ["SRC"]
dst = os.environ["DST"]
sf, ss, sg, sl = groups(src)
df, ds, dg, dl = groups(dst)
print(f"файлов: исходник {sf}, образ {df}")
print(f"байт: исходник {ss}, образ {ds}")
print(f"групп жёстких ссылок: исходник {len(sg)}, образ {len(dg)}")
if (sf, ss) != (df, ds):
    sys.exit("образ не совпадает по числу файлов или объёму")
if sg != dg:
    missing = len(sg - dg)
    extra = len(dg - sg)
    sys.exit(f"группы жёстких ссылок не совпадают: потеряно {missing}, лишних {extra}")
if sl != dl:
    sys.exit("цели symlink не совпадают")
if dg:
    sample = sorted(max(dg, key=len))[:40]
    if digest(src, sample) != digest(dst, sample):
        sys.exit("содержимое файлов из группы ссылок различается")
print(f"образ проверен: {len(dg)} групп ссылок, {len(dl)} symlink")
PY
if command -v codesign >/dev/null 2>&1; then
  codesign --verify --deep --strict "$MOUNT/$(basename "$APP")" || {
    echo "подпись в образе не прошла проверку"; exit 1; }
fi
hdiutil detach "$MOUNT" -quiet
MOUNTED=""
echo "готово: $OUT ($(du -h "$OUT" | cut -f1))"
