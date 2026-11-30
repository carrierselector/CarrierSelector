"""Тесты сборки пользовательского ZIP и приёмочных ожиданий.

Проверяют ровно то, что ломается при упаковке: потеря папки приложения,
потеря бита запуска и symlink, отсутствие документов, несовпадение SHA256.txt,
а также fail-closed поведение приёмочного скрипта на усечённом каталоге.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
from types import SimpleNamespace
import json
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

GUI = Path(__file__).resolve().parent.parent
PACKAGING = GUI / "packaging"
ACCEPT = GUI.parent / "acceptance" / "accept_zip.py"


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _bash():
    """bash для сборки: на Windows `bash` в System32 — это запускалка WSL."""
    if os.name != "nt":
        return "bash"
    candidates = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe",
        Path(os.environ.get("ProgramW6432", r"C:\Program Files")) / "Git" / "bin" / "bash.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Git" / "bin" / "bash.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    raise unittest.SkipTest("не найден bash Git for Windows")


class ZipPackagingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.make_zip = load("cs_make_zip", PACKAGING / "make_zip.py")

    def build(self, source: Path, label: str, out: Path, kind: str = "mac") -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            self.make_zip.main([str(source), "--label", label, "--kind", kind, "--out", str(out)])

    def test_zip_keeps_launcher_docs_and_sums(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "CarrierSelector.app" / "Contents" / "MacOS"
            app.mkdir(parents=True)
            launcher = app / "CarrierSelector"
            launcher.write_bytes(b"#!/bin/sh\nexit 0\n")
            launcher.chmod(0o755)
            (root / "CarrierSelector.app" / "Contents" / "Info.plist").write_text("<plist/>", encoding="utf-8")
            out = root / "out"
            self.build(root / "CarrierSelector.app", "Test Platform", out)
            archive = next(out.glob("*.zip"))
            with zipfile.ZipFile(archive) as zipped:
                names = zipped.namelist()
                prefix = "CarrierSelector v6.5.2 - Test Platform"
                sums = zipped.read(f"{prefix}/SHA256.txt").decode()
                readme = zipped.read(f"{prefix}/README.txt").decode()
            self.assertIn(f"{prefix}/CarrierSelector.app/", names)
            self.assertIn(f"{prefix}/README.txt", names)
            self.assertIn("Contents/MacOS/CarrierSelector", sums)
            # В архиве только приложение и одна инструкция: старых документов нет.
            top = {name[len(prefix) + 1:].split("/")[0]
                   for name in names if name.startswith(prefix + "/")}
            top.discard("")  # сама папка релиза
            self.assertEqual({"CarrierSelector.app", "README.txt", "SHA256.txt"}, top)
            self.assertNotIn("INSTRUCTION-RU.txt", names)
            self.assertNotIn("CLI.txt", names)
            self.assertIn("--cs-cli", readme)
            self.assertIn("Выберите действие", readme)
            self.assertNotIn("ЧТО НОВОГО", readme)

    def test_readme_matches_platform(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "CarrierSelector"
            binary.write_bytes(b"bin")
            binary.chmod(0o755)
            for kind, title in (("linux", "ПЕРВЫЙ ЗАПУСК В LINUX"),
                                ("windows", "ПЕРВЫЙ ЗАПУСК В WINDOWS")):
                out = root / f"out-{kind}"
                self.build(binary, f"Test {kind}", out, kind=kind)
                archive = next(out.glob("*.zip"))
                with zipfile.ZipFile(archive) as zipped:
                    name = next(n for n in zipped.namelist() if n.endswith("README.txt"))
                    text = zipped.read(name).decode()
                self.assertIn(title, text)
                self.assertIn("--cs-cli", text)
                self.assertNotIn("xattr -dr", text)
                self.assertNotIn("{", text)
                if kind == "linux":
                    self.assertNotIn("python3-tk", text)
                    self.assertNotIn("python3-qt", text)

    def test_mac_readme_matches_the_selected_architecture(self):
        for label, architecture, other in (
                ("macOS Intel", "Intel (x86_64)", "Apple Silicon"),
                ("macOS Apple Silicon", "Apple Silicon (arm64)", "Intel")):
            with self.subTest(label=label):
                text = self.make_zip.build_readme(
                    PACKAGING / "assets", "mac", "6.5.2", label,
                    "CarrierSelector.app", "./CarrierSelector.app/Contents/MacOS/CarrierSelector")
                self.assertIn(f"Mac с процессором {architecture}, macOS 11", text)
                self.assertIn(f"Эта сборка проверена в CI на {label.replace('macOS', 'macOS 15')}", text)
                self.assertNotIn(other, text)
                self.assertNotIn("12 или новее", text)
                self.assertNotIn("{mac_", text)

    def test_readme_documents_system_theme_on_every_platform(self):
        """Во всех трёх README есть системная тема и нет следов ручного режима."""
        assets = PACKAGING / "assets"
        for kind in ("mac", "windows", "linux"):
            text = self.make_zip.build_readme(
                assets, kind, "6.5.2", f"Test {kind}", "CarrierSelector", "./CarrierSelector")
            self.assertIn("системную тему", text, f"README-{kind}: нет системной темы")
            for stale in ("⌘T", "Ctrl+T", "--theme MODE", "переключает три режима"):
                self.assertNotIn(stale, text, f"README-{kind}: остался ручной режим {stale}")

    @unittest.skipUnless(os.name != "nt", "пути состояния POSIX проверяются на POSIX")
    def test_readme_fallback_log_folder_matches_the_core(self):
        """Резервный путь в README совпадает с `carrier_app.state_root`."""
        core = str(GUI.parent)
        if core not in sys.path:
            sys.path.insert(0, core)
        import carrier_app

        expected = {
            "mac": "~/Library/Application Support/CarrierSelector/logs",
            "windows": "%LOCALAPPDATA%\\CarrierSelector\\logs",
            "linux": "~/.local/state/CarrierSelector/logs",
        }
        assets = PACKAGING / "assets"
        for kind, marker in expected.items():
            text = self.make_zip.build_readme(
                assets, kind, "6.5.2", f"Test {kind}", "CarrierSelector", "./CarrierSelector")
            self.assertIn(marker, text, f"README-{kind}: неверный резервный путь журнала")
            self.assertNotIn("{log_dir}", text)
        # Ядро и документация должны описывать одну и ту же папку.
        with mock.patch.object(carrier_app.sys, "platform", "linux"), \
                mock.patch.object(carrier_app.os, "name", "posix"), \
                mock.patch.dict(carrier_app.os.environ, {"XDG_STATE_HOME": "/state"}, clear=False), \
                mock.patch.object(carrier_app, "make_private_dir"), \
                mock.patch.object(carrier_app.os, "chmod"):
            self.assertEqual(str(carrier_app.state_root()), "/state/CarrierSelector")

    def test_readme_never_promises_retry_over_an_unconfirmed_attempt(self):
        """RETRY не подаётся как способ обойти запрет поверх неизвестного исхода."""
        assets = PACKAGING / "assets"
        for kind in ("mac", "windows", "linux"):
            text = self.make_zip.build_readme(
                assets, kind, "6.5.2", f"Test {kind}", "CarrierSelector", "./CarrierSelector")
            self.assertIn("пункт 4 только читает телефон", text.lower(),
                          f"README-{kind}: нет оговорки о чтении без записи")
            self.assertIn("подтверждённый сброс (пункт 3)", text.lower(),
                          f"README-{kind}: не указан путь снятия запрета")
            for stale in ("Повтор после неподтверждённой попытки требует отдельного",
                          "пакет можно отправить ещё раз"):
                self.assertNotIn(stale, text, f"README-{kind}: остался обход через RETRY")

    def test_executable_bit_and_symlink_survive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            macos = root / "CarrierSelector.app" / "Contents" / "MacOS"
            macos.mkdir(parents=True)
            launcher = macos / "CarrierSelector"
            launcher.write_bytes(b"bin")
            launcher.chmod(0o755)
            lib = root / "CarrierSelector.app" / "Contents" / "libreal.dylib"
            lib.write_bytes(b"lib")
            (root / "CarrierSelector.app" / "Contents" / "lib.dylib").symlink_to("libreal.dylib")
            out = root / "out"
            self.build(root / "CarrierSelector.app", "P", out)
            archive = next(out.glob("*.zip"))
            with zipfile.ZipFile(archive) as zipped:
                info = zipped.getinfo("CarrierSelector v6.5.2 - P/CarrierSelector.app/Contents/MacOS/CarrierSelector")
                link = zipped.getinfo("CarrierSelector v6.5.2 - P/CarrierSelector.app/Contents/lib.dylib")
                self.assertTrue(info.external_attr >> 16 & stat.S_IXUSR, "потерян бит запуска")
                self.assertEqual(link.external_attr >> 16 & 0o170000, stat.S_IFLNK, "symlink сохранён как файл")
                self.assertEqual(zipped.read(link).decode(), "libreal.dylib")

    def test_repeat_build_is_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "dir").mkdir()
            (root / "dir" / "CarrierSelector").write_bytes(b"x" * 100)
            digests = []
            for index in range(2):
                out = root / f"out{index}"
                self.build(root / "dir", "L", out, kind="linux")
                digests.append(hashlib.sha256(next(out.glob("*.zip")).read_bytes()).hexdigest())
            self.assertEqual(digests[0], digests[1], "сборка не воспроизводима")


class AcceptanceExpectationsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.accept = load("cs_accept_zip", ACCEPT)

    def setUp(self):
        self.accept.results.clear()
        self._quiet = contextlib.redirect_stdout(io.StringIO())
        self._quiet.__enter__()

    def tearDown(self):
        self._quiet.__exit__(None, None, None)

    def make_release(self, root: Path, *, entry: str = "CarrierSelector.app",
                     extra: str = "", readme: bool = True, sums: str = "abc  CarrierSelector.app\n"):
        wrapper = root / "CarrierSelector v6.5.2 - Test Platform"
        wrapper.mkdir()
        if entry.endswith(".app"):
            (wrapper / entry / "Contents" / "MacOS").mkdir(parents=True)
            (wrapper / entry / "Contents" / "MacOS" / "CarrierSelector").write_bytes(b"bin")
        else:
            (wrapper / entry).write_bytes(b"bin")
        if readme:
            (wrapper / "README.txt").write_text("инструкция", encoding="utf-8")
        if sums is not None:
            (wrapper / "SHA256.txt").write_text(sums, encoding="utf-8")
        if extra:
            (wrapper / extra).mkdir()
        return wrapper

    def test_exact_release_layout_passes(self):
        """Приложение, README.txt и SHA256.txt — точный состав архива."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_release(root)
            self.assertEqual([], self.accept.layout_problems(root, "CarrierSelector.app"))

    def test_windows_onedir_layout_passes(self):
        """Windows onedir: папка CarrierSelector с exe и -cli.exe внутри."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wrapper = root / "CarrierSelector v6.5.2 - Windows x64"
            onedir = wrapper / "CarrierSelector"
            onedir.mkdir(parents=True)
            (onedir / "CarrierSelector.exe").write_bytes(b"gui")
            (onedir / "CarrierSelector-cli.exe").write_bytes(b"cli")
            (wrapper / "README.txt").write_text("инструкция", encoding="utf-8")
            (wrapper / "SHA256.txt").write_text(
                "abc  CarrierSelector/CarrierSelector.exe\n", encoding="utf-8")
            binary = self.accept.find_binary(root)
            self.assertEqual("CarrierSelector-cli.exe", binary.name)
            entry = self.accept.release_entry(root, binary)
            self.assertEqual("CarrierSelector", entry)
            self.assertEqual([], self.accept.layout_problems(root, entry, binary))

    def test_binary_outside_entry_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wrapper = self.make_release(root)
            (wrapper / "loose.exe").write_bytes(b"x")
            problems = self.accept.layout_problems(
                root, "CarrierSelector.app", wrapper / "loose.exe")
        self.assertTrue(any("вне CarrierSelector.app" in item for item in problems), problems)

    def test_extra_directory_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_release(root, extra="docs")
            problems = self.accept.layout_problems(root, "CarrierSelector.app")
        self.assertTrue(any("лишние элементы" in item for item in problems), problems)

    def test_missing_sums_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_release(root, sums=None)
            problems = self.accept.layout_problems(root, "CarrierSelector.app")
        self.assertTrue(any("нет обязательных" in item for item in problems), problems)

    def test_empty_sums_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_release(root, sums="")
            problems = self.accept.layout_problems(root, "CarrierSelector.app")
        self.assertIn("SHA256.txt пуст", problems)

    def test_duplicate_readme_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wrapper = self.make_release(root)
            (wrapper / "CarrierSelector.app" / "README.txt").write_text("копия", encoding="utf-8")
            problems = self.accept.layout_problems(root, "CarrierSelector.app")
        self.assertTrue(any("README.txt найден 2 раз" in item for item in problems), problems)

    def test_old_documents_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wrapper = self.make_release(root)
            (wrapper / "CLI.txt").write_text("старое", encoding="utf-8")
            problems = self.accept.layout_problems(root, "CarrierSelector.app")
        self.assertTrue(any("CLI.txt" in item for item in problems), problems)

    def test_verify_sums_requires_manifest(self):
        """Отсутствие SHA256.txt — FAIL, а не SKIP."""
        with tempfile.TemporaryDirectory() as tmp:
            self.accept.verify_sums(Path(tmp))
        self.assertEqual(self.accept.results[-1]["status"], "FAIL")

    def test_sums_link_outside_the_release_fails(self):
        """Ссылка на файл вне поставки подменяет содержимое архива.

        Хеш при этом совпадает, поэтому проверять нужно саму цель ссылки.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            external = root / "external.so"
            external.write_bytes(b"chuzhoy")
            release = root / "release"
            release.mkdir()
            (release / "runtime.so").symlink_to(external)
            digest = hashlib.sha256(b"chuzhoy").hexdigest()
            (release / "SHA256.txt").write_text(f"{digest}  runtime.so\n", encoding="utf-8")
            self.accept.verify_sums(release)
        result = self.accept.results[-1]
        self.assertEqual(result["status"], "FAIL", result)
        self.assertIn("ссылка вне каталога", result["detail"])

    def test_sums_link_to_external_directory_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside"
            outside.mkdir()
            (outside / "payload.bin").write_bytes(b"x")
            release = root / "release"
            release.mkdir()
            (release / "bundled").symlink_to(outside, target_is_directory=True)
            (release / "SHA256.txt").write_text("", encoding="utf-8")
            self.accept.verify_sums(release)
        result = self.accept.results[-1]
        self.assertEqual(result["status"], "FAIL", result)
        self.assertIn("ссылка вне каталога", result["detail"])

    def test_internal_directory_link_is_ignored_like_the_generator(self):
        """Внутренняя ссылка на каталог не обходится и генератором: набор тот же."""
        with tempfile.TemporaryDirectory() as tmp:
            release = Path(tmp) / "release"
            (release / "real").mkdir(parents=True)
            (release / "real" / "module.so").write_bytes(b"data")
            (release / "alias").symlink_to(release / "real", target_is_directory=True)
            digest = hashlib.sha256(b"data").hexdigest()
            (release / "SHA256.txt").write_text(
                f"{digest}  real/module.so\n", encoding="utf-8")
            self.accept.verify_sums(release)
        result = self.accept.results[-1]
        self.assertEqual(result["status"], "PASS", result)

    def test_missing_catalog_directory_fails(self):
        """Отсутствие embedded_catalog — отказ, а не пропуск проверки."""
        with tempfile.TemporaryDirectory() as tmp:
            self.accept.catalog_report(Path(tmp), None, "full")
        self.assertEqual(self.accept.results[-1]["status"], "FAIL")

    def test_aggregate_rejects_mandatory_failure(self):
        """Код возврата приёмки ненулевой при любом FAIL, SKIP его не заменяет."""
        self.accept.check("обязательная", False, "провал")
        self.assertEqual(1, self.accept.aggregate(self.accept.results))
        self.accept.results.clear()
        self.accept.check("необязательная", None, "пропуск")
        self.assertEqual(0, self.accept.aggregate(self.accept.results))

    def test_truncated_full_catalog_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "embedded_catalog"
            (tree / "v1").mkdir(parents=True)
            (tree / "catalog.json").write_text("{}", encoding="utf-8")
            self.accept.catalog_report(Path(tmp), None, "full")
        self.assertEqual(self.accept.results[-1]["status"], "FAIL")

    def test_catalog_manifest_requires_every_listed_file(self):
        """Манифест задаёт обязательный состав: отсутствие файла — провал."""
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "embedded_catalog"
            (tree / "v73.0").mkdir(parents=True)
            (tree / "catalog.json").write_text("{}", encoding="utf-8")
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(json.dumps({"files": {
                "catalog.json": hashlib.sha256(b"{}").hexdigest(),
                "v73.0/MTS_ru.bundle": hashlib.sha256(b"bundle").hexdigest(),
            }}), encoding="utf-8")
            self.accept.verify_manifest(tree, manifest, "full", 1)
        self.assertEqual(self.accept.results[-1]["status"], "FAIL")

    def test_catalog_manifest_accepts_complete_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "embedded_catalog"
            (tree / "v73.0").mkdir(parents=True)
            (tree / "catalog.json").write_text("{}", encoding="utf-8")
            (tree / "v73.0" / "MTS_ru.bundle").write_bytes(b"bundle")
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(json.dumps({"files": {
                "catalog.json": hashlib.sha256(b"{}").hexdigest(),
                "v73.0/MTS_ru.bundle": hashlib.sha256(b"bundle").hexdigest(),
            }}), encoding="utf-8")
            self.accept.verify_manifest(tree, manifest, "full", 2)
        self.assertEqual(self.accept.results[-1]["status"], "PASS")

    def test_catalog_manifest_hash_mismatch_fails(self):
        """Оба файла на месте, но содержимое одного не совпало с манифестом."""
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "embedded_catalog"
            (tree / "v73.0").mkdir(parents=True)
            (tree / "catalog.json").write_text("{}", encoding="utf-8")
            (tree / "v73.0" / "MTS_ru.bundle").write_bytes(b"tampered")
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(json.dumps({"files": {
                "catalog.json": hashlib.sha256(b"{}").hexdigest(),
                "v73.0/MTS_ru.bundle": hashlib.sha256(b"bundle").hexdigest(),
            }}), encoding="utf-8")
            self.accept.verify_manifest(tree, manifest, "full", 2)
        last = self.accept.results[-1]
        self.assertEqual(last["status"], "FAIL")
        self.assertIn("расхождений 1", last["detail"])

    def test_catalog_manifest_extra_file_fails(self):
        """Файл каталога вне манифеста — нарушение состава полной сборки."""
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "embedded_catalog"
            (tree / "v73.0").mkdir(parents=True)
            (tree / "catalog.json").write_text("{}", encoding="utf-8")
            (tree / "v73.0" / "extra.bundle").write_bytes(b"extra")
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(json.dumps({"files": {
                "catalog.json": hashlib.sha256(b"{}").hexdigest(),
            }}), encoding="utf-8")
            self.accept.verify_manifest(tree, manifest, "full", 2)
        self.assertEqual(self.accept.results[-1]["status"], "FAIL")


