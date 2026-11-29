"""Дедупликация одинаковых файлов внутри собранного бандла.

Каталог профилей содержит ~71 % побайтово одинаковых файлов: один и тот же
профиль встречается в разных семействах. Жёсткие ссылки дают одну копию
содержимого на диске, не меняя ни путей, ни байтов: ядро читает файлы как
обычно. Подпись накладывается после дедупликации.

Запуск:
    ../venv314build/bin/python -B packaging/dedupe.py dist/CarrierSelector.app
"""

from __future__ import annotations

import errno
import hashlib
import itertools
import os
import stat as stat_module
import sys


def _digest(path: str, size: int) -> str:  # noqa: ARG001 - размер уже отфильтрован
    sha = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            sha.update(chunk)
    return sha.hexdigest()


_TMP_COUNTER = itertools.count()


def _link_over(keeper: str, path: str) -> None:
    """Атомарно подменяет path жёсткой ссылкой, не теряя оригинал при сбое.

    os.link во временное имя, затем os.replace: если создание ссылки не
    удалось, исходный файл остаётся на месте. Временное имя короткое: длинное
    имя вместе с глубоким путём сборки выходит за ограничение Windows на длину
    пути, и ссылка не создаётся.
    """
    directory, _name = os.path.split(path)
    tmp = os.path.join(directory, f"~d{next(_TMP_COUNTER):x}")
    try:
        os.link(keeper, tmp)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _same_access(keeper_stat: os.stat_result, link_stat: os.stat_result) -> bool:
    """Совпадают ли права, которые жёсткая ссылка неизбежно объединит.

    На POSIX режим переносится на обе стороны, поэтому разные права — отказ.
    На Windows ``st_mode`` описывает только атрибут «только чтение», а доступ
    задают ACL, которые принадлежат самому файлу и переходят со ссылкой.
    """
    if os.name == "nt":
        return True
    return (stat_module.S_IMODE(keeper_stat.st_mode)
            == stat_module.S_IMODE(link_stat.st_mode))


LINK_LIMIT_ERRNO = getattr(errno, "EMLINK", 31)


def _link_limit(exc: OSError) -> bool:
    """Сработал предел числа жёстких ссылок файловой системы."""
    return getattr(exc, "errno", None) == LINK_LIMIT_ERRNO or \
        getattr(exc, "winerror", None) == 1142


def _long_path(root: str) -> str:
    """Путь без ограничения длины на Windows.

    Сборка PyInstaller кладёт файлы глубоко, и обычный путь длиннее 260
    символов не открывается: такие файлы выглядели «нечитаемыми».
    """
    if os.name != "nt":
        return root
    absolute = os.path.abspath(root)
    if absolute.startswith("\\\\?\\"):
        return absolute
    return "\\\\?\\" + absolute


def dedupe(root: str, dry_run: bool = False) -> dict:
    """Заменяет дубликаты жёсткими ссылками; возвращает статистику."""
    root = _long_path(root)
    if not os.path.isdir(root):
        raise FileNotFoundError(root)
    by_size: dict[int, list[str]] = {}
    total = 0
    unreadable = 0
    walk_errors: list[OSError] = []
    reasons: list[str] = []

    def note(problem: str) -> None:
        if len(reasons) < 3:
            reasons.append(problem)
    for base, _dirs, files in os.walk(root, onerror=walk_errors.append):
        for name in files:
            path = os.path.join(base, name)
            if os.path.islink(path):
                continue
            try:
                stat = os.stat(path)
            except OSError as exc:
                # Нечитаемый файл — это не «нет дубликатов», а сбой обхода.
                unreadable += 1
                note(f"{path}: {exc}")
                continue
            by_size.setdefault(stat.st_size, []).append(path)
            total += 1

    saved_files = 0
    saved_bytes = 0
    failed = 0
    skipped = 0
    for size, paths in by_size.items():
        if size == 0 or len(paths) < 2:
            continue
        seen: dict[str, str] = {}
        for path in paths:
            try:
                digest = _digest(path, size)
            except OSError:
                failed += 1
                continue
            keeper = seen.get(digest)
            if keeper is None:
                seen[digest] = path
                continue
            try:
                keeper_stat = os.stat(keeper)
                link_stat = os.stat(path)
            except OSError:
                failed += 1
                continue
            if (keeper_stat.st_ino == link_stat.st_ino
                    and keeper_stat.st_dev == link_stat.st_dev):
                continue  # уже связано: повторный запуск ничего не меняет
            if not _same_access(keeper_stat, link_stat):
                # Одинаковые байты, разные права: жёсткая ссылка их объединит.
                failed += 1
                continue
            if dry_run:
                saved_files += 1
                saved_bytes += size
                continue
            try:
                _link_over(keeper, path)
            except OSError as exc:
                if _link_limit(exc):
                    # NTFS допускает 1024 ссылки на файл, POSIX — свой предел.
                    # Остальные копии просто остаются отдельными файлами.
                    skipped += 1
                    continue
                failed += 1
                note(f"{path}: {exc}")
                continue
            saved_files += 1
            saved_bytes += size
    walk_failed = len(walk_errors)
    return {"files": total, "linked": saved_files, "bytes": saved_bytes,
            "failed": failed + unreadable + walk_failed,
            "unreadable": unreadable, "walk_errors": walk_failed,
            "skipped": skipped, "reasons": reasons}


def main(argv: list[str]) -> int:
    if not argv:
        print("укажите путь к .app или каталогу", file=sys.stderr)
        return 2
    root = argv[0]
    dry = "--dry-run" in argv
    try:
        stats = dedupe(root, dry_run=dry)
    except OSError as exc:
        print(f"каталог недоступен: {exc}", file=sys.stderr)
        return 2
    mib = stats["bytes"] / (1024 * 1024)
    print(f"файлов: {stats['files']}, сэкономлено ссылок: {stats['linked']}, "
          f"{mib:.1f} МиБ{' (пробный прогон)' if dry else ''}")
    if stats["skipped"]:
        print(f"предел жёстких ссылок: {stats['skipped']} файлов оставлены копиями")
    if stats["failed"]:
        print(f"не удалось обработать файлов: {stats['failed']}", file=sys.stderr)
        if stats["walk_errors"]:
            print(f"ошибок обхода каталога: {stats['walk_errors']}", file=sys.stderr)
        for reason in stats.get("reasons", ()):
            print(f"  {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
