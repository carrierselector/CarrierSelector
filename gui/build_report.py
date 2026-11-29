# -*- coding: utf-8 -*-
"""Отчёт «сборка собрана из этих исходников».

Запуск: `CarrierSelector --build-report` (внутри бандла) или
`python build_report.py --build-report` из каталога `_preview/gui`.

Что доказывается: код загруженного ядра взят из снимка `sources/`. Стороны
сравнения независимы — код рантайма берётся у загрузчика модуля (в бандле это
замороженный импортёр PyInstaller), код снимка компилируется из текста. Если
код рантайма получить нельзя, отчёт падает как непроверяемый (`unresolved`).

Сравнивается модуль целиком: объект кода модуля и все вложенные объекты кода
(функции, включения, лямбды) по полному набору полей, включая `co_code`,
`co_consts`, `co_names/varnames/freevars/cellvars`, `co_argcount`,
`co_posonlyargcount`, `co_kwonlyargcount`, `co_flags`, `co_stacksize`,
`co_nlocals` и `co_exceptiontable`. Константы модуля и значения по умолчанию
попадают в `co_consts` модуля, поэтому их подмена меняет отпечаток; кроме
того, они сверяются с фактическими значениями рантайма (`module.__dict__`,
`__defaults__`).

Коды возврата: 0 — соответствует, 2 — расхождение или непроверяемый случай.
"""
from __future__ import annotations

import ast
import dis
import hashlib
import os
import struct
import sys

MANIFEST = "SOURCE-SHA256.txt"
SNAPSHOT_ENV = "CS_SOURCE_SNAPSHOT"

# Путь в снимке -> имя модуля в рантайме.
MODULES = {
    "carrier_app.py": "carrier_app",
    "tools/__init__.py": "tools",
    "tools/build_selector_ipcc.py": "tools.build_selector_ipcc",
    "tools/build_windows_runtime.py": "tools.build_windows_runtime",
    "tools/check_test_discovery.py": "tools.check_test_discovery",
    "tools/device_lock.py": "tools.device_lock",
    "tools/fetch_catalog.py": "tools.fetch_catalog",
    "tools/install_prepared_pair.py": "tools.install_prepared_pair",
    "tools/merge_carrier_sets.py": "tools.merge_carrier_sets",
    "tools/package_release.py": "tools.package_release",
    "tools/read_phone_carrier_state.py": "tools.read_phone_carrier_state",
    "tools/verify_model_binding.py": "tools.verify_model_binding",
}

_SCALARS = (int, float, complex, str, bytes, bool, type(None))

# Модули, без которых приложение не работает: их отсутствие — FAIL.
REQUIRED_RUNTIME = (
    "carrier_app",
    "tools",
    "tools.build_selector_ipcc",
    "tools.device_lock",
    "tools.install_prepared_pair",
    "tools.read_phone_carrier_state",
)
# Служебные инструменты репозитория: в бандл не входят и отсутствовать могут.
OPTIONAL_SERVICE = (
    "tools.build_windows_runtime",
    "tools.check_test_discovery",
    "tools.fetch_catalog",
    "tools.merge_carrier_sets",
    "tools.package_release",
    "tools.verify_model_binding",
)


# --- каталог снимка ------------------------------------------------------

def snapshot_root() -> str:
    """Каталог снимка: рядом с исполняемым файлом бандла или из окружения."""
    env = os.environ.get(SNAPSHOT_ENV)
    if env:
        return env
    here = os.path.dirname(os.path.abspath(__file__))
    bundle = os.path.normpath(os.path.join(here, "..", ".."))
    for candidate in (here, os.path.join(here, "sources"),
                      os.path.join(bundle, "Resources", "sources"),
                      os.path.join(bundle, "sources")):
        if os.path.isfile(os.path.join(candidate, MANIFEST)):
            return candidate
    return os.path.join(here, "sources")


