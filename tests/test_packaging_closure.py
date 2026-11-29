"""Q-PKG-01 (CS-D-025): поставка Windows source-layout содержит все модули tools.

`carrier_app` импортирует `tools.device_lock` безусловно, поэтому раскладка без
этого файла не запускается вообще. Здесь проверяется фактическое копирование
`package_release.main(... windows ...)` на крошечных фикстурах и замыкание
импортов по настоящим исходникам.
"""

import ast
import contextlib
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from tools import package_release

ROOT = Path(__file__).resolve().parents[1]


def tools_imports(paths) -> set[str]:
    """Имена модулей `tools.*`, импортируемых этими файлами.

    Разбирается синтаксическое дерево, а не текст: импорт внутри функции или
    блока try тоже считается, как и формы `import tools.x`, `from tools import x`
    и `from tools.x import y`.
    """
    names: set[str] = set()
    for path in paths:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and not node.level:
                module = node.module or ""
                if module == "tools":
                    names.update(alias.name.split(".")[0] for alias in node.names
                                 if alias.name != "*")
                elif module.startswith("tools."):
                    names.add(module.split(".")[1])
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("tools."):
                        names.add(alias.name.split(".")[1])
    return {name for name in names if name}


class WindowsLayoutTests(unittest.TestCase):

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)
        self.source = self.root / "src"
        (self.source / "tools").mkdir(parents=True)
        (self.source / "windows_assets").mkdir()
        (self.source / "embedded_catalog").mkdir()
        (self.source / "embedded_catalog" / "catalog.json").write_bytes(b"{}")
        (self.source / "INSTRUCTION-RU.txt").write_text("инструкция", encoding="utf-8")
        (self.source / "carrier_app.py").write_text('APP_VERSION = "9.9.9"\n', encoding="utf-8")
        (self.source / "windows_assets" / "CarrierSelector.cmd").write_bytes(b"cmd")
        (self.source / "windows_assets" / "README.txt").write_bytes(b"readme")
        (self.source / "windows_assets" / "launcher.py").write_bytes(b"launcher")
        for name in package_release.APP_TOOLS:
            marker = f"# {name}\n".encode()
            (self.source / "tools" / name).write_bytes(marker)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        (self.runtime / "python.exe").write_bytes(b"python")

    def build(self, output: Path) -> Path:
        stdout = io.StringIO()
        with mock.patch.object(package_release, "ROOT", self.source), \
                contextlib.redirect_stdout(stdout):
            code = package_release.main([
                "windows", "--label", "Test x64", "--out", str(output),
                "--runtime", str(self.runtime),
            ])
        self.assertEqual(0, code, stdout.getvalue())
        return output / "CarrierSelector v.9.9.9 - Test x64"

    def test_windows_layout_ships_device_lock_with_identical_bytes(self):
        """Настоящее копирование: файл на месте и совпадает побайтно."""
        folder = self.build(self.root / "out")
        shipped = folder / "app" / "tools" / "device_lock.py"
        self.assertTrue(shipped.is_file(), "tools/device_lock.py отсутствует в раскладке")
        self.assertEqual(shipped.read_bytes(),
                         (self.source / "tools" / "device_lock.py").read_bytes())
        for name in package_release.APP_TOOLS:
            self.assertTrue((folder / "app" / "tools" / name).is_file(), name)

    def test_shipped_layout_covers_every_direct_tools_import(self):
        """Замыкание: каждый `tools.X` из поставки должен быть в раскладке."""
        folder = self.build(self.root / "out" / "closure")
        shipped = {path.name for path in (folder / "app" / "tools").iterdir()}
        sources = [ROOT / "carrier_app.py", *(ROOT / "tools").glob("*.py")]
        missing = {f"tools.{name}" for name in tools_imports(sources)
                   if f"{name}.py" not in shipped}
        self.assertEqual(set(), missing, f"в поставке нет модулей: {sorted(missing)}")

    def test_collector_sees_indented_and_multi_form_imports(self):
        """R58-P3-1: импорт внутри функции/`try` тоже обязан учитываться."""
        source = self.root / "sample.py"
        source.write_text(
            "from tools.alpha import one\n"
            "import tools.beta.gamma\n"
            "from tools import delta\n"
            "def late():\n"
            "    from tools.synthetic_missing_module import sentinel\n"
            "    return sentinel\n"
            "try:\n"
            "    import tools.epsilon\n"
            "except ImportError:\n"
            "    pass\n",
            encoding="utf-8",
        )
        self.assertEqual(
            {"alpha", "beta", "delta", "synthetic_missing_module", "epsilon"},
            tools_imports([source]),
        )

    def test_indented_missing_import_breaks_the_closure_test(self):
        """Тот же сборщик на копии реальных исходников ловит вложенный импорт."""
        sources = [ROOT / "carrier_app.py", *(ROOT / "tools").glob("*.py")]
        before = tools_imports(sources)
        self.assertIn("device_lock", before)
        copy = self.root / "carrier_copy.py"
        copy.write_text(Path(ROOT / "carrier_app.py").read_text(encoding="utf-8")
                        + "\ndef _late():\n"
                          "    from tools.synthetic_missing_module import sentinel\n"
                          "    return sentinel\n", encoding="utf-8")
        after = tools_imports([copy, *(ROOT / "tools").glob("*.py")])
        self.assertIn("synthetic_missing_module", after,
                      "вложенный импорт не попал в замыкание")

    def test_archive_contains_the_shipped_tool(self):
        folder = self.build(self.root / "out" / "zip")
        archive = next((self.root / "out" / "zip").glob("*.zip"))
        with zipfile.ZipFile(archive) as zipped:
            names = zipped.namelist()
        self.assertTrue(any(name.endswith("app/tools/device_lock.py") for name in names),
                        [name for name in names if "tools" in name])


if __name__ == "__main__":
    unittest.main()
