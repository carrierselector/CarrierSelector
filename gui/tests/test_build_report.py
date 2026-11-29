"""Тесты сверки сборки со снимком исходников.

Проверяют то, что ломает доказательство «собрано из этих исходников»:
подмену модульной константы или значения по умолчанию, исчезнувшую функцию,
исполняемую обёртку декоратора, вид дескриптора и роли аксессоров property,
неполный набор умолчаний, склейку констант без границ в отпечатке, потерянную
таблицу исключений и непроверяемый код рантайма (он не должен давать PASS).
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import os
import importlib.util
import io
import sys
import types
import unittest
from pathlib import Path

GUI = Path(__file__).resolve().parent.parent
CORE = GUI.parent
sys.path.insert(0, str(GUI))

import build_report as br  # noqa: E402


def code_of(source: str):
    """Объект кода первой функции из исходника."""
    module = compile(source, "<test>", "exec", dont_inherit=True)
    for const in module.co_consts:
        if hasattr(const, "co_code"):
            return const
    raise AssertionError("в исходнике нет функции")


class _FixedLoader:
    """Загрузчик, который отдаёт выбранный код вместо файла."""

    def __init__(self, code):
        self.code = code

    def get_code(self, name):
        return self.code

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        exec(self.code, module.__dict__)


def install(name: str, runtime_code, executed_code=None):
    """Регистрирует модуль: `runtime_code` — то, что отдаёт загрузчик."""
    module = types.ModuleType(name)
    exec(executed_code if executed_code is not None else runtime_code, module.__dict__)
    module.__spec__ = importlib.util.spec_from_loader(name, _FixedLoader(runtime_code))
    sys.modules[name] = module
    return module


class FingerprintTest(unittest.TestCase):
    def test_constants_are_length_delimited(self):
        left = code_of("def f(x):\n    return 1000 if x else 20003000\n")
        right = code_of("def f(x):\n    return 10002000 if x else 3000\n")
        self.assertNotEqual(br.code_digest(left), br.code_digest(right))

    def test_exception_table_is_part_of_the_digest(self):
        code = code_of("def f(x):\n    try:\n        return 1 / x\n    except Exception:\n        return 0\n")
        self.assertTrue(code.co_exceptiontable)
        stripped = code.replace(co_exceptiontable=b"")
        self.assertNotEqual(br.code_digest(code), br.code_digest(stripped))

    def test_positional_only_argcount_is_part_of_the_digest(self):
        plain = code_of("def f(x):\n    return x\n")
        positional = code_of("def f(x, /):\n    return x\n")
        self.assertNotEqual(plain.co_posonlyargcount, positional.co_posonlyargcount)
        self.assertNotEqual(br.code_digest(plain), br.code_digest(positional))

    def test_sets_are_ordered_by_content(self):
        left = br.encode_value(frozenset({"a", "b", "c"}))
        right = br.encode_value(frozenset({"c", "a", "b"}))
        self.assertEqual(left, right)


class ModuleVerificationTest(unittest.TestCase):
    def tearDown(self):
        for name in ("fake_core", "fake_missing"):
            sys.modules.pop(name, None)

    def test_identical_module_matches(self):
        source = "LIMIT = 1\n\ndef f(x=1):\n    return LIMIT + x\n"
        install("fake_core", compile(source, "<runtime>", "exec", dont_inherit=True))
        outcome = br.verify_module("fake_core", source)
        self.assertTrue(outcome["checked"])
        self.assertEqual([], outcome["problems"])
        self.assertEqual(2, outcome["matched"])  # модуль + f

    def test_module_constant_substitution_is_detected(self):
        source = "LIMIT = 1\n\ndef f(x=1):\n    return LIMIT + x\n"
        module = install("fake_core", compile(source, "<runtime>", "exec", dont_inherit=True))
        module.LIMIT = 2
        outcome = br.verify_module("fake_core", source)
        self.assertTrue(any("константа модуля расходится" in item for item in outcome["problems"]))

    def test_default_argument_substitution_is_detected(self):
        source = "LIMIT = 1\n\ndef f(x=1):\n    return LIMIT + x\n"
        module = install("fake_core", compile(source, "<runtime>", "exec", dont_inherit=True))
        module.f.__defaults__ = (2,)
        outcome = br.verify_module("fake_core", source)
        self.assertTrue(any("по умолчанию расходятся" in item for item in outcome["problems"]))

    def test_missing_function_is_detected(self):
        snapshot = "def f():\n    return 1\n\ndef g():\n    return 2\n"
        runtime = compile("def f():\n    return 1\n", "<runtime>", "exec", dont_inherit=True)
        install("fake_core", runtime)
        outcome = br.verify_module("fake_core", snapshot)
        self.assertTrue(any("нет в бандле: g" in item for item in outcome["problems"]))

    def test_deleted_runtime_function_is_detected(self):
        """Загрузчик отдаёт полный код, а в модуле функции уже нет."""
        source = "def f():\n    return 1\n\ndef g():\n    return 2\n"
        runtime = compile(source, "<runtime>", "exec", dont_inherit=True)
        module = install("fake_core", runtime)
        del module.f
        outcome = br.verify_module("fake_core", source)
        self.assertTrue(any("функции нет в рантайме: f" in item for item in outcome["problems"]))

    def test_replaced_runtime_code_is_detected(self):
        """Код загрузчика верный, а фактическая функция подменена."""
        source = "def f():\n    return 100\n"
        runtime = compile(source, "<runtime>", "exec", dont_inherit=True)
        module = install("fake_core", runtime)
        self.assertEqual(100, module.f())
        module.f.__code__ = compile("def other():\n    return 200000\n", "<swap>", "exec",
                                    dont_inherit=True).co_consts[0]
        self.assertEqual(200000, module.f())
        outcome = br.verify_module("fake_core", source)
        self.assertTrue(any("реализация в рантайме не совпадает" in item for item in outcome["problems"]))

    def test_keyword_only_default_substitution_is_detected(self):
        source = "def f(*, x=1):\n    return x\n"
        module = install("fake_core", compile(source, "<runtime>", "exec", dont_inherit=True))
        module.f.__kwdefaults__ = {"x": 2}
        outcome = br.verify_module("fake_core", source)
        self.assertTrue(any("keyword-only умолчание расходится" in item for item in outcome["problems"]))

    def test_none_scalar_substitution_is_detected(self):
        """None — полноценная константа, её подмена обязана ловиться."""
        source = "LIMIT = None\n\ndef f():\n    return LIMIT\n"
        module = install("fake_core", compile(source, "<runtime>", "exec", dont_inherit=True))
        module.LIMIT = 2
        outcome = br.verify_module("fake_core", source)
        self.assertTrue(any("константа модуля расходится" in item for item in outcome["problems"]))

    def test_set_and_frozenset_defaults_differ(self):
        source = "def f(x={1}):\n    return type(x).__name__\n"
        module = install("fake_core", compile(source, "<runtime>", "exec", dont_inherit=True))
        module.f.__defaults__ = (frozenset({1}),)
        outcome = br.verify_module("fake_core", source)
        self.assertTrue(any("по умолчанию расходятся" in item for item in outcome["problems"]))

    def test_mutated_wrapper_code_is_detected(self):
        """Исполняется обёртка декоратора: её собственный код тоже сверяется."""
        source = (
            "from functools import wraps\n"
            "def deco(f):\n"
            "    @wraps(f)\n"
            "    def wrapper():\n"
            "        return f() + 1000\n"
            "    return wrapper\n"
            "@deco\n"
            "def f():\n"
            "    return 1\n"
        )
        module = install("fake_core", compile(source, "<runtime>", "exec", dont_inherit=True))
        self.assertEqual(1001, module.f())
        wrapper = module.f.__code__
        module.f.__code__ = wrapper.replace(
            co_consts=tuple(2000 if const == 1000 else const for const in wrapper.co_consts))
        self.assertEqual(2001, module.f())
        outcome = br.verify_module("fake_core", source)
        self.assertTrue(any("исполняемый код вне снимка" in item for item in outcome["problems"]))

    def test_changed_descriptor_kind_is_detected(self):
        """staticmethod, заменённый обычной функцией, меняет привязку аргументов."""
        source = (
            "class C:\n"
            "    @staticmethod\n"
            "    def s(x=1):\n"
            "        return x\n"
        )
        module = install("fake_core", compile(source, "<runtime>", "exec", dont_inherit=True))
        self.assertEqual(1, module.C().s())
        module.C.s = module.C.__dict__["s"].__func__
        outcome = br.verify_module("fake_core", source)
        self.assertTrue(any("вид дескриптора не совпадает" in item for item in outcome["problems"]))

    def test_swapped_property_roles_are_detected(self):
        """Роли fget/fset сравниваются отдельно, а не как мультимножество кодов."""
        source = (
            "class C:\n"
            "    @property\n"
            "    def p(self):\n"
            "        return 1\n"
            "    @p.setter\n"
            "    def p(self, value):\n"
            "        self._p = value\n"
        )
        module = install("fake_core", compile(source, "<runtime>", "exec", dont_inherit=True))
        prop = module.C.__dict__["p"]
        module.C.p = property(prop.fset, prop.fget)
        outcome = br.verify_module("fake_core", source)
        self.assertTrue(any("не совпадает со снимком" in item for item in outcome["problems"]))

    def test_method_default_substitution_is_detected(self):
        source = "class C:\n    def m(self, x=1):\n        return x\n"
        module = install("fake_core", compile(source, "<runtime>", "exec", dont_inherit=True))
        module.C.m.__defaults__ = (2,)
        outcome = br.verify_module("fake_core", source)
        self.assertTrue(any("по умолчанию расходятся: C.m" in item for item in outcome["problems"]))

    def test_added_keyword_default_for_required_argument_is_detected(self):
        source = "def f(*, x):\n    return x\n"
        module = install("fake_core", compile(source, "<runtime>", "exec", dont_inherit=True))
        module.f.__kwdefaults__ = {"x": 2}
        outcome = br.verify_module("fake_core", source)
        self.assertTrue(any("набор keyword-only умолчаний расходится" in item
                            for item in outcome["problems"]))

    def test_extra_keyword_default_key_is_detected(self):
        source = "def f(*, x, y=1):\n    return x + y\n"
        module = install("fake_core", compile(source, "<runtime>", "exec", dont_inherit=True))
        module.f.__kwdefaults__ = {"x": 2, "y": 1}
        outcome = br.verify_module("fake_core", source)
        self.assertTrue(any("набор keyword-only умолчаний расходится" in item
                            for item in outcome["problems"]))

    def test_broken_module_is_not_treated_as_optional(self):
        """Модуль есть, но его зависимость отсутствует: это не «нет в поставке»."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cs_broken_module.py"
            path.write_text("import cs_missing_transitive_dependency\n\ndef f():\n    return 1\n",
                            encoding="utf-8")
            sys.path.insert(0, tmp)
            try:
                outcome = br.verify_module("cs_broken_module", "def f():\n    return 1\n")
            finally:
                sys.path.remove(tmp)
                sys.modules.pop("cs_broken_module", None)
        self.assertFalse(outcome["checked"])
        self.assertFalse(outcome["absent"])
        self.assertTrue(outcome["problems"])

    def test_unverifiable_runtime_code_never_passes(self):
        snapshot = "def f():\n    return 1\n"
        engine = types.ModuleType("fake_missing")
        engine.__spec__ = importlib.util.spec_from_loader("fake_missing", loader=None)
        sys.modules["fake_missing"] = engine
        outcome = br.verify_module("fake_missing", snapshot)
        self.assertFalse(outcome["checked"])
        self.assertTrue(outcome["problems"])

    def test_stale_self_consistent_snapshot_fails(self):
        """Манифест соответствует снимку, но снимок — не тот код, что в бандле."""
        import tempfile

        text = (CORE / "carrier_app.py").read_text(encoding="utf-8")
        stale = text.replace("APP_VERSION = ", "APP_VERSION = \"0.0.0-stale\"  # ", 1)
        self.assertNotEqual(text, stale)
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = br_import()
            rows = dict(snapshot.snapshot(tmp))
            (Path(tmp) / "carrier_app.py").write_text(stale, encoding="utf-8", newline="\n")
            rows["carrier_app.py"] = hashlib.sha256(stale.encode("utf-8")).hexdigest()
            with open(Path(tmp) / br.MANIFEST, "w", encoding="utf-8") as fh:
                for rel, digest in rows.items():
                    fh.write(f"{digest}  {rel}\n")
            verified, problems = br.verify_snapshot(tmp)
            self.assertEqual([], problems)  # снимок внутренне согласован
            source = dict((rel, text_part) for rel, _, text_part in verified)["carrier_app.py"]
            # Ядро берётся из репозитория, как в бандле: иначе результат зависит
            # от того, импортировал ли его предыдущий тест.
            if str(CORE) not in sys.path:
                sys.path.insert(0, str(CORE))
            outcome = br.verify_module("carrier_app", source)
            self.assertTrue(any("расходится" in item for item in outcome["problems"]))


