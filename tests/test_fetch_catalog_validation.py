"""Q-SEC-05 (CS-D-024): один валидатор членов архива каталога.

Дубликаты, ссылки, выход за папку и отсутствие `catalog.json` отклоняются
одинаково и до извлечения, и при восстановлении.
"""

import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from tools import fetch_catalog


class CatalogArchiveValidationTests(unittest.TestCase):

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)

    def archive(self, entries, name="catalog.zip"):
        path = self.root / name
        with zipfile.ZipFile(path, "w") as zipped:
            for entry in entries:
                if isinstance(entry, tuple):
                    member, data = entry
                else:
                    member, data = entry, b"data"
                zipped.writestr(member, data)
        return path

    def test_valid_archive_extracts(self):
        path = self.archive([("embedded_catalog/catalog.json", b"{}"),
                             ("embedded_catalog/Test.bundle/carrier.plist", b"plist")])
        destination = self.root / "out"
        fetch_catalog.safe_extract(path, destination)
        self.assertEqual((destination / "embedded_catalog" / "catalog.json").read_bytes(), b"{}")

    def test_duplicate_member_is_refused_before_extraction(self):
        """Сценарий: два catalog.json в одном архиве."""
        path = self.archive([("embedded_catalog/catalog.json", b"{}"),
                             ("embedded_catalog/catalog.json", b"{}"),
                             ("embedded_catalog/Test.bundle/carrier.plist", b"plist")])
        destination = self.root / "out"
        with self.assertRaises(SystemExit) as caught:
            fetch_catalog.safe_extract(path, destination)
        self.assertIn("duplicate entry", str(caught.exception))
        self.assertFalse(destination.exists(), "ничего не извлечено")

    def test_symlink_member_is_refused(self):
        path = self.root / "catalog.zip"
        with zipfile.ZipFile(path, "w") as zipped:
            zipped.writestr("embedded_catalog/catalog.json", b"{}")
            info = zipfile.ZipInfo("embedded_catalog/link.plist")
            info.external_attr = (0o120777 << 16)
            zipped.writestr(info, b"/etc/passwd")
        with self.assertRaises(SystemExit) as caught:
            fetch_catalog.safe_extract(path, self.root / "out")
        self.assertIn("symbolic link", str(caught.exception))

    def test_paths_outside_the_catalog_are_refused(self):
        for member in ("../escape.json", "/absolute.json", "other/catalog.json"):
            with self.subTest(member=member):
                path = self.archive([("embedded_catalog/catalog.json", b"{}"), (member, b"x")])
                with self.assertRaises(SystemExit):
                    fetch_catalog.safe_extract(path, self.root / f"out-{abs(hash(member))}")

    def test_missing_catalog_json_is_refused(self):
        path = self.archive([("embedded_catalog/Test.bundle/carrier.plist", b"plist")])
        with self.assertRaises(SystemExit) as caught:
            fetch_catalog.safe_extract(path, self.root / "out")
        self.assertIn("no catalog.json", str(caught.exception))

    def test_alias_spellings_of_one_destination_are_refused(self):
        """R57-1: `./x` и `a//x` пишут туда же, куда `a/x` — второй молча затирал первый."""
        payloads = {
            "./": "embedded_catalog/./catalog.json",
            "//": "embedded_catalog//catalog.json",
            "./ payload": "embedded_catalog/./Test.bundle/carrier.plist",
            "// payload": "embedded_catalog//Test.bundle/carrier.plist",
        }
        for name, alias in payloads.items():
            with self.subTest(alias=name):
                path = self.archive([("embedded_catalog/catalog.json", b'{"first":1}'),
                                     ("embedded_catalog/Test.bundle/carrier.plist", b"first"),
                                     (alias, b'{"second":2}')])
                destination = self.root / f"out-{name.strip('/. ').replace(' ', '-') or 'root'}"
                with self.assertRaises(SystemExit) as caught:
                    fetch_catalog.safe_extract(path, destination)
                self.assertIn("non-canonical entry name", str(caught.exception))
                self.assertFalse(destination.exists(), "ничего не извлечено")

    def test_alias_spelling_is_rejected_by_the_recovery_path_too(self):
        for alias in ("embedded_catalog/./catalog.json", "embedded_catalog//catalog.json"):
            with self.subTest(alias=alias):
                path = self.archive([("embedded_catalog/catalog.json", b'{"first":1}'),
                                     (alias, b'{"second":2}')])
                target = self.root / "embedded_catalog"
                target.mkdir(exist_ok=True)
                (target / "catalog.json").write_bytes(b'{"first":1}')
                with self.assertRaises(ValueError) as caught:
                    fetch_catalog.matches_archive(target, path)
                self.assertIn("non-canonical entry name", str(caught.exception))

    def test_directory_entries_follow_the_same_rule(self):
        path = self.root / "catalog.zip"
        with zipfile.ZipFile(path, "w") as zipped:
            zipped.writestr("embedded_catalog/catalog.json", b"{}")
            zipped.writestr(zipfile.ZipInfo("embedded_catalog/./Test.bundle/"), b"")
        with self.assertRaises(SystemExit) as caught:
            fetch_catalog.safe_extract(path, self.root / "out")
        self.assertIn("non-canonical entry name", str(caught.exception))

    def test_recovery_path_applies_the_same_rules(self):
        """Дубликат отклоняется и восстановлением, а не только свежей загрузкой."""
        path = self.archive([("embedded_catalog/catalog.json", b"{}"),
                             ("embedded_catalog/catalog.json", b"")])
        target = self.root / "embedded_catalog"
        target.mkdir()
        with self.assertRaises(ValueError) as caught:
            fetch_catalog.matches_archive(target, path)
        self.assertIn("duplicate entry", str(caught.exception))

    def test_matching_catalog_is_accepted(self):
        target = self.root / "embedded_catalog"
        (target / "Test.bundle").mkdir(parents=True)
        (target / "catalog.json").write_bytes(b"{}")
        (target / "Test.bundle" / "carrier.plist").write_bytes(b"plist")
        path = self.archive([("embedded_catalog/catalog.json", b"{}"),
                             ("embedded_catalog/Test.bundle/carrier.plist", b"plist")])
        self.assertTrue(fetch_catalog.matches_archive(target, path))


if __name__ == "__main__":
    unittest.main()