class BuildPreflightTest(unittest.TestCase):
    """Каталог проверяется и собирается одним и тем же путём."""

    def test_spec_and_script_share_catalog_path(self):
        spec = (PACKAGING / "CarrierSelectorGui.spec").read_text(encoding="utf-8")
        script = (PACKAGING / "build_app.sh").read_text(encoding="utf-8")
        self.assertIn('os.environ.get("CS_CATALOG")', spec)
        self.assertIn("export CS_CATALOG", script)
        self.assertIn("pwd -P", script)

    def test_spec_keeps_third_party_tests_out_of_the_bundle(self):
        """Тесты winpty не попадают в архив: гейт чистоты отвергает пути tests/."""
        spec = (PACKAGING / "CarrierSelectorGui.spec").read_text(encoding="utf-8")
        self.assertIn('if package == "winpty"', spec)
        self.assertIn('"winpty/tests" not in', spec)
        self.assertIn('name.startswith("winpty.tests")', spec)

    def test_build_aborts_on_incomplete_alternate_catalog(self):
        """Усечённый альтернативный каталог останавливает сборку до PyInstaller."""
        with tempfile.TemporaryDirectory() as tmp:
            catalog = Path(tmp) / "catalog"
            (catalog / "v73.0").mkdir(parents=True)
            (catalog / "catalog.json").write_text("{}", encoding="utf-8")
            out = Path(tmp) / "dist"
            env = dict(os.environ, CS_CATALOG=str(catalog), PY=sys.executable,
                       CS_SOURCE_SNAPSHOT=str(Path(tmp) / "snap"))
            proc = subprocess.run([_bash(), str(PACKAGING / "build_app.sh"), str(out)],
                                  capture_output=True, text=True, env=env, cwd=str(GUI), timeout=300)
            text = proc.stdout + proc.stderr
            self.assertNotEqual(0, proc.returncode, text)
            # Проверен именно разрешённый путь, а не канонический каталог ядра.
            expected = str(catalog.resolve())
            normalized = text.replace("\\", "/")
            self.assertIn("каталог: " + expected.replace("\\", "/"), normalized, text[-600:])
            self.assertIn("каталог неполный", text)
            self.assertFalse((out / "CarrierSelector.app").exists())


