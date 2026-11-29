import contextlib
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

from tools import fetch_catalog, read_phone_carrier_state


class CatalogReplacementTests(unittest.TestCase):
    def test_crashes_after_each_rename_recover_on_next_run(self):
        class SimulatedCrash(BaseException):
            pass
        for point in (1, 2):
            with self.subTest(rename=point), tempfile.TemporaryDirectory() as temp:
                target = Path(temp) / "embedded_catalog"
                backup = target.with_name(target.name + ".backup")
                target.mkdir()
                (target / "catalog.json").write_text("old")
                real_replace = os.replace
                count = 0
                def replace(source, destination):
                    nonlocal count
                    real_replace(source, destination)
                    count += 1
                    if count == point:
                        raise SimulatedCrash()
                def extract(archive, root):
                    (root / "embedded_catalog").mkdir(parents=True)
                    (root / "embedded_catalog" / "catalog.json").write_text("new")
                with mock.patch.object(fetch_catalog, "TARGET", target), \
                        mock.patch.object(fetch_catalog, "download", return_value=fetch_catalog.CATALOG_SHA256), \
                        mock.patch.object(fetch_catalog, "safe_extract", side_effect=extract), \
                        mock.patch.object(fetch_catalog.os, "replace", side_effect=replace):
                    with self.assertRaises((SimulatedCrash, OSError)):
                        fetch_catalog.main(["--force"])
                self.assertTrue(backup.exists())
                self.assertEqual(self.run_recovery(target, "new"), 0)
                self.assertEqual((target / "catalog.json").read_text(), "old" if point == 1 else "new")
                self.assertFalse(backup.exists())

    def archive_download(self, content):
        # Метка времени внутри ZIP фиксирована: иначе контрольная сумма,
        # посчитанная для проверки, и сумма скачанного файла расходятся на
        # границе двухсекундного шага DOS и тест падает случайно.
        stamp = (2020, 1, 1, 0, 0, 0)

        def download(url, path):
            with zipfile.ZipFile(path, "w") as archive:
                info = zipfile.ZipInfo("embedded_catalog/catalog.json", date_time=stamp)
                archive.writestr(info, content)
            return hashlib.sha256(path.read_bytes()).hexdigest()
        return download

    def run_recovery(self, target, content, force=False):
        download = self.archive_download(content)
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "archive.zip"
            checksum = download("ignored", archive)
        with mock.patch.object(fetch_catalog, "TARGET", target), \
                mock.patch.object(fetch_catalog, "CATALOG_SHA256", checksum), \
                mock.patch.object(fetch_catalog, "download", side_effect=download):
            return fetch_catalog.main(["--force"] if force else [])

    def test_crash_after_install_recovers_verified_target_and_allows_force(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "embedded_catalog"
            backup = target.with_name(target.name + ".backup")
            target.mkdir()
            backup.mkdir()
            (target / "catalog.json").write_text("new")
            (backup / "catalog.json").write_text("old")
            self.assertEqual(self.run_recovery(target, "new"), 0)
            self.assertFalse(backup.exists())
            self.assertEqual((target / "catalog.json").read_text(), "new")
            self.assertEqual(self.run_recovery(target, "new", force=True), 0)
            self.assertFalse(backup.exists())

    def test_invalid_target_is_quarantined_and_backup_restored(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "embedded_catalog"
            backup = target.with_name(target.name + ".backup")
            target.mkdir()
            backup.mkdir()
            (target / "catalog.json").write_text("damaged")
            (backup / "catalog.json").write_text("old")
            self.assertEqual(self.run_recovery(target, "new"), 0)
            self.assertEqual((target / "catalog.json").read_text(), "old")
            quarantine = list(Path(temp).glob("embedded_catalog.incomplete-*"))
            self.assertEqual(len(quarantine), 1)
            self.assertEqual((quarantine[0] / "catalog.json").read_text(), "damaged")

    def test_rollback_failure_keeps_both_copies(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "embedded_catalog"
            backup = target.with_name(target.name + ".backup")
            target.mkdir()
            backup.mkdir()
            (target / "catalog.json").write_text("damaged")
            (backup / "catalog.json").write_text("old")
            real_replace = os.replace
            def replace(source, destination):
                if Path(source) == backup:
                    raise OSError("injected rollback failure")
                return real_replace(source, destination)
            with mock.patch.object(fetch_catalog.os, "replace", side_effect=replace):
                with self.assertRaises(OSError):
                    self.run_recovery(target, "new")
            self.assertEqual((target / "catalog.json").read_text(), "damaged")
            self.assertEqual((backup / "catalog.json").read_text(), "old")

    def test_double_rollback_failure_preserves_backup_and_quarantine(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "embedded_catalog"
            backup = target.with_name(target.name + ".backup")
            target.mkdir()
            backup.mkdir()
            (target / "catalog.json").write_text("damaged")
            (backup / "catalog.json").write_text("old")
            real_replace = os.replace
            def replace(source, destination):
                if Path(destination) == target:
                    raise OSError("injected recovery failure")
                return real_replace(source, destination)
            with mock.patch.object(fetch_catalog.os, "replace", side_effect=replace):
                with self.assertRaises(OSError):
                    self.run_recovery(target, "new")
            self.assertEqual((backup / "catalog.json").read_text(), "old")
            quarantine = list(Path(temp).glob("embedded_catalog.incomplete-*"))
            self.assertEqual((quarantine[0] / "catalog.json").read_text(), "damaged")

    def test_download_failure_preserves_both_existing_copies(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "embedded_catalog"
            backup = target.with_name(target.name + ".backup")
            target.mkdir()
            backup.mkdir()
            (target / "catalog.json").write_text("new")
            (backup / "catalog.json").write_text("old")
            with mock.patch.object(fetch_catalog, "TARGET", target), \
                    mock.patch.object(fetch_catalog, "download", side_effect=OSError("offline")):
                with self.assertRaises(OSError):
                    fetch_catalog.main([])
            self.assertEqual((target / "catalog.json").read_text(), "new")
            self.assertEqual((backup / "catalog.json").read_text(), "old")

    def test_backup_cleanup_failure_can_be_retried(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "embedded_catalog"
            backup = target.with_name(target.name + ".backup")
            target.mkdir()
            backup.mkdir()
            (target / "catalog.json").write_text("new")
            (backup / "catalog.json").write_text("old")
            real_rmtree = fetch_catalog.shutil.rmtree
            def rmtree(path, *args, **kwargs):
                if Path(path) == backup:
                    raise OSError("injected cleanup failure")
                return real_rmtree(path, *args, **kwargs)
            with mock.patch.object(fetch_catalog.shutil, "rmtree", side_effect=rmtree):
                with self.assertRaises(OSError):
                    self.run_recovery(target, "new")
            self.assertTrue(backup.exists())
            self.assertEqual(self.run_recovery(target, "new"), 0)
            self.assertFalse(backup.exists())

    def test_successful_replacement_installs_new_catalog(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "embedded_catalog"
            target.mkdir()
            (target / "catalog.json").write_text("old")
            def extract(archive, root):
                (root / "embedded_catalog").mkdir(parents=True)
                (root / "embedded_catalog" / "catalog.json").write_text("new")
            with mock.patch.object(fetch_catalog, "TARGET", target), \
                    mock.patch.object(fetch_catalog, "download", return_value=fetch_catalog.CATALOG_SHA256), \
                    mock.patch.object(fetch_catalog, "safe_extract", side_effect=extract):
                self.assertEqual(fetch_catalog.main(["--force"]), 0)
            self.assertEqual((target / "catalog.json").read_text(), "new")
            self.assertFalse(target.with_name(target.name + ".backup").exists())

    def test_failed_replacement_restores_existing_catalog(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "embedded_catalog"
            target.mkdir()
            (target / "catalog.json").write_text("old")
            real_replace = os.replace
            def replace(source, destination):
                if Path(source).parent.name == "extract":
                    raise OSError("injected replacement failure")
                return real_replace(source, destination)
            def extract(archive, root):
                (root / "embedded_catalog").mkdir(parents=True)
                (root / "embedded_catalog" / "catalog.json").write_text("new")
            with mock.patch.object(fetch_catalog, "TARGET", target), \
                    mock.patch.object(fetch_catalog, "download", return_value=fetch_catalog.CATALOG_SHA256), \
                    mock.patch.object(fetch_catalog, "safe_extract", side_effect=extract), \
                    mock.patch.object(fetch_catalog.os, "replace", side_effect=replace):
                with self.assertRaises(OSError):
                    fetch_catalog.main(["--force"])
            self.assertEqual((target / "catalog.json").read_text(), "old")

    def test_interrupted_replacement_recovers_backup_before_skip(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "embedded_catalog"
            backup = target.with_name(target.name + ".backup")
            backup.mkdir()
            (backup / "catalog.json").write_text("old")
            with mock.patch.object(fetch_catalog, "TARGET", target), \
                    mock.patch.object(fetch_catalog, "download") as download:
                self.assertEqual(fetch_catalog.main([]), 0)
                download.assert_not_called()
            self.assertEqual((target / "catalog.json").read_text(), "old")


class LauncherTests(unittest.TestCase):
    def load_launcher(self, name: str):
        script = Path(__file__).resolve().parents[1] / "python_assets" / "start.py"
        spec = importlib.util.spec_from_file_location(name, script)
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        return launcher

    def test_present_catalog_allows_launcher_to_run(self):
        launcher = self.load_launcher("launcher_present")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "embedded_catalog").mkdir()
            (root / "embedded_catalog" / "catalog.json").write_text("{}")
            with mock.patch.object(launcher, "HERE", root), \
                    mock.patch.object(launcher, "MIN_PYTHON", (3, 0)), \
                    mock.patch.object(launcher, "dependencies_ready", return_value=True), \
                    mock.patch.object(launcher, "run_app", return_value=0) as run:
                self.assertEqual(launcher.main(), 0)
                run.assert_called_once()

    def test_missing_catalog_stops_before_dependencies_or_app(self):
        launcher = self.load_launcher("launcher_under_test")
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(launcher, "HERE", Path(temp)), \
                mock.patch.object(launcher, "MIN_PYTHON", (3, 0)), \
                mock.patch.object(launcher, "dependencies_ready") as dependencies, \
                mock.patch.object(launcher, "run_app") as run, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(launcher.main(), 1)
            dependencies.assert_not_called()
            run.assert_not_called()

    def test_unsupported_python_stops_with_code_2(self):
        """The interpreter gate runs before everything else and touches nothing."""
        launcher = self.load_launcher("launcher_old_python")
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(launcher, "HERE", Path(temp)), \
                mock.patch.object(launcher, "MIN_PYTHON", (99, 0)), \
                mock.patch.object(launcher, "dependencies_ready") as dependencies, \
                mock.patch.object(launcher, "run_app") as run, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(launcher.main(), 2)
            self.assertIn("Установите свежий Python", out.getvalue())
            dependencies.assert_not_called()
            run.assert_not_called()


@unittest.skipIf(os.name == "nt", "POSIX mode bits do not establish a Windows ACL")
class PrivateExportTests(unittest.TestCase):
    def test_creation_race_does_not_overwrite_existing_file(self):
        state = {"product": "test", "version": "test", "build": "test",
                 "bundle_identifier": "test", "bundle_version": "test",
                 "imsi": "", "iccid": "", "gid1": ""}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            path.write_text("keep")
            original_exists = Path.exists
            def exists(candidate):
                return False if candidate == path else original_exists(candidate)
            with mock.patch.object(sys, "argv", ["reader", "--output", str(path)]), \
                    mock.patch.object(read_phone_carrier_state, "read_state", mock.AsyncMock(return_value=state)), \
                    mock.patch.object(Path, "exists", exists), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(read_phone_carrier_state.main(), 2)
            self.assertEqual(path.read_text(), "keep")

    def test_export_is_private_at_creation_and_refuses_existing_file(self):
        state = {"product": "test", "version": "test", "build": "test",
                 "bundle_identifier": "test", "bundle_version": "test",
                 "imsi": "", "iccid": "", "gid1": ""}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "state.json"
            actual_open = os.open
            def checked_open(name, flags, mode=0o777):
                fd = actual_open(name, flags, mode)
                self.assertEqual(stat.S_IMODE(os.fstat(fd).st_mode) & 0o077, 0)
                self.assertTrue(flags & os.O_EXCL)
                return fd
            with mock.patch.object(sys, "argv", ["reader", "--output", str(path)]), \
                    mock.patch.object(read_phone_carrier_state, "read_state", mock.AsyncMock(return_value=state)), \
                    mock.patch.object(read_phone_carrier_state.os, "open", side_effect=checked_open), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(read_phone_carrier_state.main(), 0)
                original = path.read_bytes()
                self.assertEqual(read_phone_carrier_state.main(), 2)
                self.assertEqual(path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