def read_manifest(root: str) -> dict[str, str]:
    """`{путь: sha256}` из SOURCE-SHA256.txt."""
    rows: dict[str, str] = {}
    with open(os.path.join(root, MANIFEST), "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            digest, _, rel = line.partition("  ")
            if len(digest) != 64 or not rel:
                raise ValueError(f"строка манифеста испорчена: {line!r}")
            rows[rel] = digest
    return rows


def verify_snapshot(root: str) -> tuple[list[tuple[str, str, str]], list[str]]:
    """Проверяет хэши файлов снимка. Возвращает ([(путь, модуль, текст)], ошибки)."""
    problems: list[str] = []
    try:
        manifest = read_manifest(root)
    except (OSError, ValueError) as exc:
        return [], [f"манифест снимка недоступен: {exc}"]
    missing = sorted(set(MODULES) - set(manifest))
    extra = sorted(set(manifest) - set(MODULES))
    if missing:
        problems.append("в манифесте нет файлов: " + ", ".join(missing))
    if extra:
        problems.append("лишние файлы в манифесте: " + ", ".join(extra))
    rows: list[tuple[str, str, str]] = []
    for rel in sorted(set(manifest) & set(MODULES)):
        path = os.path.join(root, rel)
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            problems.append(f"{rel}: не читается ({exc})")
            continue
        digest = hashlib.sha256(data).hexdigest()
        if digest != manifest[rel]:
            problems.append(f"{rel}: sha256 {digest} не совпадает с манифестом")
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            problems.append(f"{rel}: не UTF-8 ({exc})")
            continue
        rows.append((rel, MODULES[rel], text))
    return rows, problems


# --- отпечаток кода ------------------------------------------------------

def _pack(tag: bytes, payload: bytes) -> bytes:
    return tag + struct.pack(">I", len(payload)) + payload


def encode_value(value) -> bytes:
    """Типизированное кодирование с границами: склейка не даёт коллизий."""
    if value is None:
        return _pack(b"N", b"")
    if value is Ellipsis:
        return _pack(b"E", b"")
    if isinstance(value, bool):
        return _pack(b"b", b"1" if value else b"0")
    if isinstance(value, int):
        return _pack(b"i", str(value).encode())
    if isinstance(value, float):
        return _pack(b"f", struct.pack(">d", value))
    if isinstance(value, complex):
        return _pack(b"c", struct.pack(">dd", value.real, value.imag))
    if isinstance(value, str):
        return _pack(b"s", value.encode("utf-8", "surrogatepass"))
    if isinstance(value, bytes):
        return _pack(b"y", value)
    if isinstance(value, tuple):
        body = struct.pack(">I", len(value)) + b"".join(encode_value(item) for item in value)
        return _pack(b"t", body)
    if isinstance(value, (set, frozenset)):
        items = sorted(encode_value(item) for item in value)
        body = struct.pack(">I", len(items)) + b"".join(items)
        # set и frozenset ведут себя по-разному: метки обязаны различаться.
        return _pack(b"e" if isinstance(value, set) else b"z", body)
    if hasattr(value, "co_code") and hasattr(value, "co_consts"):
        return _pack(b"k", encode_code(value))
    return _pack(b"?", (type(value).__name__ + ":" + repr(value)).encode("utf-8", "replace"))


def encode_code(code) -> bytes:
    fields = [
        _pack(b"n", code.co_name.encode("utf-8", "surrogatepass")),
        _pack(b"q", code.co_qualname.encode("utf-8", "surrogatepass")),
        _pack(b"i", str(code.co_argcount).encode()),
        _pack(b"p", str(code.co_posonlyargcount).encode()),
        _pack(b"w", str(code.co_kwonlyargcount).encode()),
        _pack(b"g", str(code.co_flags).encode()),
        _pack(b"l", str(code.co_nlocals).encode()),
        _pack(b"k", str(code.co_stacksize).encode()),
        _pack(b"c", code.co_code),
        _pack(b"e", code.co_exceptiontable),
        _pack(b"N", encode_value(tuple(code.co_names))),
        _pack(b"V", encode_value(tuple(code.co_varnames))),
        _pack(b"F", encode_value(tuple(code.co_freevars))),
        _pack(b"L", encode_value(tuple(code.co_cellvars))),
        _pack(b"K", encode_value(tuple(code.co_consts))),
    ]
    return b"".join(fields)


def code_digest(code) -> str:
    return hashlib.sha256(encode_code(code)).hexdigest()


def iter_codes(code, prefix: str = "") -> list[tuple[str, object]]:
    """Все вложенные объекты кода с устойчивыми именами."""
    found: list[tuple[str, object]] = []
    for const in code.co_consts:
        if not hasattr(const, "co_code"):
            continue
        name = const.co_name
        qualname = f"{prefix}{name}"
        found.append((qualname, const))
        nested = name.replace("<locals>.", "")
        found.extend(iter_codes(const, f"{qualname}." if not nested else f"{prefix}{nested}."))
    return found


_NO_VALUE = object()


def module_scalars(code) -> dict[str, object]:
    """`NAME = <скаляр>` верхнего уровня: LOAD_CONST/LOAD_SMALL_INT -> STORE_NAME.

    `None` — полноценная константа, поэтому «нет значения» помечается отдельным
    объектом: иначе `LIMIT = None` не проверялся бы вовсе.
    """
    found: dict[str, object] = {}
    previous = _NO_VALUE
    for instruction in dis.get_instructions(code):
        if instruction.opname in ("LOAD_CONST", "LOAD_SMALL_INT") and isinstance(instruction.argval, _SCALARS):
            previous = instruction.argval
            continue
        if instruction.opname == "STORE_NAME" and previous is not _NO_VALUE:
            found[instruction.argval] = previous
        previous = _NO_VALUE
    return found


_BLOCKS = (ast.If, ast.Try, ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)


def _scope_nodes(body) -> list:
    """Определения верхнего уровня, включая вложенные в if/try/with/for блоки."""
    found: list = []
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.append(node)
        elif isinstance(node, _BLOCKS):
            inner = list(node.body) + list(getattr(node, "orelse", []) or [])
            for handler in getattr(node, "handlers", []) or []:
                inner += list(handler.body)
            inner += list(getattr(node, "finalbody", []) or [])
            found.extend(_scope_nodes(inner))
    return found


def _arg_literals(args) -> tuple[tuple, dict] | None:
    """Литеральные умолчания или None, если хотя бы одно не литерально."""
    positional: list = []
    keyword: dict = {}
    for default in args.defaults:
        try:
            positional.append(ast.literal_eval(default))
        except (ValueError, SyntaxError):
            return None
    for name, default in zip(args.kwonlyargs, args.kw_defaults):
        if default is None:
            continue
        try:
            keyword[name.arg] = ast.literal_eval(default)
        except (ValueError, SyntaxError):
            return None
    return tuple(positional), keyword


def _decorator_labels(node) -> list[str]:
    labels = []
    for decorator in node.decorator_list:
        try:
            labels.append(ast.unparse(decorator).lower())
        except Exception:  # noqa: BLE001 - разбор декоратора не должен ронять отчёт
            labels.append("?")
    return labels


def _kind_and_role(labels: list[str], name: str) -> tuple[str, str]:
    lowered = name.lower()
    if "property" in labels:
        return "property", "getter"
    if f"{lowered}.setter" in labels:
        return "property", "setter"
    if f"{lowered}.deleter" in labels:
        return "property", "deleter"
    if "staticmethod" in labels:
        return "staticmethod", "plain"
    if "classmethod" in labels:
        return "classmethod", "plain"
    return "function", "plain"


def _child_codes(code) -> dict[str, list]:
    """Коды вложенных объектов по имени; имя может повторяться (property)."""
    found: dict[str, list] = {}
    for const in code.co_consts:
        if hasattr(const, "co_code"):
            found.setdefault(const.co_name, []).append(const)
    return found


def _real_callable(target):
    """Разворачивает обёртки декораторов (`__wrapped__`), сохраняя вид дескриптора."""
    current = target
    for _ in range(6):
        wrapped = getattr(current, "__wrapped__", None)
        if wrapped is None or wrapped is current:
            return current
        current = wrapped
    return current


def _real_code(target):
    return getattr(_real_callable(target), "__code__", None)


def expectations(source: str, expected) -> dict:
    """Ожидаемая модель модуля: функции, методы, роли дескрипторов, умолчания."""
    model: dict = {"functions": {}, "classes": {}, "digests": {code_digest(expected)}}
    for _, code in iter_codes(expected):
        model["digests"].add(code_digest(code))
    top = _child_codes(expected)
    for node in _scope_nodes(ast.parse(source).body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            codes = top.get(node.name) or []
            if not codes:
                continue
            model["functions"][node.name] = {
                "code": codes[0],
                "defaults": _arg_literals(node.args),
                "decorated": bool(node.decorator_list),
            }
            continue
        class_codes = top.get(node.name) or []
        if not class_codes:
            continue
        children = _child_codes(class_codes[0])
        used = {name: 0 for name in children}
        methods: dict[str, list] = {}
        for item in _scope_nodes(node.body):
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            pool = children.get(item.name) or []
            index = used.get(item.name, 0)
            if index >= len(pool):
                continue
            used[item.name] = index + 1
            kind, role = _kind_and_role(_decorator_labels(item), item.name)
            methods.setdefault(item.name, []).append({
                "kind": kind,
                "role": role,
                "code": pool[index],
                "defaults": _arg_literals(item.args),
                "decorated": bool(item.decorator_list),
            })
        model["classes"][node.name] = {"code": class_codes[0], "methods": methods}
    return model


def runtime_function_checks(module, source: str, expected, actual) -> dict:
    """Сверяет фактические функции, методы, роли дескрипторов и умолчания.

    Проверяется именно то, что исполняется: собственный код вызываемого объекта
    (обёртка декоратора тоже обязана быть кодом из снимка), развёрнутая
    реализация, вид дескриптора (функция/staticmethod/classmethod/property),
    роль аксессоров property и точный набор умолчаний.
    """
    problems: list[str] = []
    model = expectations(source, expected)
    origin = actual.co_filename
    counters = {"functions": 0, "defaults": 0, "skipped": 0, "wrapped": 0}

    def verify_code(target, expected_code, label: str) -> bool:
        own = getattr(target, "__code__", None)
        if own is not None and own.co_filename == origin and code_digest(own) not in model["digests"]:
            problems.append(f"исполняемый код вне снимка: {label}")
            return False
        code = _real_code(target)
        if code is None:
            problems.append(f"реализация непроверяема (декоратор без кода): {label}")
            return False
        if code_digest(code) != code_digest(expected_code):
            problems.append(f"реализация в рантайме не совпадает со снимком: {label}")
            return False
        if own is not None and code is not own:
            counters["wrapped"] += 1
        return True

    def verify_defaults(target, expected_defaults, label: str) -> None:
        if expected_defaults is None:
            counters["skipped"] += 1
            return
        holder = _real_callable(target)
        positional, keyword = expected_defaults
        live_positional = tuple(getattr(holder, "__defaults__", None) or ())
        if encode_value(tuple(positional)) != encode_value(live_positional):
            problems.append(
                f"значения по умолчанию расходятся: {label}: снимок {positional!r} "
                f"!= бандл {live_positional!r}"
            )
            return
        live_keyword = getattr(holder, "__kwdefaults__", None) or {}
        if set(live_keyword) != set(keyword):
            problems.append(
                f"набор keyword-only умолчаний расходится: {label}: снимок {sorted(keyword)} "
                f"!= бандл {sorted(live_keyword)}"
            )
            return
        for argument, value in keyword.items():
            if encode_value(value) != encode_value(live_keyword[argument]):
                problems.append(
                    f"keyword-only умолчание расходится: {label}({argument}): "
                    f"снимок {value!r} != бандл {live_keyword[argument]!r}"
                )
                return
        counters["defaults"] += 1

    for name, spec in model["functions"].items():
        target = module.__dict__.get(name)
        if target is None:
            problems.append(f"функции нет в рантайме: {name}")
            continue
        if not verify_code(target, spec["code"], name):
            continue
        counters["functions"] += 1
        verify_defaults(target, spec["defaults"], name)

    for class_name, spec in model["classes"].items():
        cls = module.__dict__.get(class_name)
        if cls is None:
            problems.append(f"класса нет в рантайме: {class_name}")
            continue
        for method_name, roles in spec["methods"].items():
            raw = cls.__dict__.get(method_name, getattr(cls, method_name, None))
            for item in roles:
                suffix = f"[{item['role']}]" if item["kind"] == "property" else ""
                label = f"{class_name}.{method_name}{suffix}"
                kind = item["kind"]
                if kind == "property":
                    if not isinstance(raw, property):
                        problems.append(f"вид дескриптора не совпадает (ожидался property): {label}")
                        continue
                    target = {"getter": raw.fget, "setter": raw.fset, "deleter": raw.fdel}[item["role"]]
                    if target is None:
                        problems.append(f"роль дескриптора отсутствует: {label}")
                        continue
                elif kind in ("staticmethod", "classmethod"):
                    expected_type = staticmethod if kind == "staticmethod" else classmethod
                    if not isinstance(raw, expected_type):
                        problems.append(f"вид дескриптора не совпадает (ожидался {kind}): {label}")
                        continue
                    target = raw.__func__
                else:
                    if isinstance(raw, (staticmethod, classmethod, property)):
                        problems.append(f"вид дескриптора не совпадает (ожидалась функция): {label}")
                        continue
                    target = raw
                if target is None:
                    problems.append(f"метода нет в рантайме: {label}")
                    continue
                if not verify_code(target, item["code"], label):
                    continue
                counters["functions"] += 1
                verify_defaults(target, item["defaults"], label)
    return {"problems": problems, **counters}


def runtime_code(module_name: str):
    """Код модуля у фактического загрузчика (в бандле — замороженный импортёр).

    Возвращает (код, ошибка, отсутствует). `отсутствует` — модуль не входит в
    поставку (служебный инструмент), это не расхождение сборки.
    """
    module = sys.modules.get(module_name)
    if module is None:
        try:
            __import__(module_name)
        except ModuleNotFoundError as exc:  # noqa: BLE001
            # Отсутствие самого модуля и отсутствие его зависимости — разное:
            # второе означает, что модуль есть, но сломан.
            if getattr(exc, "name", None) == module_name:
                return None, f"модуль не импортируется: {exc}", True
            return None, f"модуль не импортируется: {exc}", False
        except Exception as exc:  # noqa: BLE001 - отчёт не должен падать трейсом
            return None, f"модуль не импортируется: {exc}", False
        module = sys.modules.get(module_name)
    if module is None:
        return None, "модуль не загружен", False
    loader = getattr(getattr(module, "__spec__", None), "loader", None)
    getter = getattr(loader, "get_code", None)
    if getter is not None:
        try:
            code = getter(module_name)
        except Exception as exc:  # noqa: BLE001
            code = None
            error = f"загрузчик не отдал код: {exc}"
        else:
            error = ""
        if code is not None:
            return code, "", False
        return None, error or "загрузчик не отдал код", False
    return None, "у загрузчика нет get_code: код рантайма непроверяем", False


def verify_module(module_name: str, source: str) -> dict:
    """Сверяет модуль рантайма со снимком. Пустые списки ошибок — совпадение."""
    result = {"module": module_name, "matched": 0, "problems": [], "checked": False, "absent": False}
    expected = compile(source, f"<snapshot:{module_name}>", "exec", dont_inherit=True)
    actual, error, absent = runtime_code(module_name)
    if actual is None:
        if absent:
            result["absent"] = True
            return result
        result["problems"].append(f"код рантайма не получен: {error}")
        return result
    result["checked"] = True
    if encode_code(expected) != encode_code(actual):
        expected_digest = code_digest(expected)
        actual_digest = code_digest(actual)
        result["problems"].append(
            f"код модуля расходится: снимок {expected_digest[:16]} != бандл {actual_digest[:16]}"
        )
    names_expected = dict(iter_codes(expected))
    names_actual = dict(iter_codes(actual))
    for name in sorted(set(names_expected) - set(names_actual)):
        result["problems"].append(f"функция есть в снимке, но нет в бандле: {name}")
    for name in sorted(set(names_actual) - set(names_expected)):
        result["problems"].append(f"функция есть в бандле, но нет в снимке: {name}")
    result["matched"] = 1 + len(names_expected)

    module = sys.modules[module_name]
    for name, value in module_scalars(expected).items():
        if name not in module.__dict__:
            result["problems"].append(f"константа модуля отсутствует в рантайме: {name}")
            continue
        live = module.__dict__[name]
        if encode_value(value) != encode_value(live):
            result["problems"].append(
                f"константа модуля расходится: {name}: снимок {value!r} != бандл {live!r}"
            )
    checks = runtime_function_checks(module, source, expected, actual)
    result["functions"] = checks["functions"]
    result["defaults"] = checks["defaults"]
    result["skipped_defaults"] = checks["skipped"]
    result["wrapped"] = checks["wrapped"]
    result["problems"].extend(checks["problems"])
    return result


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--build-report" not in argv:
        print("использование: build_report.py --build-report", file=sys.stderr)
        return 2
    version = "?"
    try:
        import carrier_app
        version = getattr(carrier_app, "APP_VERSION", "?")
    except Exception:  # noqa: BLE001
        version = "?"
    root = snapshot_root()
    print(f"BUILD-REPORT version={version} frozen={int(bool(getattr(sys, 'frozen', False)))} "
          f"python={sys.version.split()[0]}", file=sys.stdout)
    return build_report_body(root)


def build_report_body(root: str) -> int:
    rows, problems = verify_snapshot(root)
    print(f"SOURCES checked={len(rows)} manifest={MANIFEST}")
    code_matched = functions = defaults = skipped = verified = absent = unresolved = 0
    absent_names: list[str] = []
    verified_names: set[str] = set()
    for rel, module_name, text in rows:
        try:
            outcome = verify_module(module_name, text)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{module_name}: сверка не выполнена: {exc}")
            unresolved += 1
            continue
        if outcome["absent"]:
            absent += 1
            absent_names.append(module_name)
            if module_name not in OPTIONAL_SERVICE:
                problems.append(f"{module_name}: обязательный модуль отсутствует в поставке")
            continue
        if not outcome["checked"]:
            unresolved += 1
        else:
            verified += 1
            verified_names.add(module_name)
        code_matched += outcome["matched"]
        functions += int(outcome.get("functions", 0))
        defaults += int(outcome.get("defaults", 0))
        skipped += int(outcome.get("skipped_defaults", 0))
        problems.extend(f"{module_name}: {item}" for item in outcome["problems"])
    for required in REQUIRED_RUNTIME:
        if required not in verified_names:
            problems.append(f"{required}: обязательный модуль не проверен")
    print(f"MODULES shipped={len(rows) - absent} verified={verified} "
          f"absent={absent} unresolved={unresolved} required={len(REQUIRED_RUNTIME)}")
    if absent_names:
        print("ABSENT " + ", ".join(sorted(absent_names)))
    print(f"CODE matched={code_matched} functions={functions} defaults={defaults} "
          f"skipped_defaults={skipped} unresolved={unresolved} failed={len(problems)}")
    for problem in problems:
        print(f"MISMATCH {problem}")
    if problems or unresolved or not rows:
        print("BUILD-REPORT mismatch")
        return 2
    print("BUILD-REPORT ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
