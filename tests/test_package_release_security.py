"""Q-SEC-03/04 (CS-D-022/023): копирование релиза и метка вывода.

Симлинки во входе выпуска запрещены до создания каталога назначения, а метка
выпуска не может вывести папку за каталог назначения.
"""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from tools import package_release


class ReleaseCopyTests(unittest.TestCase):
    """Q-SEC-03: copytree не тянет байты из-за пределов проверенного дерева."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)

    def test_external_symlink_is_refused_before_the_output_exists(self):
        source = self.root / "source"
        (source / "inner").mkdir(parents=True)
        (source / "inner" / "file.txt").write_bytes(b"data")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_bytes(b"secret")
        (source / "linked").symlink_to(outside)
        destination = self.root / "destination"
        with self.assertRaises(SystemExit) as caught:
            package_release.copytree(source, destination)
        self.assertIn("символическая ссылка", str(caught.exception))
        self.assertFalse(destination.exists(), "отказ не оставляет частичный вывод")
        self.assertFalse((self.root / "secret-copy.txt").exists())

    def test_internal_symlink_is_refused_too(self):
        source = self.root / "source"
        source.mkdir()
        (source / "real.txt").write_bytes(b"data")
        (source / "alias.txt").symlink_to(source / "real.txt")
        with self.assertRaises(SystemExit):
            package_release.copytree(source, self.root / "destination")

    def test_symlinked_root_is_refused(self):
        real = self.root / "real"
        real.mkdir()
        (real / "file.txt").write_bytes(b"data")
        link = self.root / "link"
        link.symlink_to(real)
        with self.assertRaises(SystemExit):
            package_release.copytree(link, self.root / "destination")

    def test_plain_tree_still_copies(self):
        source = self.root / "source"
        (source / "nested").mkdir(parents=True)
        (source / "nested" / "file.txt").write_bytes(b"data")
        (source / "__pycache__").mkdir()
        (source / "__pycache__" / "junk.pyc").write_bytes(b"junk")
        destination = self.root / "destination"
        package_release.copytree(source, destination)
        self.assertEqual((destination / "nested" / "file.txt").read_bytes(), b"data")
        self.assertFalse((destination / "__pycache__").exists(), "служебный мусор не копируется")


class ReleaseFileCopyTests(unittest.TestCase):
    """Q-SEC-03: отдельный файл релиза тоже не может быть ссылкой."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)

    def test_external_file_link_is_refused_before_the_destination_exists(self):
        secret = self.root / "secret.bin"
        secret.write_bytes(b"external bytes")
        link = self.root / "CarrierSelector"
        link.symlink_to(secret)
        destination = self.root / "out" / "folder" / "CarrierSelector"
        with self.assertRaises(SystemExit) as caught:
            package_release.copy(link, destination, executable=True)
        self.assertIn("символической ссылкой", str(caught.exception))
        self.assertFalse(destination.parent.exists(), "каталог не создан при отказе")

    def test_internal_file_link_is_refused(self):
        real = self.root / "real.txt"
        real.write_bytes(b"data")
        link = self.root / "README.txt"
        link.symlink_to(real)
        with self.assertRaises(SystemExit):
            package_release.copy(link, self.root / "out" / "README.txt")
        self.assertFalse((self.root / "out").exists())

    def test_normal_file_copies(self):
        real = self.root / "real.txt"
        real.write_bytes(b"data")
        destination = self.root / "out" / "README.txt"
        package_release.copy(real, destination)
        self.assertEqual(destination.read_bytes(), b"data")


class ReleaseLabelTests(unittest.TestCase):
    """Q-SEC-04: метка выпуска — одно имя, папка остаётся внутри --out."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)
        self.out = self.root / "out"
        self.out.mkdir()

    def test_path_like_labels_are_refused(self):
        for label in ("../escape", "..", ".", "sub/dir", "sub\\\\dir", "/absolute",
                      "~home", ".hidden", "", "   "):
            with self.subTest(label=label):
                with self.assertRaises(SystemExit):
                    package_release.release_folder(self.out, "6.5.2", label)

    def test_normal_label_stays_inside_the_output(self):
        folder = package_release.release_folder(self.out, "6.5.2", "macOS Apple Silicon")
        self.assertEqual(folder.parent, self.out.resolve())
        self.assertEqual(folder.name, "CarrierSelector v.6.5.2 - macOS Apple Silicon")

    def test_bad_label_stops_the_run_before_any_directory_is_created(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            package_release.main(["windows", "--label", "../escape", "--out", str(self.out)])
        self.assertEqual(list(self.out.iterdir()), [], "ничего не создано")
        self.assertFalse((self.root / "escape").exists(), "каталог вне --out не появился")


if __name__ == "__main__":
    unittest.main()
