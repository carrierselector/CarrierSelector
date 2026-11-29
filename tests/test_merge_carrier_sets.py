"""Q-SEC-01 (CS-D-020): донор проверяется ДО любой ветки копирования.

Реальная проверка подписи Apple требует ключей, поэтому здесь подменяется только
`verify_apple_signatures`, а файловая логика и `read_bundle` — настоящие.
"""

import contextlib
import io
import json
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import merge_carrier_sets
from tools.build_selector_ipcc import BuildError


class DonorSignatureTests(unittest.TestCase):

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)

    def bundle(self, root: Path, group: str, carrier: bytes = b"payload") -> Path:
        """Настоящая структура, которую `read_bundle` примет после слияния."""
        directory = root / group / "Test.bundle"
        directory.mkdir(parents=True)
        (directory / "Info.plist").write_bytes(plistlib.dumps(
            {"CFBundleIdentifier": "com.apple.Test", "CFBundleVersion": "73.0"}))
        (directory / "carrier.plist").write_bytes(carrier)
        (directory / "signatures").mkdir()
        (directory / "signatures" / "common.plist").write_bytes(b"signature")
        return directory

    def run_merge(self, sources, invalid=()):
        """invalid — метки доноров, для которых проверка подписи падает."""
        output = self.root / "out"

        def verify(files):
            if files.get("carrier.plist", b"").startswith(b"BAD:"):
                # Настоящий BuildError из build_selector_ipcc, а не AttributeError
                # на несуществующем атрибуте модуля.
                raise BuildError("invalid signature")
            return {}

        # main() принимает sys.argv: argv[0] — имя программы, argv[1] — выход.
        argv = ["merge", str(output)] + [f"{label}={path}" for label, path in sources]
        stdout = io.StringIO()
        with mock.patch.object(merge_carrier_sets, "verify_apple_signatures", side_effect=verify), \
                contextlib.redirect_stdout(stdout):
            code = merge_carrier_sets.main(argv)
        report = json.loads((output / "merge-report.json").read_text(encoding="utf-8"))
        return code, report, output, stdout.getvalue()

    def test_invalid_donor_is_refused_before_any_copy(self):
        """Сценарий: два донора с разной общей частью, один без подписи."""
        first = self.bundle(self.root / "a", "set-a", b"payload-a")
        second = self.bundle(self.root / "b", "set-b", b"BAD:payload-b")
        code, report, output, out = self.run_merge(
            [("A", first.parent), ("B", second.parent)])
        self.assertEqual(code, 1, out)
        self.assertTrue(report["failed"], "невалидный донор отмечен в отчёте")
        self.assertIn("B", report["failed"][0])
        self.assertIn("invalid signature", report["failed"][0],
                      "в отчёт попала настоящая причина, а не AttributeError")
        self.assertEqual(list(output.glob("only-*")), [],
                         "невалидный донор не копируется даже как вариант конфликта")
        self.assertEqual(report["conflicts"], [], "конфликт с невалидным донором не создаётся")
        # Валидный донор обработан как обычно и проверен после слияния.
        self.assertTrue((output / "merged" / "Test.bundle" / "carrier.plist").is_file())
        self.assertEqual(report["single"], 1)

    def test_no_donor_of_a_group_survives_when_all_are_invalid(self):
        first = self.bundle(self.root / "a", "set-a", b"BAD:payload-a")
        second = self.bundle(self.root / "b", "set-b", b"BAD:payload-b")
        code, report, output, out = self.run_merge(
            [("A", first.parent), ("B", second.parent)])
        self.assertEqual(code, 1, out)
        self.assertEqual(len(report["failed"]), 2)
        self.assertEqual(list(output.glob("only-*")), [])
        self.assertEqual(list(output.glob("merged")), [], "ничего не собрано из непроверенных доноров")
        self.assertEqual(report["merged"], 0)
        self.assertEqual(report["single"], 0)

    def test_valid_donors_still_merge(self):
        first = self.bundle(self.root / "a", "set-a")
        second = self.bundle(self.root / "b", "set-b")
        code, report, output, out = self.run_merge(
            [("A", first.parent), ("B", second.parent)])
        self.assertEqual(code, 0, out)
        self.assertEqual(report["merged"], 1)
        self.assertEqual(report["failed"], [])
        self.assertTrue((output / "merged" / "Test.bundle" / "carrier.plist").is_file())

    def test_conflict_keeps_only_verified_variants(self):
        first = self.bundle(self.root / "a", "set-a", b"payload-a")
        second = self.bundle(self.root / "b", "set-b", b"payload-b")
        code, report, output, out = self.run_merge(
            [("A", first.parent), ("B", second.parent)])
        self.assertEqual(code, 0, out)
        self.assertEqual(len(report["conflicts"]), 1, report["conflicts"])
        self.assertTrue((output / "only-A" / "Test.bundle" / "carrier.plist").is_file())
        self.assertTrue((output / "only-B" / "Test.bundle" / "carrier.plist").is_file())
        self.assertEqual(report["failed"], [])

    def test_overflow_copies_come_from_the_verified_snapshot(self):
        """Q-SEC-03: копия варианта пишется из проверенных байтов, не из дерева."""
        first = self.bundle(self.root / "a", "set-a", b"payload-a")
        second = self.bundle(self.root / "b", "set-b", b"payload-b")
        real_verify = merge_carrier_sets.verify_apple_signatures
        verified_trees = {"count": 0}

        def verify(files):
            verified_trees["count"] += 1
            return real_verify(files) if callable(real_verify) else {}

        # После проверки портим донора на диске: копия обязана остаться прежней.
        def verify_then_damage(files):
            if files.get("carrier.plist") == b"payload-b":
                (second / "carrier.plist").write_bytes(b"damaged-after-check")
            return {}

        output = self.root / "out"
        argv = ["merge", str(output), f"A={first.parent}", f"B={second.parent}"]
        with mock.patch.object(merge_carrier_sets, "verify_apple_signatures",
                               side_effect=verify_then_damage), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(merge_carrier_sets.main(argv), 0)
        self.assertEqual((output / "only-B" / "Test.bundle" / "carrier.plist").read_bytes(),
                         b"payload-b",
                         "записан проверенный снимок, а не изменённое после проверки дерево")
        self.assertEqual((output / "only-A" / "Test.bundle" / "carrier.plist").read_bytes(),
                         b"payload-a")

    def test_donor_with_symlink_is_refused(self):
        first = self.bundle(self.root / "a", "set-a")
        second = self.bundle(self.root / "b", "set-b")
        outside = self.root / "outside.txt"
        outside.write_bytes(b"external")
        (second / "extra.plist").symlink_to(outside)
        code, report, output, out = self.run_merge(
            [("A", first.parent), ("B", second.parent)])
        self.assertEqual(code, 1, out)
        self.assertIn("symbolic links are not accepted", report["failed"][0])
        self.assertEqual(list(output.glob("only-*")), [])
        self.assertEqual(report["conflicts"], [])

    def test_path_like_label_is_refused_before_any_output(self):
        """Q-SEC-04 в merge: метка не может создать каталог вне --out."""
        first = self.bundle(self.root / "a", "set-a", b"payload-a")
        second = self.bundle(self.root / "b", "set-b", b"payload-b")
        sentinel = self.root / "sentinel.txt"
        sentinel.write_bytes(b"outside must stay untouched")
        output = self.root / "out"
        for label in ("bad/../../escape", "..", ".", "/absolute", "a\\b", "", "~home"):
            with self.subTest(label=label):
                argv = ["merge", str(output), f"{label}={first.parent}", f"B={second.parent}"]
                with mock.patch.object(merge_carrier_sets, "verify_apple_signatures",
                                       side_effect=lambda files: {}), \
                        contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        merge_carrier_sets.main(argv)
                self.assertFalse(output.exists(), "каталог вывода не создан при отказе")
        self.assertFalse((self.root / "escape").exists(), "каталог вне --out не появился")
        self.assertEqual(sentinel.read_bytes(), b"outside must stay untouched")

    def test_overflow_destination_is_confined_to_the_output(self):
        """Защита в глубину: даже при странной метке путь остаётся внутри."""
        output = self.root / "out"
        output.mkdir()
        with self.assertRaises(SystemExit):
            merge_carrier_sets.inside(output, self.root / "outside")

    def test_root_symlink_donor_is_reported_not_silently_skipped(self):
        """Ссылка-корень отклоняется для любого типа цели (R55-1)."""
        real = self.bundle(self.root / "a", "set-a")
        regular = self.root / "regular.bundle"
        regular.write_bytes(b"not a bundle")
        cases = {
            "directory": lambda path: path.symlink_to(real),
            "regular file": lambda path: path.symlink_to(regular),
            "dangling": lambda path: path.symlink_to(self.root / "missing-target"),
        }
        for kind, make_link in cases.items():
            with self.subTest(target=kind):
                source = self.root / f"src-{kind.replace(' ', '-')}"
                source.mkdir()
                make_link(source / "Test.bundle")
                output = self.root / f"out-{kind.replace(' ', '-')}"
                stdout = io.StringIO()
                with mock.patch.object(merge_carrier_sets, "verify_apple_signatures",
                                       side_effect=lambda files: {}), \
                        contextlib.redirect_stdout(stdout):
                    code = merge_carrier_sets.main(["merge", str(output), f"A={source}"])
                self.assertEqual(code, 1, stdout.getvalue())
                report = json.loads((output / "merge-report.json").read_text(encoding="utf-8"))
                self.assertTrue(report["failed"], "ссылка-донор отмечена в отчёте")
                self.assertIn("symbolic link", report["failed"][0])
                self.assertEqual(report["merged"], 0)
                self.assertEqual(report["single"], 0)
                self.assertEqual(list(output.glob("only-*")), [], "донор не скопирован")

    def test_ordinary_non_bundle_entries_keep_their_handling(self):
        """Обычные файлы и папки без *.bundle по-прежнему не мешают."""
        first = self.bundle(self.root / "a", "set-a")
        source = first.parent
        (source / "notes.txt").write_bytes(b"readme")
        (source / "Other").mkdir()
        output = self.root / "out"
        with mock.patch.object(merge_carrier_sets, "verify_apple_signatures",
                               side_effect=lambda files: {}), \
                contextlib.redirect_stdout(io.StringIO()):
            code = merge_carrier_sets.main(["merge", str(output), f"A={source}"])
        self.assertEqual(code, 0)
        report = json.loads((output / "merge-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["failed"], [])
        self.assertEqual(report["single"], 1)

    def test_every_donor_and_the_result_are_verified(self):
        """Проверка вызывается для доноров И для собранного пакета."""
        first = self.bundle(self.root / "a", "set-a")
        second = self.bundle(self.root / "b", "set-b")
        seen = []

        def verify(files):
            seen.append(sorted(files))
            return {}

        output = self.root / "out"
        argv = ["merge", str(output), f"A={first.parent}", f"B={second.parent}"]
        with mock.patch.object(merge_carrier_sets, "verify_apple_signatures", side_effect=verify), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(merge_carrier_sets.main(argv), 0)
        # Два донора + собранный пакет.
        self.assertGreaterEqual(len(seen), 3, seen)


if __name__ == "__main__":
    unittest.main()