class ThirdPartyNoticeTests(unittest.TestCase):
    """Уведомления обязаны покрывать фактически упакованные компоненты.

    Проверка независима от списка в сборке: компоненты выводятся из содержимого
    бандла, поэтому пропуск Pillow, psutil или qh3 больше не проходит молча.
    """

    @classmethod
    def setUpClass(cls):
        cls.notices = load("cs_notices", PACKAGING / "notices.py")

    def bundle(self, modules=("PIL", "psutil", "qh3")):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        frameworks = Path(temp.name) / "Contents" / "Frameworks"
        frameworks.mkdir(parents=True)
        for module in modules:
            (frameworks / module).mkdir()
            (frameworks / module / f"{module}.so").write_bytes(b"\0")
        return Path(temp.name)

    def write_inventory(self, bundle, rows, *, header=True):
        """Инвентарь сборки: заголовок версии 2 и строки «модуль дистрибутив версия»."""
        frameworks = bundle / "Contents" / "Frameworks"
        lines = [self.notices.INVENTORY_HEADER] if header else []
        lines += [f"module {module} {dist} {version}" for module, dist, version in rows]
        (frameworks / self.notices.INVENTORY_NAME).write_text(
            "\n".join(lines) + "\n", encoding="utf-8")

    def write_notice(self, bundle, modules=("PIL", "psutil", "qh3"), extra=""):
        frameworks = bundle / "Contents" / "Frameworks"
        text = self.notices.render(set(modules), "6.5.2") + extra
        (frameworks / self.notices.NOTICE_NAME).write_text(text, encoding="utf-8")
        return text

    STOCK = (("PIL", "pillow", "11.3.0"), ("psutil", "psutil", "7.0.0"),
             ("qh3", "qh3", "1.9.4"))

    def test_every_packaged_component_gets_its_own_section(self):
        bundle = self.bundle()
        text = self.write_notice(bundle)
        self.write_inventory(bundle, self.STOCK)
        for name in ("pillow", "psutil", "qh3"):
            self.assertIn(f"\n{name} ", text, name)
        self.assertEqual([], self.notices.absent_components(bundle))
        self.assertEqual([], self.notices.notice_problems(bundle))
        self.assertGreater(len(text), 5000, "правовые тексты должны быть целиком")

    def test_component_without_section_is_reported(self):
        bundle = self.bundle(("PIL", "psutil", "qh3", "pydantic_core"))
        self.write_notice(bundle)
        # pydantic-core записан в инвентаре, но раздела у него нет: это дефект.
        self.write_inventory(bundle, self.STOCK + (("pydantic_core", "pydantic-core", "2.46.5"),))
        self.assertIn("pydantic-core", self.notices.absent_components(bundle))
        self.assertTrue(any("pydantic-core" in item
                            for item in self.notices.notice_problems(bundle)))

    def test_build_inventory_covers_modules_kept_in_the_pyz(self):
        """Компонент, живущий только в PYZ, обязан иметь уведомление.

        Обход файлов его не видит, поэтому источником служит инвентарь сборки.
        """
        bundle = self.bundle()
        self.write_notice(bundle)
        self.write_inventory(bundle, self.STOCK + (("rich", "rich", "13.7.1"),))
        self.assertIn("rich", self.notices.bundled_modules(bundle),
                      "инвентарь должен добавлять модули из PYZ")
        self.assertIn("rich", self.notices.absent_components(bundle))
        self.assertTrue(any("rich" in item for item in self.notices.notice_problems(bundle)))

    def test_section_without_legal_text_is_not_a_notice(self):
        """Заголовок без правового текста уведомлением не является."""
        bundle = self.bundle()
        separator = self.notices.SEPARATOR
        self.write_notice(bundle, extra=f"\n{separator}\nrich 13.7.1\n{separator}\n")
        self.write_inventory(bundle, self.STOCK + (("rich", "rich", "13.7.1"),))
        self.assertIn("rich", self.notices.absent_components(bundle),
                      "пустой раздел не закрывает требование уведомления")

    def test_missing_inventory_fails_the_strict_check(self):
        """Без инвентаря полный обход файлов не считается доказательством.

        Иначе удаление инвентаря возвращало бы слепую зону PYZ: файлы на месте,
        разделы полные, а компонент из PYZ уже не проверяется.
        """
        bundle = self.bundle()
        self.write_notice(bundle)
        self.assertIsNone(self.notices.find_inventory(bundle))
        problems = self.notices.notice_problems(bundle)
        self.assertTrue(any("BUILD-INVENTORY" in item for item in problems), problems)

    def test_empty_inventory_fails_the_strict_check(self):
        bundle = self.bundle()
        self.write_notice(bundle)
        self.write_inventory(bundle, ())
        problems = self.notices.notice_problems(bundle)
        self.assertTrue(any("инвентар" in item.lower() for item in problems), problems)

    def test_unmapped_module_stops_the_build(self):
        """Модуль без соответствия — ошибка сборки, а не молчаливый пропуск."""
        with mock.patch.object(self.notices, "distribution_index", return_value={}):
            with self.assertRaises(self.notices.InventoryError) as caught:
                self.notices.inventory_rows({"rich"})
        self.assertIn("rich", str(caught.exception))
        # Свои модули и стандартная библиотека исключены явно.
        with mock.patch.object(self.notices, "distribution_index", return_value={}):
            rows = self.notices.inventory_rows({"carrier_app", "json"})
        self.assertEqual([("carrier_app", "-", "-"), ("json", "-", "-")], rows)

    def test_cpython_build_data_is_exempt_on_every_platform(self):
        """`_sysconfigdata__*` — данные CPython, а не дистрибутив.

        Имя зависит от платформы: `_sysconfigdata__darwin_darwin` на macOS,
        `_sysconfigdata__linux_x86_64-linux-gnu` на Linux. Жёсткое имя macOS
        останавливало сборку на Linux.
        """
        modules = {"_sysconfigdata__linux_x86_64-linux-gnu",
                   "_sysconfigdata__darwin_darwin"}
        with mock.patch.object(self.notices, "distribution_index", return_value={}):
            rows = self.notices.inventory_rows(modules)
        self.assertEqual([("_sysconfigdata__darwin_darwin", "-", "-"),
                          ("_sysconfigdata__linux_x86_64-linux-gnu", "-", "-")], rows)

    @staticmethod
    def fake_dist(name, files):
        """Минимальный дистрибутив для проверки настоящего резолвера."""
        return SimpleNamespace(metadata={"Name": name}, files=list(files))

    def real_resolver(self, distributions, packages):
        metadata = self.notices.metadata
        return (
            mock.patch.object(metadata, "packages_distributions", return_value=packages),
            mock.patch.object(metadata, "distributions", return_value=distributions),
            mock.patch.object(metadata, "version", return_value="312"),
        )

    def test_real_resolver_maps_pywin32_distutils_modules(self):
        """pywin32 держит win32con в win32/lib: владелец доказывается файлами."""
        dist = self.fake_dist("pywin32", ["win32/lib/win32con.py",
                                          "win32/lib/winerror.py",
                                          "win32/lib/win32evtlogutil.py"])
        packages = {"win32": ["pywin32"]}
        patches = self.real_resolver([dist], packages)
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        rows = self.notices.inventory_rows(
            {"win32con", "winerror", "win32evtlogutil"})
        self.assertEqual([("win32con", "pywin32", "312"),
                          ("win32evtlogutil", "pywin32", "312"),
                          ("winerror", "pywin32", "312")], rows)

    def test_path_like_top_level_keys_are_normalized(self):
        """pywin32 пишет в top_level.txt пути win32\lib\win32con."""
        metadata = self.notices.metadata
        with mock.patch.object(metadata, "packages_distributions",
                               return_value={"win32\\lib\\win32con": ["pywin32"]}):
            index = self.notices.distribution_index()
        self.assertEqual(("pywin32",), index.get("win32con"))
        self.assertNotIn("win32\\lib\\win32con", index)

    def test_real_resolver_rejects_ambiguous_and_unknown(self):
        """Два владельца и модуль без владельца — ошибка сборки, не выбор наугад."""
        first = self.fake_dist("pywin32", ["win32/lib/winerror.py"])
        second = self.fake_dist("other", ["otherpkg/lib/winerror.py"])
        packages = {"win32": ["pywin32"], "otherpkg": ["other"]}
        patches = self.real_resolver([first, second], packages)
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        with self.assertRaises(self.notices.InventoryError) as caught:
            self.notices.inventory_rows({"winerror"})
        self.assertIn("winerror", str(caught.exception))
        with self.assertRaises(self.notices.InventoryError) as caught:
            self.notices.inventory_rows({"pythonwin_absent"})
        self.assertIn("pythonwin_absent", str(caught.exception))


    def test_mapped_component_without_metadata_stops_the_build(self):
        """Потеря метаданных на сборочной машине не убирает компонент молча."""
        metadata = self.notices.metadata
        with mock.patch.object(self.notices, "distribution_index",
                               return_value={"ghostmod": ("ghostdist",)}), \
                mock.patch.object(metadata, "version",
                                  side_effect=metadata.PackageNotFoundError("ghostdist")):
            with self.assertRaises(self.notices.InventoryError) as caught:
                self.notices.inventory_rows({"ghostmod"})
        self.assertIn("ghostdist", str(caught.exception))

    def test_dedupe_ignores_read_only_mode_on_windows(self):
        """На Windows режим — это атрибут «только чтение», права задают ACL."""
        dedupe = load("cs_dedupe", PACKAGING / "dedupe.py")
        first = SimpleNamespace(st_mode=0o100644)
        second = SimpleNamespace(st_mode=0o100444)
        if os.name == "nt":
            self.assertTrue(dedupe._same_access(first, second))
        else:
            self.assertFalse(dedupe._same_access(first, second))
        with mock.patch.object(dedupe.os, "name", "nt"):
            self.assertTrue(dedupe._same_access(first, second))

    def test_dedupe_treats_link_limit_as_skipped(self):
        """Предел числа жёстких ссылок — не ошибка сборки, а отдельная копия."""
        dedupe = load("cs_dedupe", PACKAGING / "dedupe.py")
        windows_limit = OSError(0, "too many links")
        windows_limit.winerror = 1142
        posix_limit = OSError(31, "too many links")
        self.assertTrue(dedupe._link_limit(windows_limit))
        self.assertTrue(dedupe._link_limit(posix_limit))
        self.assertFalse(dedupe._link_limit(OSError(13, "denied")))

    def test_strict_check_does_not_need_local_metadata(self):
        """Проверка опирается на инвентарь, а не на установленные пакеты."""
        bundle = self.bundle()
        self.write_notice(bundle)
        self.write_inventory(bundle, self.STOCK)
        with mock.patch.object(self.notices, "distribution_index", return_value={}), \
                mock.patch.object(self.notices.metadata, "distribution",
                                  side_effect=AssertionError("метаданные не нужны")):
            self.assertEqual([], self.notices.notice_problems(bundle))

    def test_acceptance_requires_the_build_inventory(self):
        """Приёмка не должна принимать полные уведомления без инвентаря."""
        accept = load("cs_accept_zip_notices", ACCEPT)
        bundle = self.bundle(("PIL", "psutil", "qh3", "wcwidth", "tzdata"))
        wide = self.STOCK + (("wcwidth", "wcwidth", "0.9.5"), ("tzdata", "tzdata", "2026.6"))
        self.write_notice(bundle, ("PIL", "psutil", "qh3", "wcwidth", "tzdata"))
        self.write_inventory(bundle, wide)
        accept.results.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            accept.licenses_report(bundle)
        self.assertEqual("PASS", accept.results[-1]["status"], accept.results[-1])
        (bundle / "Contents" / "Frameworks" / self.notices.INVENTORY_NAME).unlink()
        accept.results.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            accept.licenses_report(bundle)
        self.assertEqual("FAIL", accept.results[-1]["status"], accept.results[-1])
        self.assertIn("BUILD-INVENTORY", accept.results[-1]["detail"])

    def test_missing_notice_file_is_reported(self):
        bundle = self.bundle()
        self.assertIsNone(self.notices.find_notice(bundle))
        self.assertIn("ПРОБЛЕМА", self._cli(bundle).stdout)

    def _cli(self, bundle):
        return subprocess.run([sys.executable, "-B", str(PACKAGING / "notices.py"), str(bundle)],
                              capture_output=True, text=True, timeout=120)


if __name__ == "__main__":
    unittest.main()