class ModulePolicyTest(unittest.TestCase):
    def test_required_and_optional_modules_are_disjoint(self):
        self.assertIn("carrier_app", br.REQUIRED_RUNTIME)
        self.assertIn("tools.install_prepared_pair", br.REQUIRED_RUNTIME)
        self.assertIn("tools.read_phone_carrier_state", br.REQUIRED_RUNTIME)
        self.assertIn("tools.device_lock", br.REQUIRED_RUNTIME)
        self.assertFalse(set(br.REQUIRED_RUNTIME) & set(br.OPTIONAL_SERVICE))
        self.assertEqual(12, len(set(br.REQUIRED_RUNTIME) | set(br.OPTIONAL_SERVICE)))

    def test_snapshot_and_report_cover_the_same_files(self):
        """Снимок, отчёт и проверка бандла описывают один и тот же набор файлов."""
        snapshot = br_import()
        self.assertEqual(sorted(snapshot.FILES), sorted(br.MODULES))
        self.assertEqual(sorted(snapshot.FILES), sorted(verify_dist_import().EXPECTED_SOURCES))
        for rel in snapshot.FILES:
            self.assertTrue((CORE / rel).is_file(), rel)

    def test_every_tools_module_imported_by_the_core_is_covered(self):
        """Модуль tools/, который импортирует ядро, обязан попадать в отчёт.

        Проверка появилась после tools/device_lock.py: блокировка телефона
        вошла в ядро, но осталась вне снимка и вне сверки сборки.
        """
        tree = ast.parse((CORE / "carrier_app.py").read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module == "tools":
                    imported.update(f"tools.{alias.name}" for alias in node.names)
                elif module.startswith("tools."):
                    imported.add(module)
            elif isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names
                                if alias.name.startswith("tools."))
        self.assertTrue(imported)
        covered = set(br.REQUIRED_RUNTIME) | set(br.OPTIONAL_SERVICE)
        for name in sorted(imported):
            with self.subTest(module=name):
                self.assertIn(name, br.MODULES.values())
                self.assertIn(name, covered)

    def test_required_module_missing_fails_the_report(self):
        """Обязательный модуль вне поставки — отказ, даже если он «не импортируется»."""
        import tempfile

        snapshot = br_import()
        with tempfile.TemporaryDirectory() as tmp:
            rows = dict(snapshot.snapshot(tmp))
            # убираем carrier_app из манифеста и файлов: он обязателен
            rows.pop("carrier_app.py")
            (Path(tmp) / "carrier_app.py").unlink()
            with open(Path(tmp) / br.MANIFEST, "w", encoding="utf-8") as fh:
                for rel, digest in rows.items():
                    fh.write(f"{digest}  {rel}\n")
            os.environ[br.SNAPSHOT_ENV] = tmp
            try:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = br.build_report_body(tmp)
            finally:
                os.environ.pop(br.SNAPSHOT_ENV, None)
            self.assertEqual(2, code, out.getvalue())
            self.assertIn("carrier_app: обязательный модуль не проверен", out.getvalue())


class ReportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(CORE))

    @classmethod
    def tearDownClass(cls):
        if str(CORE) in sys.path:
            sys.path.remove(str(CORE))

    def test_report_passes_on_the_real_core_snapshot(self):
        import tempfile

        snapshot = br_import()
        with tempfile.TemporaryDirectory() as tmp:
            rows = snapshot.snapshot(tmp)
            self.assertEqual(12, len(rows))
            os.environ[br.SNAPSHOT_ENV] = tmp
            try:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = br.main(["--build-report"])
            finally:
                os.environ.pop(br.SNAPSHOT_ENV, None)
            self.assertEqual(0, code, out.getvalue())
            self.assertIn("BUILD-REPORT ok", out.getvalue())
            self.assertIn("MODULES shipped=12 verified=12 absent=0 unresolved=0 required=6", out.getvalue())

    def test_report_without_manifest_fails(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            os.environ[br.SNAPSHOT_ENV] = tmp
            try:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = br.main(["--build-report"])
            finally:
                os.environ.pop(br.SNAPSHOT_ENV, None)
            self.assertEqual(2, code, out.getvalue())
            self.assertIn("BUILD-REPORT mismatch", out.getvalue())

    def test_report_with_extra_manifest_file_fails(self):
        import os
        import tempfile

        snapshot = br_import()
        with tempfile.TemporaryDirectory() as tmp:
            snapshot.snapshot(tmp)
            with open(os.path.join(tmp, br.MANIFEST), "a", encoding="utf-8") as fh:
                fh.write(f"{'0' * 64}  tools/extra.py\n")
            os.environ[br.SNAPSHOT_ENV] = tmp
            try:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = br.main(["--build-report"])
            finally:
                os.environ.pop(br.SNAPSHOT_ENV, None)
            self.assertEqual(2, code, out.getvalue())


def verify_dist_import():
    spec = importlib.util.spec_from_file_location(
        "cs_verify_dist", GUI / "packaging" / "verify_dist.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def br_import():
    spec = importlib.util.spec_from_file_location(
        "cs_snapshot_sources", GUI / "packaging" / "snapshot_sources.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    unittest.main()
