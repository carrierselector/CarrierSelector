# -*- coding: utf-8 -*-
"""Уведомления сторонних компонентов, реально попавших в бандл.

Список компонентов не задаётся вручную: сборка записывает инвентарь
(`BUILD-INVENTORY.txt`) с соответствием «модуль чистого Python → дистрибутив →
версия» по своему TOC, включая модули внутри PYZ, и проверка требует раздел для
каждого записанного дистрибутива. Поэтому уведомление появляется или исчезает
вместе с самим компонентом, а не вместе с правкой списка.

Границы: инвентарь покрывает модули чистого Python из `a.pure`. Нативные
библиотеки и файлы данных в него не входят — их правовые тексты приходят через
дистрибутив, которому принадлежит модуль. Инвентарь не удостоверяет содержимое
изменённого PYZ и не заменяет юридическую оценку прав.

    python packaging/notices.py dist/CarrierSelector.app            # проверка
    python packaging/notices.py dist/CarrierSelector.app --write out.txt

Проверка возвращает код 2, если у фактически упакованного компонента нет
уведомления или нет инвентаря сборки: неполный набор уведомлений — дефект
поставки, а не мелочь.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata as metadata
import re
import sys
from pathlib import Path

NOTICE_NAME = "THIRD_PARTY_NOTICES.txt"
# Инвентарь сборки: точный список модулей, который сборка упаковала, включая
# чистый Python внутри PYZ, вместе с найденным на сборке соответствием
# «модуль → дистрибутив → версия». По нему проверяется полнота уведомлений: без
# него проверка видит только файлы и пропускает компонент, живущий в PYZ, а без
# записанного соответствия потеря метаданных молча убирала бы компонент.
INVENTORY_NAME = "BUILD-INVENTORY.txt"
INVENTORY_HEADER = "# CarrierSelector BUILD-INVENTORY 2"
# Модули, у которых не может быть стороннего дистрибутива: код этого проекта и
# служебные артефакты CPython/PyInstaller. Любое другое имя без соответствия —
# ошибка сборки, а не молчаливый пропуск.
FIRST_PARTY_MODULES = {
    "app", "build_report", "carrier_app", "conpty", "console", "tools",  # код проекта
}
# Данные CPython о собственной сборке (`_sysconfigdata__darwin_darwin`,
# `_sysconfigdata__linux_x86_64-linux-gnu`, …) — не пакет и не дистрибутив.
CPYTHON_BUILD_DATA_PREFIX = "_sysconfigdata__"
# Минимум содержательного текста в разделе уведомления. Заголовок без текста
# формально «есть», но правовым уведомлением не является.
SECTION_MIN_CHARS = 200
# Правовые тексты внутри .dist-info: LICENSE, LICENCE, COPYING, NOTICE, AUTHORS,
# COPYRIGHT (любой регистр, включая licenses/LICENSE.md).
LICENSE_PREFIXES = ("license", "licence", "copying", "notice", "authors", "copyright")
# Каталоги бандла, куда PyInstaller кладёт модули: macOS, Windows/Linux, onedir.
PAYLOAD_DIRS = ("Contents/Frameworks", "Contents/Resources", "_internal", "")
SKIP_NAMES = {"__pycache__", "assets", "sources", "embedded_catalog"}


def distribution_index() -> dict[str, tuple[str, ...]]:
    """Верхний уровень модуля → имена установленных дистрибутивов.

    ``packages_distributions()`` берёт имена из ``top_level.txt``. У pywin32 там
    встречаются пути вида ``win32\\lib\\win32con``, поэтому ключ приводится к
    последнему компоненту: иначе модуль выглядел бы чужим.
    """
    index: dict[str, tuple[str, ...]] = {}
    for module, dists in metadata.packages_distributions().items():
        names = tuple(sorted({name for name in dists if name}))
        if not names:
            continue
        key = str(module).replace("\\", "/").rsplit("/", 1)[-1]
        if key:
            index[key] = names
    return index


def legacy_lib_owners() -> dict[str, set[str]]:
    """Модули distutils-раскладки: ``<верхний пакет>/lib/<модуль>.py``.

    Такой пакет (pywin32) кладёт ``win32con`` и ``winerror`` не в корень
    каталога пакетов, поэтому ``packages_distributions()`` про них не знает.
    Владелец доказывается списком файлов самого дистрибутива, а не списком
    исключений: модуль без единственного владельца всё равно остановит сборку.
    """
    by_dist: dict[str, set[str]] = {}
    for module, dists in metadata.packages_distributions().items():
        for name in dists or ():
            if name:
                by_dist.setdefault(name, set()).add(module)
    owners: dict[str, set[str]] = {}
    for dist in metadata.distributions():
        name = (dist.metadata["Name"] if dist.metadata else "") or ""
        tops = by_dist.get(name)
        if not tops:
            continue
        for file in dist.files or ():
            parts = str(file).replace("\\", "/").split("/")
            if (len(parts) == 3 and parts[0] in tops and parts[1] == "lib"
                    and parts[2].endswith(".py")):
                owners.setdefault(parts[2][:-3], set()).add(name)
    return owners


def payload_root(root: Path) -> Path | None:
    for relative in PAYLOAD_DIRS:
        base = root / relative if relative else root
        if base.is_dir():
            return base
    return None


def module_names(entries) -> set[str]:
    """Верхний уровень имён модулей из TOC ``a.pure``.

    ``a.pure`` содержит имена вида ``rich.console`` — их PyInstaller кладёт в
    PYZ, и в файловой системе бандла их не видно. Каталоги ``*.dist-info`` и
    ``*.data`` модулями не являются, поэтому суффикс проверяется до разбиения
    по точке.
    """
    names: set[str] = set()
    for entry in entries:
        head = str(entry[0]).replace("\\", "/").split("/")[0]
        if not head or head in SKIP_NAMES or head.endswith(("-info", "-data")):
            continue
        names.add(head.split(".")[0])
    return names


class InventoryError(Exception):
    """Сборка не может доказать, какому дистрибутиву принадлежит модуль."""


def inventory_rows(modules: set[str]) -> list[tuple[str, str, str]]:
    """Соответствие «модуль → дистрибутив → версия» на момент сборки.

    Модуль без соответствия и без явного исключения останавливает сборку:
    иначе потеря метаданных на сборочной машине тихо убрала бы компонент из
    уведомлений, хотя он остаётся в поставке.
    """
    index = distribution_index()
    legacy: dict[str, set[str]] | None = None
    rows: list[tuple[str, str, str]] = []
    unknown: list[str] = []
    for module in sorted(modules):
        names = index.get(module, ())
        if not names and module not in FIRST_PARTY_MODULES:
            if legacy is None:
                legacy = legacy_lib_owners()
            owners = legacy.get(module, set())
            if len(owners) == 1:
                names = tuple(owners)
        if names:
            for name in names:
                try:
                    rows.append((module, name, metadata.version(name)))
                except metadata.PackageNotFoundError:
                    unknown.append(f"{module} → {name} (нет метаданных)")
            continue
        if (module in FIRST_PARTY_MODULES or module in sys.stdlib_module_names
                or module.startswith(CPYTHON_BUILD_DATA_PREFIX)):
            rows.append((module, "-", "-"))
        else:
            unknown.append(f"{module} (нет дистрибутива)")
    if unknown:
        raise InventoryError(
            "не удалось определить принадлежность модулей: " + ", ".join(unknown))
    return rows


def write_inventory(destination: Path, modules: set[str]) -> Path:
    rows = inventory_rows(modules)
    destination.parent.mkdir(parents=True, exist_ok=True)
    lines = [INVENTORY_HEADER]
    lines += [f"module {module} {dist} {version}" for module, dist, version in rows]
    destination.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return destination


def read_inventory(inventory: Path) -> tuple[list[tuple[str, str, str]], list[str]]:
    """Разбор инвентаря сборки: строки и найденные дефекты формата."""
    lines = inventory.read_text(encoding="utf-8", errors="replace").splitlines()
    if not lines or lines[0].strip() != INVENTORY_HEADER:
        return [], ["инвентарь сборки не имеет ожидаемого заголовка"]
    rows, problems = [], []
    for number, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        parts = line.split(" ")
        if len(parts) != 4 or parts[0] != "module" or not parts[1]:
            problems.append(f"строка {number} инвентаря не разобрана: {line[:40]}")
            continue
        rows.append((parts[1], parts[2], parts[3]))
    return rows, problems


def find_inventory(root: Path) -> Path | None:
    base = payload_root(root)
    if base is None:
        return None
    candidate = base / INVENTORY_NAME
    return candidate if candidate.is_file() else None


def bundled_modules(root: Path) -> set[str]:
    """Верхний уровень имён, которые действительно лежат в бандле.

    Основной источник — инвентарь сборки (``BUILD-INVENTORY.txt``): он получен
    из TOC самого PyInstaller и поэтому включает чистый Python из PYZ. Обход
    файлов остаётся запасным вариантом для чужих сборок; строгая проверка своей
    поставки этот запасной путь не принимает (см. ``notice_problems``).
    """
    inventory = find_inventory(root)
    if inventory is not None:
        rows, _ = read_inventory(inventory)
        names = {module for module, _, _ in rows}
        if names:
            return names
    base = payload_root(root)
    if base is None:
        return set()
    modules: set[str] = set()
    for entry in base.iterdir():
        name = entry.name
        if entry.is_dir():
            if name in SKIP_NAMES or name.endswith(("-info", "-data")):
                continue
            modules.add(name.split(".")[0])
        elif name.endswith((".so", ".pyd", ".dylib")):
            modules.add(name.split(".")[0])
    return modules


def _license_texts(dist: metadata.Distribution) -> list[tuple[str, str]]:
    texts: list[tuple[str, str]] = []
    for file in dist.files or ():
        parts = str(file).replace("\\", "/").split("/")
        if len(parts) < 2 or not parts[0].endswith(".dist-info"):
            continue
        if not any(parts[-1].lower().startswith(prefix) for prefix in LICENSE_PREFIXES):
            continue
        try:
            text = dist.locate_file(file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if text.strip():
            texts.append((str(file), text))
    if not texts:
        # Колесо само не содержит файла прав (например, loguru 0.7.3): тогда
        # приводится объявленное в METADATA право и его классификаторы, чтобы
        # компонент не остался вовсе без записи.
        declared = (dist.metadata["License-Expression"] or dist.metadata["License"] or "").strip()
        classifiers = [value for value in (dist.metadata.get_all("Classifier") or [])
                       if value.startswith("License ::")]
        lines = []
        if declared:
            lines.append("Объявленное право: " + declared)
        lines += classifiers
        if lines:
            lines.append("")
            lines.append("Полный текст в дистрибутиве не поставляется: он опубликован "
                         "на странице проекта из METADATA.")
            texts.append(("METADATA (License)", "\n".join(lines)))
    if not texts:
        # Ни файла прав, ни объявленного права (например, symbolicator-server
        # 0.5.0): раздел всё равно нужен, но он обязан сказать это прямо и
        # указать источник, иначе компонент остался бы без уведомления.
        urls = list(dist.metadata.get_all("Project-URL") or ())
        homepage = (dist.metadata["Home-page"] or "").strip()
        if homepage:
            urls.append(homepage)
        lines = ["Право не объявлено: дистрибутив не поставляет файл прав, а METADATA "
                 "не содержит ни поля License, ни классификатора License ::."]
        for url in urls:
            # Project-URL приходит как "Homepage, https://…": оставляем адрес.
            lines.append("Источник: " + url.rsplit(", ", 1)[-1].strip())
        for value in (dist.metadata.get_all("Classifier") or []):
            lines.append("Классификатор: " + value)
        if len(lines) > 1:
            lines.append("Сведения о лицензии нужно проверять на странице проекта.")
            texts.append(("METADATA (без объявленного права)", "\n".join(lines)))
    return texts


def collect(modules: set[str]) -> tuple[dict[str, list[tuple[str, str]]], list[str], list[str]]:
    """Правовые тексты по дистрибутивам, компоненты без прав и неясные имена.

    Третий список — модули, для которых установленный дистрибутив объявлен, но
    его метаданные недоступны: молча пропускать такой компонент нельзя, иначе
    он исчезнет из уведомлений, оставаясь в поставке.
    """
    index = distribution_index()
    components: dict[str, list[tuple[str, str]]] = {}
    without: list[str] = []
    unresolved: list[str] = []
    for module in sorted(modules):
        for name in index.get(module, ()):
            if name in components or name in without or name in unresolved:
                continue
            try:
                dist = metadata.distribution(name)
            except metadata.PackageNotFoundError:
                unresolved.append(name)
                continue
            texts, seen = [], set()
            for origin, text in _license_texts(dist):
                digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
                if digest in seen:
                    continue
                seen.add(digest)
                texts.append((origin, text))
            if texts:
                components[name] = texts
            else:
                without.append(name)
    return components, sorted(without), sorted(unresolved)


def render(modules: set[str], version: str = "") -> str:
    components, without, unresolved = collect(modules)
    lines = [
        "CarrierSelector" + (f" {version}" if version else "")
        + " — уведомления сторонних компонентов",
        "",
        "Файл входит в поставку рядом с приложением и перечисляет компоненты,",
        "которые действительно упакованы в эту сборку, с их правовыми текстами.",
        "Список выведен из содержимого сборки, а не из отдельного перечня.",
        "",
        f"Компонентов с уведомлением: {len(components)}",
    ]
    if without:
        lines.append("Без отдельного файла прав: " + ", ".join(without))
    if unresolved:
        lines.append("Компоненты без доступных метаданных: " + ", ".join(unresolved))
    for name in sorted(components, key=str.casefold):
        lines.extend(["", "=" * 78, f"{name} {metadata.version(name)}", "=" * 78])
        for origin, text in components[name]:
            lines.append(f"--- {origin} ---")
            lines.append(text.rstrip())
    lines.append("")
    return "\n".join(lines)


def write(destination: Path, modules: set[str], version: str = "") -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(render(modules, version), encoding="utf-8")
    return destination


def find_notice(root: Path) -> Path | None:
    base = payload_root(root)
    if base is None:
        return None
    candidate = base / NOTICE_NAME
    return candidate if candidate.is_file() else None


SEPARATOR = "=" * 78


def section_text(text: str, name: str) -> str | None:
    """Тело раздела компонента ``name`` или None, если раздела нет.

    Раздел — заголовок ``name версия`` между линиями разделителя. Проверка по
    подстроке пропускала бы и упоминание имени в чужом тексте, и пустой
    заголовок без правового текста.
    """
    marker = f"\n{name} "
    start = text.find(marker)
    if start < 0:
        return None
    body_start = text.find("\n", start + 1)
    if body_start < 0:
        return None
    # Ищем следующий разделитель после строки-заголовка, иначе он совпадёт с
    # разделителем под самим заголовком и тело окажется пустым.
    end = text.find(f"\n{SEPARATOR}", body_start + 1)
    return text[body_start:end if end > 0 else len(text)]


def absent_components(root: Path) -> list[str]:
    """Упакованные компоненты, у которых нет содержательного раздела.

    Сопоставление идёт по имени дистрибутива, поэтому его нужно передать
    явно: `collect` знает его по верхнему уровню модуля бандла. Раздел должен
    содержать правовой текст, а не только заголовок.
    """
    notice = find_notice(root)
    if notice is None:
        return []
    text = notice.read_text(encoding="utf-8", errors="replace")
    components, _ = inventory_components(root)
    if not components:  # чужая сборка без инвентаря: оценка по найденным метаданным
        components, _, _ = collect(bundled_modules(root))
    absent = []
    for name in components:
        body = section_text(text, name)
        if body is None or len(" ".join(body.split())) < SECTION_MIN_CHARS:
            absent.append(name)
    return sorted(absent)


def inventory_components(root: Path) -> tuple[set[str], list[str]]:
    """Сторонние дистрибутивы из инвентаря сборки и дефекты самого инвентаря.

    Соответствие записано на сборке, поэтому проверка не зависит от того, какие
    метаданные найдутся на машине проверки.
    """
    inventory = find_inventory(root)
    if inventory is None:
        return set(), [f"нет {INVENTORY_NAME} в бандле: полноту уведомлений проверить нельзя"]
    rows, problems = read_inventory(inventory)
    if not rows:
        problems.append(f"инвентарь сборки пуст: {INVENTORY_NAME}")
    components = {dist for _, dist, _ in rows if dist not in ("", "-")}
    if rows and not components:
        problems.append("в инвентаре сборки нет сторонних дистрибутивов")
    return components, problems


def notice_problems(root: Path) -> list[str]:
    """Все дефекты уведомлений: нет файла или инвентаря, неполные разделы."""
    notice = find_notice(root)
    if notice is None:
        return [f"нет {NOTICE_NAME} в бандле"]
    components, problems = inventory_components(root)
    text = notice.read_text(encoding="utf-8", errors="replace")
    declared = re.search(r"Компонентов с уведомлением: (\d+)", text)
    sections = text.count(SEPARATOR) // 2
    if declared is None:
        problems.append("в уведомлениях нет строки с числом компонентов")
    elif int(declared.group(1)) != sections:
        problems.append(f"заявлено {declared.group(1)} компонентов, разделов {sections}")
    if components and declared is not None and int(declared.group(1)) != len(components):
        problems.append(f"в инвентаре {len(components)} дистрибутивов, "
                        f"в уведомлениях заявлено {declared.group(1)}")
    for name in sorted(components):
        body = section_text(text, name)
        if body is None or len(" ".join(body.split())) < SECTION_MIN_CHARS:
            problems.append(f"нет уведомления для упакованного компонента: {name}")
    return problems


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="уведомления сторонних компонентов")
    parser.add_argument("target", help="готовый бандл (.app) или каталог сборки")
    parser.add_argument("--write", metavar="ФАЙЛ", help="записать уведомления по бандлу")
    parser.add_argument("--list", action="store_true", help="только список компонентов")
    args = parser.parse_args(argv)
    root = Path(args.target)
    modules = bundled_modules(root)
    components, without, unresolved = collect(modules)
    for name in sorted(components, key=str.casefold):
        try:
            print(f"{name} {metadata.version(name)}")
        except metadata.PackageNotFoundError:
            print(f"{name} (версия неизвестна на этой машине)")
    if without:
        print("без отдельного файла прав: " + ", ".join(without))
    if unresolved:
        print("без доступных метаданных: " + ", ".join(unresolved))
    if args.write:
        print("записано: " + str(write(Path(args.write), modules)))
        return 0
    if args.list:
        return 0
    problems = notice_problems(root)
    for problem in problems:
        print(f"ПРОБЛЕМА {problem}")
    return 2 if problems else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
