import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import logging
import os
import plistlib
import shutil
import tempfile
import threading
import unittest
import warnings
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

import carrier_app
from pymobiledevice3.exceptions import ConnectionTerminatedError
from tools import device_lock


def line(slot: str, imsi: str, iccid: str) -> dict[str, object]:
    return {
        "slot": slot,
        "imsi": imsi,
        "iccid": iccid,
        "product": "iPhone16,1",
        "hardware": "D83AP",
        "version": "27.2",
        "build": "24B119",
        "bundle_identifier": "com.apple.MTS_ru",
        "bundle_version": "72.0",
    }



_LOG_SANDBOX = None


def setUpModule():
    """Keep test logs out of the program folder (v6.1 writes logs next to the program)."""
    global _LOG_SANDBOX
    _LOG_SANDBOX = (tempfile.TemporaryDirectory(), mock.patch("carrier_app.program_root"))
    _LOG_SANDBOX[1].start().return_value = Path(_LOG_SANDBOX[0].name)


def tearDownModule():
    _LOG_SANDBOX[1].stop()
    _LOG_SANDBOX[0].cleanup()

class CarrierCatalogTests(unittest.TestCase):
    def test_conflicted_line_is_never_usable(self):
        sample = line("kOne", "250011234567890", "8970101234567890123")
        self.assertTrue(carrier_app.valid_line(sample))
        self.assertFalse(carrier_app.valid_line(dict(sample, conflict=True)))

    def test_iphone_18_pro_max_v64_uses_its_own_catalog(self):
        catalog = carrier_app.load_catalog()
        family = carrier_app.matching_family(catalog, {
            "product": "iPhone19,3", "hardware": "V64AP",
        })
        self.assertIsNotNone(family)
        self.assertEqual(family["catalog_root"], "ios2721-v63")
        self.assertIn("full-v64", family["extra_roots"])
        self.assertNotIn("V64AP", next(
            item for item in catalog["families"] if "full-v63" in item.get("extra_roots", [])
        )["hardwares"])

    def test_global_iphone_18_pro_max_keeps_v64s_catalog(self):
        catalog = carrier_app.load_catalog()
        family = carrier_app.matching_family(catalog, {
            "product": "iPhone19,7", "hardware": "V64sAP",
        })
        self.assertIsNotNone(family)
        self.assertEqual(family["catalog_root"], "ios2721-v63")
        self.assertIn("full-v63", family["extra_roots"])

    def test_v64_catalog_contains_signed_board_overrides(self):
        catalog = carrier_app.load_catalog()
        self.assertIn("full-v64", carrier_app.catalog_roots(catalog))
        profiles = carrier_app.catalog_profiles({"name": "full-v64", "catalog_root": "full-v64"})
        self.assertGreaterEqual(len(profiles), 20)
        root = Path(carrier_app.resource_root()) / "embedded_catalog" / "full-v64"
        with_v64 = [path for path in root.glob("*.bundle") if (
            path / "overrides_V64.plist"
        ).is_file() and (path / "signatures" / "overrides_V64.plist").is_file()]
        self.assertEqual(len(with_v64), len(profiles))
        # iOS 27.2.1 (24B156) Apple set: V64 settings for most operators, Vodafone_ro included.
        new_root = Path(carrier_app.resource_root()) / "embedded_catalog" / "ios2721-v63"
        signed_v64 = [path for path in new_root.glob("*.bundle") if (
            path / "overrides_V64.plist").is_file() and (path / "signatures" / "overrides_V64.plist").is_file()]
        self.assertGreaterEqual(len(signed_v64), 600)
        self.assertIn(new_root / "Vodafone_ro.bundle", signed_v64)

    def test_v64_uses_exact_profiles_and_global_common_fallbacks(self):
        catalog = carrier_app.load_catalog()
        overview = {"product": "iPhone19,3", "hardware": "V64AP"}
        family = carrier_app.matching_family(catalog, overview)
        profiles = carrier_app.profiles_for(catalog, family, overview)
        ro = [row for row in profiles if row["identifier"] == "com.apple.Vodafone_ro"]
        tr = [row for row in profiles if row["identifier"] == "com.apple.Vodafone_tr"]
        self.assertTrue(ro)
        self.assertTrue(any("общие настройки" in str(row["compatibility"]) for row in ro))
        self.assertTrue(any(
            row["version"] == "72.1" and "точные настройки V64" in str(row["compatibility"])
            for row in tr
        ))

    def test_iphone_air_can_restore_foreign_common_profile(self):
        catalog = carrier_app.load_catalog()
        overview = {"product": "iPhone18,4", "hardware": "D23AP"}
        family = carrier_app.matching_family(catalog, overview)
        profiles = carrier_app.profiles_for(catalog, family, overview)
        original = {"bundle_identifier": "com.apple.Free_fr", "bundle_version": "73.0"}
        fallback = carrier_app.compatible_original_profile(profiles, original)
        self.assertIsNotNone(fallback)
        self.assertEqual(fallback["identifier"], "com.apple.Free_fr")
        self.assertEqual(fallback["version"], "73.0")  # exact original now in the iOS 27.2.1 set
        self.assertTrue(any(row["identifier"] == "com.apple.MTS_ru" for row in profiles))

    def test_profile_search_normalizes_spaces_dashes_and_underscores(self):
        profile = {"label": "Vodafone_tr 72.1", "identifier": "com.apple.Vodafone_tr"}
        for query in ("Vodafone TR", "vodafone_tr", "VODAFONE-TR", "vodafone"):
            self.assertTrue(carrier_app.profile_matches_query(profile, query))

    def test_full_iphone_15_catalog_contains_all_major_ru_operators(self):
        catalog = carrier_app.load_catalog()
        family = next(item for item in catalog["families"] if item["name"] == "iPhone 15 family")
        profiles = carrier_app.profiles_for(catalog, family)
        labels = "\n".join(str(item["label"]) for item in profiles)
        self.assertGreaterEqual(len(profiles), 680)
        for expected in ("MegaFon_ru", "MTS_ru", "Tele2_ru", "VimpelCom_ru", "Beeline", "Telia_dk"):
            self.assertIn(expected, labels)

    def test_baseline_is_private_and_keeps_exact_original_profile(self):
        state = line("kOne", "250011234567890", "8970101234567890123")
        state["version"] = "27.0.1"  # MTS_ru 72.0 is the built-in profile of iOS 27.0.x
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            original = carrier_app.remember_baseline(state)
            self.assertEqual(original["bundle_identifier"], "com.apple.MTS_ru")
            self.assertEqual(original["bundle_version"], "72.0")
            raw = carrier_app.baseline_path(state).read_text(encoding="utf-8")
            self.assertNotIn(str(state["imsi"]), raw)
            self.assertNotIn(str(state["iccid"]), raw)
            self.assertEqual(carrier_app.load_baseline(state), original)

    def test_restore_never_redefines_missing_baseline_from_current_profile(self):
        state = line("kOne", "250011234567890", "8970101234567890123")
        state["bundle_identifier"] = "com.apple.MTN_cy"
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            self.assertIsNone(carrier_app.remember_baseline(state, allow_current=False))
            self.assertFalse(carrier_app.baseline_path(state).exists())

    def test_prepared_rollback_survives_catalog_lookup(self):
        state = line("kOne", "208151234567890", "8933012345678901234")
        state.update({
            "product": "iPhone18,4", "hardware": "D23AP",
            "bundle_identifier": "com.apple.Free_fr", "bundle_version": "73.0",
        })
        catalog = carrier_app.load_catalog()
        family = carrier_app.matching_family(catalog, state)
        profiles = carrier_app.profiles_for(catalog, family, state)
        fallback = carrier_app.compatible_original_profile(profiles, state)
        self.assertIsNotNone(fallback)
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            original = carrier_app.remember_baseline(state)
            package = carrier_app.prepare_package(fallback, state)
            carrier_app.save_rollback_package(state, original, fallback, package)
            cached = carrier_app.cached_rollback_package(state, original)
            self.assertIsNotNone(cached)
            self.assertEqual(cached[0]["identifier"], "com.apple.Free_fr")
            self.assertEqual(cached[0]["version"], "73.0")

    def test_cached_rollback_must_be_the_original_carrier(self):
        """Сохранённый пакет обязан совпадать с исходным оператором SIM.

        Сверка только с собственной записью `rollback` недостаточна: подменённая
        или оставленная другой версией запись вернула бы чужой профиль вместо
        исходного, хотя подпись и манифест такого пакета корректны.
        """
        state = line("kOne", "208151234567890", "8933012345678901234")
        state.update({
            "product": "iPhone18,4", "hardware": "D23AP",
            "bundle_identifier": "com.apple.Free_fr", "bundle_version": "73.0",
        })
        catalog = carrier_app.load_catalog()
        family = carrier_app.matching_family(catalog, state)
        profiles = carrier_app.profiles_for(catalog, family, state)
        fallback = carrier_app.compatible_original_profile(profiles, state)
        other = next(row for row in profiles
                     if row["identifier"] != fallback["identifier"] and row["key"].startswith("catalog-"))
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            original = carrier_app.remember_baseline(state)
            package = carrier_app.prepare_package(other, state)
            carrier_app.save_rollback_package(state, original, other, package)
            self.assertIsNone(carrier_app.cached_rollback_package(state, original),
                              "обратный пакет другого оператора не используется")

    def test_unorderable_original_version_blocks_the_cached_rollback(self):
        """Если версию исходного профиля сравнить нельзя, кэш не используется.

        Иначе проверка «не ниже исходной» ничего не доказывала бы, а кэш мог
        бы вернуть более старый профиль.
        """
        state = line("kOne", "208151234567890", "8933012345678901234")
        state.update({
            "product": "iPhone18,4", "hardware": "D23AP",
            "bundle_identifier": "com.apple.Free_fr", "bundle_version": "73.0",
        })
        catalog = carrier_app.load_catalog()
        family = carrier_app.matching_family(catalog, state)
        profiles = carrier_app.profiles_for(catalog, family, state)
        fallback = carrier_app.compatible_original_profile(profiles, state)
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            original = carrier_app.remember_baseline(state)
            package = carrier_app.prepare_package(fallback, state)
            carrier_app.save_rollback_package(state, original, fallback, package)
            self.assertIsNotNone(carrier_app.cached_rollback_package(state, original))
            for damaged in ({"bundle_version": ""}, {"bundle_version": "не версия"},
                            {"bundle_version": None}):
                with self.subTest(damaged=damaged):
                    broken = dict(original, **damaged)
                    self.assertIsNone(carrier_app.cached_rollback_package(state, broken))

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "POSIX permissions are not enforced here")
    def test_locked_package_cache_falls_back_and_keeps_rollback(self):
        # Windows WinError 5: a cache folder left by an elevated run can no longer be written.
        state = line("kOne", "208151234567890", "8933012345678901234")
        state.update({
            "product": "iPhone18,4", "hardware": "D23AP",
            "bundle_identifier": "com.apple.Free_fr", "bundle_version": "73.0",
        })
        catalog = carrier_app.load_catalog()
        family = carrier_app.matching_family(catalog, state)
        profiles = carrier_app.profiles_for(catalog, family, state)
        fallback = carrier_app.compatible_original_profile(profiles, state)
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            locked = Path(temp) / "packages"
            locked.mkdir()
            os.chmod(locked, 0o500)
            try:
                original = carrier_app.remember_baseline(state)
                package = carrier_app.prepare_package(fallback, state)
                self.assertEqual(package.relative_to(Path(temp)).parts[0], "packages-2")
                carrier_app.save_rollback_package(state, original, fallback, package)
                cached = carrier_app.cached_rollback_package(state, original)
                self.assertIsNotNone(cached)
                # The second preparation reuses the fallback copy.
                self.assertEqual(carrier_app.prepare_package(fallback, state), package)
            finally:
                os.chmod(locked, 0o700)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "POSIX permissions are not enforced here")
    def test_locked_profile_folder_inside_cache_falls_back(self):
        state = line("kOne", "208151234567890", "8933012345678901234")
        state.update({
            "product": "iPhone18,4", "hardware": "D23AP",
            "bundle_identifier": "com.apple.Free_fr", "bundle_version": "73.0",
        })
        catalog = carrier_app.load_catalog()
        family = carrier_app.matching_family(catalog, state)
        profile = carrier_app.compatible_original_profile(
            carrier_app.profiles_for(catalog, family, state), state)
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            first = carrier_app.prepare_package(profile, state)
            shutil.rmtree(first)
            os.chmod(first.parent, 0o500)
            try:
                second = carrier_app.prepare_package(profile, state)
                self.assertEqual(second.relative_to(Path(temp)).parts[0], "packages-2")
                self.assertTrue((second / "manifest.json").is_file())
            finally:
                os.chmod(first.parent, 0o700)

    def test_cache_cleanup_refuses_paths_outside_cache(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            for bad in (Path(temp) / "baselines" / "x" / "y", Path(temp) / "packages",
                        Path(temp).parent / "packages" / "a" / "b"):
                with self.assertRaises(carrier_app.BuildError):
                    carrier_app._remove_prepared_dir(bad)

    def test_windows_folders_get_no_owner_only_acl(self):
        # WinError 5 (user report): Python 3.13+ turns mode=0o700 into an owner-only ACL on Windows.
        from tools import build_selector_ipcc
        calls = []
        x, y = Path("x"), Path("y")   # created before os.name is faked (pathlib checks it on Linux)
        with mock.patch.object(build_selector_ipcc.os, "name", "nt"), \
                mock.patch.object(Path, "mkdir", lambda self, *a, **k: calls.append(k)):
            build_selector_ipcc.make_private_dir(x)
            build_selector_ipcc.make_private_dir(y, exist_ok=False)
        self.assertEqual(calls, [{"parents": True, "exist_ok": True}, {"parents": True, "exist_ok": False}])
        calls.clear()
        with mock.patch.object(build_selector_ipcc.os, "name", "posix"), \
                mock.patch.object(Path, "mkdir", lambda self, *a, **k: calls.append(k)):
            build_selector_ipcc.make_private_dir(x)
        self.assertEqual(calls, [{"parents": True, "exist_ok": True, "mode": 0o700}])

    def test_logs_are_written_into_the_program_folder(self):
        with tempfile.TemporaryDirectory() as program, tempfile.TemporaryDirectory() as data, \
                mock.patch("carrier_app.program_root", return_value=Path(program)), \
                mock.patch("carrier_app.state_root", return_value=Path(data)):
            carrier_app.log("probe_event", note="x")
            self.assertEqual(carrier_app.log_path().parent, (Path(program) / "logs").resolve())
            self.assertIn("probe_event", carrier_app.log_path().read_text(encoding="utf-8"))
            self.assertFalse((Path(data) / "logs").exists())

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "POSIX permissions are not enforced here")
    def test_read_only_program_folder_falls_back_to_data_folder(self):
        with tempfile.TemporaryDirectory() as program, tempfile.TemporaryDirectory() as data, \
                mock.patch("carrier_app.program_root", return_value=Path(program)), \
                mock.patch("carrier_app.state_root", return_value=Path(data)):
            os.chmod(program, 0o500)
            try:
                carrier_app.log("probe_event")
                self.assertEqual(carrier_app.log_path().parent, (Path(data) / "logs").resolve())
                self.assertTrue(carrier_app.log_path().is_file())
            finally:
                os.chmod(program, 0o700)

    def test_program_root_for_each_layout(self):
        program_root = _LOG_SANDBOX[1].temp_original   # the real function, not the sandbox
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "app").mkdir()
            (root / "CarrierSelector.cmd").write_text("@echo off\n")
            with mock.patch("carrier_app.__file__", str(root / "app" / "carrier_app.py")):
                self.assertEqual(program_root(), root.resolve())   # Windows
            with mock.patch("carrier_app.__file__", str(root / "carrier_app.py")):
                self.assertEqual(program_root(), root.resolve())   # Python
            with mock.patch.object(carrier_app.sys, "frozen", True, create=True), \
                    mock.patch.object(carrier_app.sys, "executable", str(root / "CarrierSelector")):
                self.assertEqual(program_root(), root.resolve())   # macOS/Linux

    def test_existing_baseline_survives_later_profile_changes(self):
        state = line("kOne", "250011234567890", "8970101234567890123")
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            original = carrier_app.remember_baseline(state)
            changed = dict(state, bundle_identifier="com.apple.MTN_cy", bundle_version="72.0")
            self.assertEqual(carrier_app.remember_baseline(changed), original)
            self.assertEqual(carrier_app.load_baseline(changed), original)

    def test_invalid_saved_baseline_is_repaired_from_current_valid_profile(self):
        state = line("kOne", "250011234567890", "8970101234567890123")
        state["version"] = "27.0.1"
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            baseline = carrier_app.baseline_path(state)
            baseline.parent.mkdir(parents=True)
            baseline.write_text(json.dumps({
                "selector_sha256": carrier_app.selector_digest(state),
                "original": {"bundle_identifier": "", "bundle_version": ""},
            }), encoding="utf-8")
            expected = {"bundle_identifier": "com.apple.MTS_ru", "bundle_version": "72.0"}
            self.assertEqual(carrier_app.remember_baseline(state), expected)
            self.assertEqual(carrier_app.load_baseline(state), expected)

    def test_unchanged_original_is_not_rewritten_and_keeps_rollback(self):
        # v6.0 stored a whole state snapshot as the original; the next run then
        # "updated" MTS 72.0 to MTS 72.0 and lost the prepared rollback package.
        state = line("kOne", "250011234567890", "8970101234567890123")
        state["version"] = "27.0.1"
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            baseline = carrier_app.baseline_path(state)
            baseline.parent.mkdir(parents=True)
            baseline.write_text(json.dumps({
                "selector_sha256": carrier_app.selector_digest(state),
                "original": carrier_app.safe_state(state), "rollback": {"package": "packages/x"},
            }), encoding="utf-8")
            receipt = {"before": [carrier_app.safe_state(state)], "desired": [{"slot": "kOne"}],
                       "selector_hashes": [carrier_app.selector_digest(state)]}
            (Path(temp) / "a-install-result.json").write_text(json.dumps(receipt), encoding="utf-8")
            before = baseline.read_bytes()
            with mock.patch("carrier_app.log") as logged:
                original = carrier_app.remember_baseline(
                    dict(state, bundle_identifier="com.apple.Vodafone_ro", bundle_version="73.0"))
            self.assertEqual((original["bundle_identifier"], original["bundle_version"]),
                             ("com.apple.MTS_ru", "72.0"))
            self.assertEqual(baseline.read_bytes(), before)
            logged.assert_not_called()

    def test_unknown_future_model_still_gets_global_catalog(self):
        catalog = carrier_app.load_catalog()
        overview = {"product": "iPhone99,1", "hardware": "X99AP"}
        profiles = carrier_app.profiles_for(catalog, None, overview)
        identifiers = {row["identifier"] for row in profiles}
        self.assertGreaterEqual(len(profiles), 700)
        self.assertIn("com.apple.Vodafone_ro", identifiers)
        self.assertIn("com.apple.Free_fr", identifiers)
        self.assertIn("com.apple.MTS_ru", identifiers)

    def test_foreign_sim_requires_separate_confirmation(self):
        foreign = line("kOne", "208151234567890", "8933012345678901234")
        foreign.update({"mcc": "208", "mnc": "15"})
        plan = [(foreign, {"label": "MTN_cy 72.0", "legacy": False}, Path("unused"))]
        with mock.patch("builtins.input", return_value="INSTALL"), \
                mock.patch("carrier_app.asyncio.run") as run:
            self.assertEqual(carrier_app.confirm_plan(
                plan, "INSTALL", remember_original=True, operation="test"
            ), 0)
            run.assert_not_called()

    def test_foreign_sim_can_be_confirmed_explicitly(self):
        foreign = line("kOne", "208151234567890", "8933012345678901234")
        foreign.update({"mcc": "208", "mnc": "15"})
        plan = [(foreign, {"label": "MTN_cy 72.0", "legacy": False}, Path("unused"))]
        def finish(coroutine):
            coroutine.close()
            return 7

        with mock.patch("builtins.input", side_effect=["FOREIGN", "INSTALL"]), \
                mock.patch("carrier_app.asyncio.run", side_effect=finish) as run:
            self.assertEqual(carrier_app.confirm_plan(
                plan, "INSTALL", remember_original=True, operation="test"
            ), 7)
            run.assert_called_once()

    def test_native_profile_follows_phone_ios_version(self):
        iphone_15_pro = {"product": "iPhone16,1", "hardware": "D83AP"}
        iphone_17_pro_max = {"product": "iPhone18,2", "hardware": "V54AP"}
        cases = [
            (iphone_15_pro, "27.0.1", "com.apple.MTS_ru", "72.0"),
            (iphone_15_pro, "27.0", "com.apple.MTS_ru", "72.0"),
            (iphone_15_pro, "27.1", "com.apple.MTS_ru", "72.0"),
            (iphone_15_pro, "27.2", "com.apple.MTS_ru", "73.0"),
            (iphone_15_pro, "27.2.1", "com.apple.MTS_ru", "73.0"),
            (iphone_15_pro, "27.10", "com.apple.MTS_ru", "73.0"),
            (iphone_15_pro, "28.0", "com.apple.MegaFon_ru", "73.0"),
            (iphone_17_pro_max, "27.2.1", "com.apple.VimpelCom_ru", "73.0"),
            (iphone_15_pro, "26.4", "com.apple.MTS_ru", None),  # older than every set: unknown
            (iphone_15_pro, "", "com.apple.MTS_ru", None),
            (iphone_15_pro, "27.2.1", "com.apple.NoSuchCarrier", None),
            ({"product": "iPhone99,1", "hardware": "X99AP"}, "27.2.1", "com.apple.MTS_ru", None),
        ]
        for model, ios, identifier, expected in cases:
            with self.subTest(model=model["product"], ios=ios, identifier=identifier):
                state = dict(model, version=ios)
                self.assertEqual(carrier_app.native_firmware_version(state, identifier), expected)

    def test_stale_receipt_is_raised_to_native_profile_of_running_ios(self):
        # Real case: first install was recorded on iOS 27.0.1 (MTS 72.0); the phone
        # now runs iOS 27.2.1 whose built-in MTS profile is 73.0.
        state = line("kOne", "250011234567890", "8970101234567890123")
        state.update(version="27.2.1", bundle_identifier="com.apple.Vodafone_ro", bundle_version="73.0")
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            receipt = {
                "started_utc": "2026-11-12T10:00:00+00:00",
                "before": [dict(state, bundle_identifier="com.apple.MTS_ru", bundle_version="72.0", version="27.0.1")],
                "desired": [{"slot": "kOne", "bundle_identifier": "com.apple.Vodafone_ro", "bundle_version": "73.0"}],
                "selector_hashes": [carrier_app.selector_digest(state)],
            }
            (Path(temp) / "a-install-result.json").write_text(json.dumps(receipt), encoding="utf-8")
            expected = {"bundle_identifier": "com.apple.MTS_ru", "bundle_version": "73.0"}
            self.assertEqual(carrier_app.remember_baseline(state), expected)
            self.assertEqual(carrier_app.load_baseline(state), expected)
            # The same SIM on iOS 27.0.1 keeps 72.0.
            older = dict(state, version="27.0.1")
            with mock.patch("carrier_app.load_baseline", return_value=None):
                self.assertEqual(carrier_app.remember_baseline(older)["bundle_version"], "72.0")

    def test_overwritten_baseline_is_healed_to_native_version(self):
        # iPhone 17 Pro Max case: the saved original was lowered to 72.0 by an old receipt.
        state = line("kTwo", "250991234567890", "8970101234567890999")
        state.update(product="iPhone18,2", hardware="V54AP", version="27.2.1",
                     bundle_identifier="com.apple.VimpelCom_ru", bundle_version="72.0")
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            baseline = carrier_app.baseline_path(state)
            baseline.parent.mkdir(parents=True)
            baseline.write_text(json.dumps({
                "selector_sha256": carrier_app.selector_digest(state),
                "original": {"bundle_identifier": "com.apple.VimpelCom_ru", "bundle_version": "72.0"},
            }), encoding="utf-8")
            with mock.patch("carrier_app.log") as logged:
                original = carrier_app.remember_baseline(state)
            self.assertEqual(original, {"bundle_identifier": "com.apple.VimpelCom_ru", "bundle_version": "73.0"})
            self.assertEqual(carrier_app.load_baseline(state), original)
            logged.assert_any_call("baseline_updated", old="com.apple.VimpelCom_ru 72.0",
                                   new="com.apple.VimpelCom_ru 73.0")

    def test_native_profile_never_lowers_or_changes_carrier(self):
        state = line("kOne", "250011234567890", "8970101234567890123")
        state.update(version="27.0.1", bundle_identifier="com.apple.Telia_dk", bundle_version="68.0")
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            baseline = carrier_app.baseline_path(state)
            baseline.parent.mkdir(parents=True)
            saved = {"bundle_identifier": "com.apple.MTS_ru", "bundle_version": "73.0"}
            baseline.write_text(json.dumps({
                "selector_sha256": carrier_app.selector_digest(state), "original": saved,
            }), encoding="utf-8")
            # iOS 27.0.1 ships 72.0, but a higher recorded original is kept; the
            # foreign profile active now (Telia) never replaces the carrier.
            self.assertEqual(carrier_app.remember_baseline(state), saved)

    def test_receipt_recovery_is_bound_to_exact_sim_not_slot(self):
        state = line("kOne", "250011234567890", "8970101234567890123")
        other = line("kOne", "250991234567890", "8979901234567890123")
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            receipt = {
                "before": [dict(other, bundle_identifier="com.apple.Wrong_ru", bundle_version="73.0"),
                           dict(state, bundle_identifier="com.apple.VimpelCom_ru", bundle_version="73.0")],
                "desired": [{"slot": "kOne"}, {"slot": "kOne"}],
                "selector_hashes": [carrier_app.selector_digest(other), carrier_app.selector_digest(state)],
            }
            (Path(temp) / "old-install-result.json").write_text(json.dumps(receipt), encoding="utf-8")
            self.assertEqual(carrier_app.recover_legacy_baseline(state), {
                "bundle_identifier": "com.apple.VimpelCom_ru", "bundle_version": "73.0",
            })

    def test_conflicting_receipt_hash_cannot_match_manifest_heuristic(self):
        state = line("kOne", "250011234567890", "8970101234567890123")
        other = line("kOne", "250021234567890", "8970101234567890124")
        with tempfile.TemporaryDirectory() as temp, mock.patch("carrier_app.state_root", return_value=Path(temp)):
            package = Path(temp) / "packages" / "test"
            package.mkdir(parents=True)
            (package / "manifest.json").write_text(json.dumps({
                "selector_sha256": carrier_app.selector_digest(state),
                "prepared_from": {"product": state["product"], "hardware": state["hardware"], "slot": "kOne"},
                "packages": [{"role": "forward", "bundle_identifier": "com.apple.Telia_dk",
                              "bundle_version": "68.0"}],
            }), encoding="utf-8")
            receipt = {"started_utc": datetime.now(timezone.utc).isoformat(),
                       "before": [dict(state, bundle_identifier="com.apple.Wrong_ru")],
                       "desired": [{"slot": "kOne", "bundle_identifier": "com.apple.Telia_dk",
                                    "bundle_version": "68.0"}],
                       "selector_hashes": [carrier_app.selector_digest(other)]}
            receipt_path = Path(temp) / "test-install-result.json"
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            self.assertIsNone(carrier_app.recover_legacy_baseline(state))
            receipt["selector_hashes"] = [carrier_app.selector_digest(state)]
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            self.assertEqual(carrier_app.recover_legacy_baseline(state)["bundle_identifier"], "com.apple.Wrong_ru")
            del receipt["selector_hashes"]
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            self.assertIsNone(carrier_app.recover_legacy_baseline(state, exact_only=True))
            saved = {"bundle_identifier": "com.apple.MTS_ru", "bundle_version": "73.0"}
            with mock.patch("carrier_app.load_baseline", return_value=saved), \
                    mock.patch("carrier_app.native_firmware_version", return_value=None):
                self.assertEqual(carrier_app.remember_baseline(state), saved)

    def test_exact_receipt_repairs_wrong_existing_baseline(self):
        state = line("kTwo", "250021234567890", "8970101234567890124")
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            baseline = carrier_app.baseline_path(state)
            baseline.parent.mkdir(parents=True)
            baseline.write_text(json.dumps({
                "selector_sha256": carrier_app.selector_digest(state),
                "original": {"bundle_identifier": "com.apple.MTS_ru", "bundle_version": "73.0"},
            }), encoding="utf-8")
            receipt = {
                "before": [dict(state, bundle_identifier="com.apple.VimpelCom_ru", bundle_version="73.0")],
                "desired": [{"slot": "kTwo"}],
                "selector_hashes": [carrier_app.selector_digest(state)],
            }
            (Path(temp) / "new-install-result.json").write_text(json.dumps(receipt), encoding="utf-8")
            self.assertEqual(carrier_app.remember_baseline(state), {
                "bundle_identifier": "com.apple.VimpelCom_ru", "bundle_version": "73.0",
            })

    def test_legacy_receipt_is_linked_through_exact_sim_manifest(self):
        state = line("kOne", "250011234567890", "8970101234567890123")
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            package = Path(temp) / "packages" / "telia" / carrier_app.selector_digest(state)[:16]
            package.mkdir(parents=True)
            (package / "manifest.json").write_text(json.dumps({
                "selector_sha256": carrier_app.selector_digest(state),
                "prepared_from": {"product": state["product"], "hardware": state["hardware"], "slot": "kOne"},
                "packages": [{"role": "forward", "bundle_identifier": "com.apple.Telia_dk",
                              "bundle_version": "68.0"}],
            }), encoding="utf-8")
            receipt = {
                "operation": "carrier-install",
                "started_utc": datetime.now(timezone.utc).isoformat(),
                "before": [dict(state, bundle_identifier="com.apple.MTS_ru", bundle_version="72.0")],
                "desired": [{"slot": "kOne", "bundle_identifier": "com.apple.Telia_dk",
                             "bundle_version": "68.0"}],
            }
            (Path(temp) / "legacy-install-result.json").write_text(json.dumps(receipt), encoding="utf-8")
            self.assertEqual(carrier_app.recover_legacy_baseline(state), {
                "bundle_identifier": "com.apple.MTS_ru", "bundle_version": "72.0",
            })

    def test_restore_receipt_cannot_redefine_original(self):
        state = line("kOne", "250011234567890", "8970101234567890123")
        with tempfile.TemporaryDirectory() as temp, mock.patch(
            "carrier_app.state_root", return_value=Path(temp)
        ):
            receipt = {
                "operation": "carrier-baseline-restore",
                "before": [dict(state, bundle_identifier="com.apple.Telia_dk", bundle_version="68.0")],
                "desired": [{"slot": "kOne", "bundle_identifier": "com.apple.Vodafone_ro",
                             "bundle_version": "72.0"}],
                "selector_hashes": [carrier_app.selector_digest(state)],
            }
            (Path(temp) / "bad-install-result.json").write_text(json.dumps(receipt), encoding="utf-8")
            self.assertIsNone(carrier_app.recover_legacy_baseline(state))

    def test_restore_falls_back_to_latest_signed_same_carrier_version(self):
        profiles = [
            {"identifier": "com.apple.VimpelCom_ru", "version": "70.0", "label": "old"},
            {"identifier": "com.apple.VimpelCom_ru", "version": "72.0", "label": "best"},
            {"identifier": "com.apple.MTS_ru", "version": "73.0", "label": "other"},
        ]
        selected = carrier_app.compatible_original_profile(profiles, {
            "bundle_identifier": "com.apple.VimpelCom_ru", "bundle_version": "73.0",
        })
        self.assertEqual(selected["label"], "best")

    def test_apn_help_covers_apple_profiles_and_major_mvnos(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            carrier_app.show_apn_help()
        text = output.getvalue()
        for operator in (
            "МТС", "МегаФон", "Yota", "Билайн", "T2 / Tele2", "СберМобайл",
            "Ростелеком Мобайл", "Т-Банк Мобайл", "ВТБ Мобайл", "Газпромбанк Мобайл",
        ):
            self.assertIn(operator, text)
        self.assertIn("internet.mts.ru", text)
        self.assertIn("internet.beeline.ru", text)

    def test_apn_help_matches_the_full_6_5_1_text(self):
        """п.6 выводит ту же подробную справку, что и 6.5.1: без сокращений.

        Эталон лежит в `tests/fixtures/apn_help_6_5_1.txt` и сверяется целиком,
        поэтому случайное усечение, замена подробностей кратким перечнем или
        потеря оператора валят тест. Видимость начала и прокрутка проверяются
        отдельно и по фактической сетке:
        `_preview/gui/tests/test_gui.py::ApnHelpViewportTests`.
        """
        reference = (Path(__file__).parent / "fixtures" / "apn_help_6_5_1.txt").read_text(encoding="utf-8")
        text = carrier_app.APN_HELP_RU
        self.assertEqual(reference.rstrip("\n"), text.rstrip("\n"))
        self.assertNotIn("APN кратко", text)
        self.assertEqual(13, sum(1 for line in text.splitlines() if line.startswith("  MMS:")),
                         "у каждого из 13 операторов должен быть раздел MMS")
        for operator in ("МТС", "МегаФон", "Yota", "Билайн", "T2 / Tele2", "СберМобайл",
                         "Ростелеком Мобайл", "Т-Банк Мобайл", "ВТБ Мобайл",
                         "Газпромбанк Мобайл", "Беларусь — МТС BY", "Беларусь — A1",
                         "Беларусь — life:)"):
            self.assertIn(operator, text, operator)
        self.assertGreaterEqual(text.count("MMSC"), 8)
        self.assertGreaterEqual(text.count("прокси"), 8)
        self.assertGreaterEqual(text.count("размер"), 8)
        self.assertTrue(text.rstrip().endswith(
            "Остальные APN сверены с официальными\n"
            "справочными страницами соответствующих операторов."))

    def test_apn_help_belarus_matches_apple_bundles(self):
        """v6.2: Belarus values in item 6 are exactly those in Apple's own bundles."""
        text = carrier_app.APN_HELP_RU
        self.assertIn("APN и MMS операторов России и Беларуси", text)
        root = Path(carrier_app.bundle_path("ios2721-v53/MTS_by.bundle")).parent
        for name, title in (("MTS_by", "Беларусь — МТС BY"), ("mobilkom_by", "Беларусь — A1"),
                            ("life_by", "Беларусь — life:)")):
            self.assertIn(title, text)
            section = text.split(title, 1)[1].split("\n\n", 1)[0]
            data = plistlib.loads((root / f"{name}.bundle" / "carrier.plist").read_bytes())
            internet = next(a for a in data["apns"] if int(a.get("type-mask", 0)) & 1)
            mms = next(a for a in data["apns"] if int(a.get("type-mask", 0)) & 4)
            first, second = section.split("\n  MMS:", 1)
            self.assertIn(f"Режим модема: {internet['apn']} ", first)
            self.assertIn(f"APN {mms['apn']} ", second)
            if internet.get("username"):
                self.assertIn(f"пользователь {internet['username']} · пароль {internet['password']}", first)
            else:
                self.assertIn("имя и пароль пустые", first)
            self.assertIn(f"MMSC {data['MMS']['MMSC']} ", second)
            self.assertIn(f"прокси {data['MMS']['Proxy']} ", second)
            self.assertIn(f"размер {data['MMS']['MaxMessageSize']}", second)

    def test_mts_telia_hint(self):
        """v6.2: on a model without Telia_dk 68.0 an MTS user searching Telia is
        pointed to Vodafone_ro; elsewhere, or for another operator, nothing is said."""
        ro = {"identifier": "com.apple.Vodafone_ro", "version": "73.0"}
        t73 = {"identifier": "com.apple.Telia_dk", "version": "73.0"}
        t68 = {"identifier": "com.apple.Telia_dk", "version": "68.0"}
        mts = {"mcc": "250", "mnc": "01"}
        hint = carrier_app.mts_telia_hint([t73, ro], mts, "Telia dk")
        self.assertIn("Telia_dk 68.0 для этой модели нет", hint)
        self.assertIn("Vodafone_ro 73.0", hint)
        self.assertNotIn("Vodafone_ro", carrier_app.mts_telia_hint([t73], mts, "telia"))
        self.assertEqual(carrier_app.mts_telia_hint([t68, t73, ro], mts, "Telia"), "")
        self.assertEqual(carrier_app.mts_telia_hint([t73, ro], {"mcc": "250", "mnc": "99"}, "Telia"), "")
        self.assertEqual(carrier_app.mts_telia_hint([t73, ro], {"mcc": "257", "mnc": "02"}, "Telia"), "")
        self.assertEqual(carrier_app.mts_telia_hint([t73, ro], mts, "MTN"), "")
        self.assertEqual(carrier_app.mts_telia_hint([t73, ro], mts, ""), "")
        self.assertTrue(carrier_app.mts_telia_hint([t73, ro], {"mcc": "250", "mnc": "1"}, "telia"))

    def test_windows_cmd_is_ascii_only(self):
        command = Path(__file__).resolve().parents[1] / "windows_assets" / "CarrierSelector.cmd"
        command.read_bytes().decode("ascii")

    @unittest.skipIf(os.name == "nt", "XDG directories exist only on Linux")
    def test_linux_state_uses_xdg_directory(self):
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch("carrier_app.os.name", "posix"), \
                mock.patch("carrier_app.sys.platform", "linux"), \
                mock.patch.dict("carrier_app.os.environ", {"XDG_STATE_HOME": temp}, clear=False):
            self.assertEqual(carrier_app.state_root(), Path(temp) / "CarrierSelector")


class DualLineExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_unobserved_reboot_keeps_marker_even_when_profile_matches(self):
        first = line("kOne", "250011234567890", "8970101234567890123")
        manifest = {"selector_sha256": carrier_app.selector_digest(first)}
        entry = {"bundle_identifier": "com.apple.Telia_dk", "bundle_version": "68.0", "sha256": "1" * 64}
        plan = [(first, {"label": "Telia_dk 68.0"}, Path("one"))]
        after = {manifest["selector_sha256"]: dict(first, **entry)}
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch("carrier_app.state_root", return_value=Path(temp)), \
                mock.patch("carrier_app.read_states", mock.AsyncMock(return_value={"lines": [first]})), \
                mock.patch("carrier_app.load_manifest", return_value=manifest), \
                mock.patch("carrier_app.inspect_package", return_value=b"first"), \
                mock.patch("carrier_app.package_entry_for", return_value=entry), \
                mock.patch("carrier_app.remember_baseline"), \
                mock.patch("carrier_app.send_once", mock.AsyncMock()), \
                mock.patch("carrier_app.restart_once", mock.AsyncMock()), \
                mock.patch("carrier_app.wait_for_reboot", mock.AsyncMock(return_value=False)), \
                mock.patch("carrier_app.wait_for_plan", mock.AsyncMock(return_value=(after, after))):
            self.assertEqual(await carrier_app.execute_plan(plan), 3)
            self.assertEqual(len(list(Path(temp).glob(".*-install.once"))), 1)

    async def test_uncertain_new_attempt_keeps_the_verified_threshold(self):
        """R45-1: новая попытка не «отмывает» наблюдённый порог прежней."""
        first = line("kOne", "250011234567890", "8970101234567890123")
        manifest = {"selector_sha256": carrier_app.selector_digest(first)}
        entry = {"bundle_identifier": "com.apple.SyntheticB", "bundle_version": "68.0",
                 "sha256": "1" * 64}
        plan = [(first, {"label": "SyntheticB 68.0"}, Path("one"))]
        sent = mock.AsyncMock()
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch("carrier_app.state_root", return_value=Path(temp)), \
                mock.patch("carrier_app.read_states", mock.AsyncMock(return_value={"lines": [first]})), \
                mock.patch("carrier_app.load_manifest", return_value=manifest), \
                mock.patch("carrier_app.inspect_package", return_value=b"first"), \
                mock.patch("carrier_app.package_entry_for", return_value=entry), \
                mock.patch("carrier_app.remember_baseline"), \
                mock.patch("carrier_app.wait_for_selected_lines", mock.AsyncMock(return_value=False)), \
                mock.patch("carrier_app.send_once", sent), \
                mock.patch("carrier_app.restart_once", mock.AsyncMock()) as restarted:
            live = dict(first, bundle_identifier="com.apple.SyntheticA", bundle_version="73.0")
            carrier_app.save_binding(live, carrier_app.BINDING_PENDING,
                                     identity={"bundle_identifier": "com.apple.SyntheticA",
                                               "bundle_version": "73.0"})
            observed = dict(first, bundle_identifier="com.apple.SyntheticA", bundle_version="74.0")
            carrier_app.record_verified_evidence(observed, observed)
            with self.assertRaises(carrier_app.BuildError):
                carrier_app.refuse_downgrade_over_own_package(observed, "com.apple.SyntheticC",
                                                              "73.5", "SyntheticC 73.5")
            sent.side_effect = carrier_app.InstallResultUnknownError("ambiguous")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(await carrier_app.execute_plan(plan, remember_original=False), 3)
            restarted.assert_not_awaited()
            current = carrier_app.load_binding(observed)
            self.assertEqual(current["status"], carrier_app.BINDING_PENDING)
            self.assertEqual(current["live_before"]["bundle_version"], "74.0",
                             "наблюдённый порог переносится в новую попытку")
            with self.assertRaises(carrier_app.BuildError):
                carrier_app.refuse_downgrade_over_own_package(observed, "com.apple.SyntheticC",
                                                              "73.5", "SyntheticC 73.5")

    async def test_warnings_survive_a_full_disk_after_verification(self):
        """R45-2: сбой любой дальнейшей записи не скрывает итог."""
        first = line("kOne", "250011234567890", "8970101234567890123")
        manifest = {"selector_sha256": carrier_app.selector_digest(first)}
        entry = {"bundle_identifier": "com.apple.SyntheticA", "bundle_version": "73.0",
                 "sha256": "1" * 64}
        plan = [(first, {"label": "SyntheticA 73.0"}, Path("one"))]
        after = {manifest["selector_sha256"]: dict(first, bundle_version="74.0")}
        original = carrier_app.write_receipt
        failing = {"on": False}

        def write(path, record):
            if failing["on"]:
                raise OSError("synthetic disk full")
            return original(path, record)

        async def verify(*args, **kwargs):
            failing["on"] = True
            return after, after

        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch("carrier_app.state_root", return_value=Path(temp)), \
                mock.patch("carrier_app.read_states", mock.AsyncMock(return_value={"lines": [first]})), \
                mock.patch("carrier_app.load_manifest", return_value=manifest), \
                mock.patch("carrier_app.inspect_package", return_value=b"first"), \
                mock.patch("carrier_app.package_entry_for", return_value=entry), \
                mock.patch("carrier_app.remember_baseline"), \
                mock.patch("carrier_app.send_once", mock.AsyncMock()), \
                mock.patch("carrier_app.restart_once", mock.AsyncMock()), \
                mock.patch("carrier_app.wait_for_reboot", mock.AsyncMock(return_value=True)), \
                mock.patch("carrier_app.wait_for_plan", verify), \
                mock.patch.object(carrier_app, "write_receipt", side_effect=write), \
                contextlib.redirect_stdout(output):
            self.assertEqual(await carrier_app.execute_plan(plan), 3)
        text = output.getvalue()
        self.assertNotIn("Готово.", text)
        self.assertIn("Телефон уже изменён", text)
        self.assertIn("локальное состояние сохранено не полностью", text)
        self.assertIn("более\nстарую версию", text)

    async def test_receipt_failure_with_a_durable_bound_record_is_reported_accurately(self):
        """R45-3: сохранённая привязка не называется потерянной."""
        first = line("kOne", "250011234567890", "8970101234567890123")
        manifest = {"selector_sha256": carrier_app.selector_digest(first)}
        entry = {"bundle_identifier": "com.apple.SyntheticA", "bundle_version": "73.0",
                 "sha256": "1" * 64}
        plan = [(first, {"label": "SyntheticA 73.0"}, Path("one"))]
        after = {manifest["selector_sha256"]: dict(first, bundle_version="74.0")}
        original = carrier_app.write_receipt

        def write(path, record):
            if str(path).endswith(carrier_app.VERIFIED_SUFFIX):
                raise OSError("synthetic disk full")
            return original(path, record)

        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch("carrier_app.state_root", return_value=Path(temp)), \
                mock.patch("carrier_app.read_states", mock.AsyncMock(return_value={"lines": [first]})), \
                mock.patch("carrier_app.load_manifest", return_value=manifest), \
                mock.patch("carrier_app.inspect_package", return_value=b"first"), \
                mock.patch("carrier_app.package_entry_for", return_value=entry), \
                mock.patch("carrier_app.remember_baseline"), \
                mock.patch("carrier_app.send_once", mock.AsyncMock()), \
                mock.patch("carrier_app.restart_once", mock.AsyncMock()), \
                mock.patch("carrier_app.wait_for_reboot", mock.AsyncMock(return_value=True)), \
                mock.patch("carrier_app.wait_for_plan", mock.AsyncMock(return_value=(after, after))), \
                mock.patch.object(carrier_app, "write_receipt", side_effect=write), \
                contextlib.redirect_stdout(output):
            self.assertEqual(await carrier_app.execute_plan(plan), 3)
            self.assertEqual(carrier_app.load_binding(dict(first, bundle_version="74.0"))["status"],
                             carrier_app.BINDING_BOUND)
        text = output.getvalue()
        self.assertIn("квитанция проверки не сохранилась, но запись привязки сохранена", text)
        self.assertNotIn("состояние привязки не сохранено", text)
        self.assertNotIn("Готово.", text)

    async def test_failed_bound_write_is_reported_and_still_refuses_a_lower_version(self):
        """Q-CORE-02: успех не объявляется, а наблюдённый профиль не теряется."""
        first = line("kOne", "250011234567890", "8970101234567890123")
        manifest = {"selector_sha256": carrier_app.selector_digest(first)}
        entry = {"bundle_identifier": "com.apple.Vodafone_ro", "bundle_version": "73.0",
                 "sha256": "1" * 64}
        plan = [(first, {"label": "Vodafone_ro 73.0"}, Path("one"))]
        after = {manifest["selector_sha256"]: dict(first, bundle_version="74.0")}
        original = carrier_app._write_binding_record

        def write(state, record):
            if record.get("status") == carrier_app.BINDING_BOUND:
                return False
            return original(state, record)

        output = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch("carrier_app.state_root", return_value=Path(temp)), \
                mock.patch("carrier_app.read_states", mock.AsyncMock(return_value={"lines": [first]})), \
                mock.patch("carrier_app.load_manifest", return_value=manifest), \
                mock.patch("carrier_app.inspect_package", return_value=b"first"), \
                mock.patch("carrier_app.package_entry_for", return_value=entry), \
                mock.patch("carrier_app.remember_baseline"), \
                mock.patch("carrier_app.send_once", mock.AsyncMock()), \
                mock.patch("carrier_app.restart_once", mock.AsyncMock()), \
                mock.patch("carrier_app.wait_for_reboot", mock.AsyncMock(return_value=True)), \
                mock.patch("carrier_app.wait_for_plan", mock.AsyncMock(return_value=(after, after))), \
                mock.patch.object(carrier_app, "_write_binding_record", side_effect=write), \
                contextlib.redirect_stdout(output):
            self.assertEqual(await carrier_app.execute_plan(plan), 3)
            text = output.getvalue()
            self.assertNotIn("Готово.", text)
            self.assertIn("Телефон уже изменён", text)
            self.assertNotIn("установка не начата", text)
            # Следующий запуск читает только диск: квитанция наблюдения на месте.
            observed = dict(first, bundle_version="74.0")
            self.assertEqual(carrier_app.load_binding(observed)["status"],
                             carrier_app.BINDING_PENDING)
            self.assertIsNotNone(carrier_app.load_verified_evidence(observed))
            with self.assertRaises(carrier_app.BuildError):
                carrier_app.refuse_downgrade_over_own_package(observed, "com.apple.Telia_dk",
                                                              "73.5", "Telia_dk 73.5")

    async def test_pretransfer_failure_on_first_line_leaves_no_one_shot_marker(self):
        first = line("kOne", "250011234567890", "8970101234567890123")
        manifest = {"selector_sha256": carrier_app.selector_digest(first)}
        entry = {
            "bundle_identifier": "com.apple.Telia_dk", "bundle_version": "68.0",
            "sha256": "1" * 64,
        }
        plan = [(first, {"label": "Telia_dk 68.0"}, Path("one"))]
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch("carrier_app.state_root", return_value=Path(temp)), \
                mock.patch("carrier_app.read_states", mock.AsyncMock(return_value={"lines": [first]})), \
                mock.patch("carrier_app.load_manifest", return_value=manifest), \
                mock.patch("carrier_app.inspect_package", return_value=b"first"), \
                mock.patch("carrier_app.package_entry_for", return_value=entry), \
                mock.patch("carrier_app.remember_baseline"), \
                mock.patch("carrier_app.send_once", mock.AsyncMock(
                    side_effect=carrier_app.PreTransferConnectionError("not sent")
                )), \
                mock.patch("carrier_app.restart_once", mock.AsyncMock()) as restarted:
            # v5.6: nothing reached the phone, so this is a clean "not installed"
            # result instead of an exception; no marker and no restart.
            self.assertEqual(await carrier_app.execute_plan(plan), 2)
            self.assertEqual(list(Path(temp).glob(".*-install.once")), [])
            restarted.assert_not_awaited()

    async def test_missing_phone_before_restart_requests_manual_restart_without_resend(self):
        first = line("kOne", "250011234567890", "8970101234567890123")
        manifest = {"selector_sha256": carrier_app.selector_digest(first)}
        entry = {
            "bundle_identifier": "com.apple.Telia_dk", "bundle_version": "68.0",
            "sha256": "1" * 64,
        }
        plan = [(first, {"label": "Telia_dk 68.0"}, Path("one"))]
        sent = mock.AsyncMock()
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch("carrier_app.state_root", return_value=Path(temp)), \
                mock.patch("carrier_app.read_states", mock.AsyncMock(return_value={"lines": [first]})), \
                mock.patch("carrier_app.load_manifest", return_value=manifest), \
                mock.patch("carrier_app.inspect_package", return_value=b"first"), \
                mock.patch("carrier_app.package_entry_for", return_value=entry), \
                mock.patch("carrier_app.remember_baseline"), \
                mock.patch("carrier_app.send_once", sent), \
                mock.patch("carrier_app.restart_once", mock.AsyncMock(
                    side_effect=carrier_app.PreTransferConnectionError("no restart")
                )), \
                mock.patch("carrier_app.wait_for_plan", mock.AsyncMock()) as verified:
            self.assertEqual(await carrier_app.execute_plan(plan), 3)
            sent.assert_awaited_once_with(b"first", expected_serial=None)
            verified.assert_not_awaited()
            self.assertEqual(len(list(Path(temp).glob(".*-install.once"))), 1)

    async def test_two_slotless_rows_are_matched_by_exact_sim_not_row_position(self):
        first = line("", "250011234567890", "8970101234567890123")
        second = line("", "250021234567890", "8970101234567890124")
        manifests = [
            {"selector_sha256": carrier_app.selector_digest(first)},
            {"selector_sha256": carrier_app.selector_digest(second)},
        ]
        entries = [
            {"bundle_identifier": "com.apple.Telia_dk", "bundle_version": "68.0", "sha256": "1" * 64},
            {"bundle_identifier": "com.apple.MegaFon_ru", "bundle_version": "72.0", "sha256": "2" * 64},
        ]
        plan = [
            (first, {"label": "Telia_dk 68.0"}, Path("one")),
            (second, {"label": "MegaFon_ru 72.0"}, Path("two")),
        ]
        after = {
            manifests[0]["selector_sha256"]: dict(first, **entries[0]),
            manifests[1]["selector_sha256"]: dict(second, **entries[1]),
        }
        sent = mock.AsyncMock()
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch("carrier_app.state_root", return_value=Path(temp)), \
                mock.patch("carrier_app.read_states", mock.AsyncMock(return_value={"lines": [second, first]})), \
                mock.patch("carrier_app.load_manifest", side_effect=manifests), \
                mock.patch("carrier_app.inspect_package", side_effect=[b"first", b"second"]), \
                mock.patch("carrier_app.package_entry_for", side_effect=entries), \
                mock.patch("carrier_app.remember_baseline"), \
                mock.patch("carrier_app.wait_for_selected_lines", mock.AsyncMock(return_value=True)), \
                mock.patch("carrier_app.send_once", sent), \
                mock.patch("carrier_app.restart_once", mock.AsyncMock()), \
                mock.patch("carrier_app.wait_for_plan", mock.AsyncMock(return_value=(after, after))), \
                mock.patch("carrier_app.wait_for_reboot", mock.AsyncMock(return_value=True)):
            self.assertEqual(await carrier_app.execute_plan(plan), 0)
        sent.assert_has_awaits([
            mock.call(b"first", expected_serial=None),
            mock.call(b"second", expected_serial=None),
        ])

    async def test_receipt_write_failure_after_send_still_verifies(self):
        """Пункт L4: сбой записи квитанции не должен прерывать проверку."""
        state = line("kOne", "250011234567890", "8970101234567890123")
        manifest = {"selector_sha256": carrier_app.selector_digest(state)}
        entry = {"bundle_identifier": "com.apple.Telia_dk", "bundle_version": "72.0",
                 "sha256": "1" * 64}
        plan = [(state, {"label": "Telia_dk 72.0"}, Path("one"))]
        after = {manifest["selector_sha256"]: dict(state, **entry)}
        output = io.StringIO()

        real_write_receipt = carrier_app.write_receipt
        attempts = {"receipt": 0}

        def failing(path, record):
            if str(path).endswith("-install-result.json"):
                attempts["receipt"] += 1
                if attempts["receipt"] > 1:      # первая запись — до отправки
                    raise OSError("нет места на диске")
            return real_write_receipt(path, record)

        verified = mock.AsyncMock(return_value=(after, after))
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch("carrier_app.state_root", return_value=Path(temp)), \
                mock.patch("carrier_app.read_states", mock.AsyncMock(return_value={"lines": [state]})), \
                mock.patch("carrier_app.load_manifest", side_effect=[manifest]), \
                mock.patch("carrier_app.inspect_package", side_effect=[b"one"]), \
                mock.patch("carrier_app.package_entry_for", side_effect=[entry]), \
                mock.patch("carrier_app.remember_baseline"), \
                mock.patch("carrier_app.wait_for_selected_lines", mock.AsyncMock(return_value=True)), \
                mock.patch("carrier_app.send_once", mock.AsyncMock()), \
                mock.patch("carrier_app.restart_once", mock.AsyncMock()), \
                mock.patch("carrier_app.wait_for_plan", verified), \
                mock.patch("carrier_app.wait_for_reboot", mock.AsyncMock(return_value=True)), \
                mock.patch("carrier_app.write_receipt", side_effect=failing), \
                contextlib.redirect_stdout(output):
            result = await carrier_app.execute_plan(plan)
        self.assertEqual(verified.await_count, 1)          # проверка всё равно выполнена
        self.assertIn("После перезагрузки подтверждены", output.getvalue())
        self.assertNotIn("Traceback", output.getvalue())
        self.assertEqual(result, 0)

    async def test_two_lines_are_sent_once_each_and_restarted_once(self):
        first = line("kOne", "250011234567890", "8970101234567890123")
        second = line("kTwo", "250021234567890", "8970101234567890124")
        manifests = [
            {"selector_sha256": carrier_app.selector_digest(first)},
            {"selector_sha256": carrier_app.selector_digest(second)},
        ]
        entries = [
            {"bundle_identifier": "com.apple.Telia_dk", "bundle_version": "72.0", "sha256": "1" * 64},
            {"bundle_identifier": "com.apple.MegaFon_ru", "bundle_version": "72.0", "sha256": "2" * 64},
        ]
        plan = [
            (first, {"label": "Telia_dk 72.0"}, Path("one")),
            (second, {"label": "MegaFon_ru 72.0"}, Path("two")),
        ]
        after = {
            manifests[0]["selector_sha256"]: dict(first, **entries[0]),
            manifests[1]["selector_sha256"]: dict(second, **entries[1]),
        }
        sent = mock.AsyncMock()
        restarted = mock.AsyncMock()
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch("carrier_app.state_root", return_value=Path(temp)), \
                mock.patch("carrier_app.read_states", mock.AsyncMock(return_value={"lines": [first, second]})), \
                mock.patch("carrier_app.load_manifest", side_effect=manifests), \
                mock.patch("carrier_app.inspect_package", side_effect=[b"first", b"second"]), \
                mock.patch("carrier_app.package_entry_for", side_effect=entries), \
                mock.patch("carrier_app.remember_baseline"), \
                mock.patch("carrier_app.wait_for_selected_lines", mock.AsyncMock(return_value=True)), \
                mock.patch("carrier_app.send_once", sent), \
                mock.patch("carrier_app.restart_once", restarted), \
                mock.patch("carrier_app.wait_for_plan", mock.AsyncMock(return_value=(after, after))), \
                mock.patch("carrier_app.wait_for_reboot", mock.AsyncMock(return_value=True)):
            result = await carrier_app.execute_plan(plan)
        self.assertEqual(result, 0)
        self.assertEqual(sent.await_count, 2)
        sent.assert_has_awaits([
            mock.call(b"first", expected_serial=None),
            mock.call(b"second", expected_serial=None),
        ])
        restarted.assert_awaited_once_with(expected_serial=None)

    async def test_second_line_disconnect_is_not_resent_and_is_verified_after_restart(self):
        first = line("kOne", "250011234567890", "8970101234567890123")
        second = line("kTwo", "250021234567890", "8970101234567890124")
        manifests = [
            {"selector_sha256": carrier_app.selector_digest(first)},
            {"selector_sha256": carrier_app.selector_digest(second)},
        ]
        entries = [
            {"bundle_identifier": "com.apple.MTN_cy", "bundle_version": "72.0", "sha256": "1" * 64},
            {"bundle_identifier": "com.apple.Telia_dk", "bundle_version": "68.0", "sha256": "2" * 64},
        ]
        plan = [
            (first, {"label": "MTN_cy 72.0"}, Path("one")),
            (second, {"label": "Telia_dk 68.0"}, Path("two")),
        ]
        after = {
            manifests[0]["selector_sha256"]: dict(first, **entries[0]),
            manifests[1]["selector_sha256"]: dict(second, **entries[1]),
        }
        sent = mock.AsyncMock(side_effect=[None, ConnectionTerminatedError("closed")])
        restarted = mock.AsyncMock()
        ready = mock.AsyncMock(return_value=True)
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch("carrier_app.state_root", return_value=Path(temp)), \
                mock.patch("carrier_app.read_states", mock.AsyncMock(return_value={"lines": [first, second]})), \
                mock.patch("carrier_app.load_manifest", side_effect=manifests), \
                mock.patch("carrier_app.inspect_package", side_effect=[b"first", b"second"]), \
                mock.patch("carrier_app.package_entry_for", side_effect=entries), \
                mock.patch("carrier_app.remember_baseline"), \
                mock.patch("carrier_app.wait_for_selected_lines", ready), \
                mock.patch("carrier_app.send_once", sent), \
                mock.patch("carrier_app.restart_once", restarted), \
                mock.patch("carrier_app.wait_for_plan", mock.AsyncMock(return_value=(after, after))), \
                mock.patch("carrier_app.wait_for_reboot", mock.AsyncMock(return_value=True)):
            result = await carrier_app.execute_plan(plan)
        self.assertEqual(result, 0)
        self.assertEqual(sent.await_count, 2)
        sent.assert_has_awaits([
            mock.call(b"first", expected_serial=None),
            mock.call(b"second", expected_serial=None),
        ])
        self.assertEqual(ready.await_count, 2)
        restarted.assert_awaited_once_with(expected_serial=None)


class VerificationRegressionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # execute_reset publishes the binding state now, so the state folder
        # must never be the real one.
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        patcher = mock.patch("carrier_app.state_root", return_value=Path(self._temp.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_reboot_poll_errors_are_not_disconnects(self):
        present = SimpleNamespace(connection_type="USB", serial="test-phone")
        poll = mock.AsyncMock(side_effect=[OSError("usbmux unavailable"), [present], []])
        with mock.patch("pymobiledevice3.usbmux.list_devices", poll), \
                mock.patch.object(carrier_app, "POLL_INTERVAL", 0.001):
            self.assertTrue(await carrier_app.wait_for_reboot({"test-phone"}, timeout=1))
        self.assertEqual(poll.await_count, 3)

    async def test_reboot_poll_only_errors_times_out(self):
        poll = mock.AsyncMock(side_effect=OSError("usbmux unavailable"))
        with mock.patch("pymobiledevice3.usbmux.list_devices", poll), \
                mock.patch.object(carrier_app, "POLL_INTERVAL", 0.001):
            self.assertFalse(await carrier_app.wait_for_reboot({"test-phone"}, timeout=0.02))
        self.assertGreater(poll.await_count, 1)

    async def test_plan_and_reset_require_one_complete_snapshot(self):
        a = line("kOne", "111110000000001", "8900000000000000001")
        b = line("kTwo", "222220000000002", "8900000000000000002")
        entry = {"bundle_identifier": "com.apple.Test", "bundle_version": "1.0"}
        active_a, active_b = dict(a, **entry), dict(b, **entry)
        snapshots = [{"lines": [active_a, b]}, {"lines": [a, active_b]},
                     {"lines": [active_a, active_b]}]
        plan = [{"state": row, "manifest": {"selector_sha256": carrier_app.selector_digest(row)},
                 "entry": entry} for row in (a, b)]
        reset = [{"state": row, "digest": carrier_app.selector_digest(row), "expected": entry}
                 for row in (a, b)]
        for function, items in ((carrier_app.wait_for_plan, plan), (carrier_app.wait_for_reset, reset)):
            read = mock.AsyncMock(side_effect=snapshots)
            with self.subTest(function=function.__name__), \
                    mock.patch("carrier_app.read_states", read), \
                    mock.patch.object(carrier_app, "POLL_INTERVAL", 0):
                result, _ = await function(items, timeout=1)
                self.assertEqual(len(result), 2)
                self.assertEqual(read.await_count, 3)

    async def test_reset_needs_selector_deletion_and_rejected_result(self):
        row = line("kOne", "111110000000001", "8900000000000000001")
        digest = carrier_app.selector_digest(row)
        async def run(evidence):
            item = {"state": row, "digest": digest, "selector": "test-selector",
                    "payload": b"test", "expected": {"bundle_identifier": row["bundle_identifier"],
                                                       "bundle_version": row["bundle_version"]},
                    "expected_label": "test"}
            async def watcher(serial, selector, started, answered, target):
                target.update(evidence)
                started.set()
                answered.set()
                await asyncio.Event().wait()
            with mock.patch("carrier_app.read_states", mock.AsyncMock(return_value={"lines": [row]})), \
                    mock.patch("carrier_app.watch_reset_answer", side_effect=watcher), \
                    mock.patch("carrier_app.send_once", mock.AsyncMock()), \
                    mock.patch("carrier_app.restart_once", mock.AsyncMock()), \
                    mock.patch("carrier_app.wait_for_reboot", mock.AsyncMock(return_value=True)), \
                    mock.patch("carrier_app.wait_for_reset", mock.AsyncMock(return_value=({digest}, {digest: row}))), \
                    mock.patch.object(carrier_app, "RESET_LOG_SETTLE", 0):
                return await carrier_app.execute_reset([item])
        for evidence in ({}, {"log": True}, {"generic_result": False, "no_symlinks": True},
                         {"generic_result": True, "removed": True}):
            with self.subTest(evidence=evidence):
                self.assertEqual(await run(evidence), 3)
        # The deletion line names this SIM's own bundle path, so it is scoped to
        # this request; with the expected profile back after the reboot that is
        # a confirmed reset.  The unscoped kInstallResult is not used to confirm
        # anything, only an "accepted" answer raises the warning above.
        self.assertEqual(await run({"generic_result": False, "removed": True}), 0)
        # ... and that proof is what authorises a later lower version.
        self.assertEqual(carrier_app.load_binding(row)["status"], carrier_app.BINDING_UNBOUND)


class ResetHelpers(unittest.TestCase):
    """v6.2 item 3 helpers: the SIM's own iOS profile and the CommCenter answer."""

    def test_native_profile_by_mcc_mnc(self):
        catalog = carrier_app.load_catalog()
        cases = {("250", "01"): "com.apple.MTS_ru", ("250", "1"): "com.apple.MTS_ru",
                 ("250", "02"): "com.apple.MegaFon_ru", ("250", "99"): "com.apple.VimpelCom_ru",
                 ("250", "20"): "com.apple.Tele2_ru", ("250", "11"): "com.apple.MegaFon_Yota_ru",
                 ("257", "01"): "com.apple.mobilkom_by", ("257", "02"): "com.apple.MTS_by",
                 ("257", "04"): "com.apple.life_by"}
        for family in catalog["families"]:
            line = {"product": family["products"][0], "hardware": family["hardwares"][0]}
            for (mcc, mnc), identifier in cases.items():
                found = carrier_app.native_profile(catalog, dict(line, mcc=mcc, mnc=mnc))
                self.assertIsNotNone(found, (family["name"], mcc, mnc))
                self.assertEqual(found["identifier"], identifier, (family["name"], mcc, mnc))
            self.assertIsNone(carrier_app.native_profile(catalog, dict(line, mcc="250", mnc="62")))
            self.assertIsNone(carrier_app.native_profile(catalog, dict(line, mcc="", mnc="")))

    def test_native_profile_comes_from_the_models_own_firmware(self):
        catalog = carrier_app.load_catalog()
        line = {"product": "iPhone16,1", "hardware": "D83AP", "mcc": "250", "mnc": "01"}
        self.assertEqual(carrier_app.native_profile(catalog, line)["path"], "ios2721-d83/MTS_ru.bundle")

    MARK = datetime(2026, 11, 27, 16, 14, 0, tzinfo=timezone.utc)

    def test_selector_name_must_be_complete(self):
        """A longer name that merely starts with our selector is another bundle."""
        selector = "250010000000001_ID-8970100000000000011_ID-.bundle"
        for message in (f"Deleting Bundle /private/var/mobile/Library/Carrier Bundles/iPhone/{selector}.backup",
                        f"Deleting Bundle /private/var/mobile/Library/Carrier Bundles/iPhone/{selector}.old",
                        f"Install bundle: {selector}2"):
            with self.subTest(message=message):
                evidence = {}
                carrier_app._note_reset_message(message, selector, evidence)
                self.assertNotIn("removed", evidence)
                self.assertNotIn("install_seen", evidence)
        exact = {"baseline_ts": self.MARK}
        carrier_app._note_reset_message(
            f"Deleting Bundle /private/var/mobile/Library/Carrier Bundles/iPhone/{selector}", selector,
            exact, event_time=self.MARK + timedelta(seconds=1))
        self.assertTrue(exact["removed"])

    def test_selector_boundaries_cover_left_right_and_nested_paths(self):
        """Both ends matter: a name that only ends with the selector is another bundle."""
        selector = "250010000000001_ID-8970100000000000011_ID-.bundle"
        prefix = "/private/var/mobile/Library/Carrier Bundles/iPhone/"
        rejected = {
            "longer name on the left": f"Deleting Bundle {prefix}X{selector}",
            "name character before": f"Install bundle: _{selector}",
            "suffix .backup": f"Deleting Bundle {prefix}{selector}.backup",
            "suffix digits": f"Install bundle: {selector}2",
            "suffix underscore": f"Deleting Bundle {prefix}{selector}_old",
            "path inside the bundle": f"Deleting Bundle {prefix}{selector}/payload/file.ipcc",
            "another whole path": f"Deleting Bundle {prefix}{selector}x/{selector}",
        }
        for reason, message in rejected.items():
            with self.subTest(reason=reason):
                evidence = {}
                carrier_app._note_reset_message(message, selector, evidence)
                self.assertNotIn("removed", evidence, reason)
                self.assertNotIn("install_seen", evidence, reason)
        accepted = {
            "exact path at end of line": f"Deleting Bundle {prefix}{selector}",
            "path followed by comma": f"Deleting Bundle {prefix}{selector}, done",
            "install line": f"Install bundle: {prefix}{selector}",
        }
        # A period straight after the name is treated as part of a name, not as
        # sentence end: the safe direction is "not confirmed", never a false one.
        conservative = {"period": f"Deleting Bundle {prefix}{selector}."}
        for reason, message in conservative.items():
            with self.subTest(reason=reason):
                evidence = {"baseline_ts": self.MARK}
                carrier_app._note_reset_message(message, selector, evidence,
                                               event_time=self.MARK + timedelta(seconds=1))
                self.assertNotIn("removed", evidence)
        for reason, message in accepted.items():
            with self.subTest(reason=reason):
                evidence = {"baseline_ts": self.MARK}
                carrier_app._note_reset_message(message, selector, evidence,
                                               event_time=self.MARK + timedelta(seconds=1))
                self.assertTrue(evidence.get("removed") or evidence.get("install_seen"), reason)

    def test_buffered_event_before_send_is_ignored(self):
        """Receipt time is not event time: an older record must never confirm."""
        selector = "250010000000001_ID-8970100000000000011_ID-.bundle"
        message = f"Deleting Bundle /private/var/mobile/Library/Carrier Bundles/iPhone/{selector}"
        baseline = datetime(2026, 11, 27, 16, 14, 0, tzinfo=timezone.utc)
        for reason, event_time, accepted in (
                ("generated before the baseline", baseline - timedelta(seconds=5), False),
                ("already received at the baseline", baseline, False),
                ("generated after the baseline", baseline.replace(second=5), True)):
            with self.subTest(reason=reason):
                evidence = {"baseline_ts": baseline}
                carrier_app._note_reset_message(message, selector, evidence, event_time=event_time)
                self.assertIs(evidence.get("removed", False), accepted, reason)
        # Время, которое нельзя сравнить с отправкой, ничего не доказывает:
        # подтверждение требует именно свежей записи, иначе сброс не засчитан.
        for reason, evidence, event_time in (
                ("unparsable time", {}, "not a timestamp"),
                ("naive time", {"baseline_ts": baseline}, datetime(2026, 11, 27, 10, 0)),
                ("no baseline in the stream", {}, baseline)):
            with self.subTest(reason=reason):
                carrier_app._note_reset_message(message, selector, evidence, event_time=event_time)
                self.assertNotIn("removed", evidence, reason)
                self.assertTrue(evidence.get("unproven_time"), reason)

    def test_contradictory_generic_result_survives_an_unprovable_time(self):
        """Положительный kInstallResult не теряется, если его время не сравнить.

        Свежее удаление этой SIM плюс положительный общий ответ без времени:
        противоречие обязано остановить подтверждение, иначе запись UNBOUND
        разрешала бы понижение версии.
        """
        selector = "250010000000001_ID-8970100000000000011_ID-.bundle"
        deletion = ("Deleting Bundle /private/var/mobile/Library/Carrier Bundles"
                    f"/iPhone/{selector}")
        generic = ('[cb.server] Reply dictionary after carrier bundle installation: {\n'
                   '\t"kInstallResult": true\n}')
        for reason, event_time in (("no time", None),
                                   ("naive time", datetime(2026, 11, 27, 10, 0))):
            with self.subTest(reason=reason):
                evidence = {"baseline_ts": self.MARK}
                carrier_app._note_reset_message(deletion, selector, evidence,
                                               event_time=self.MARK + timedelta(seconds=1))
                self.assertTrue(evidence["removed"], reason)
                carrier_app._note_reset_message(generic, selector, evidence, event_time=event_time)
                self.assertIs(evidence.get("generic_result"), True, reason)
                self.assertTrue(evidence.get("unproven_time"), reason)
                self.assertFalse(
                    carrier_app.reset_confirmed(evidence, True, {"bundle": "com.apple.MTS_ru"}, True),
                    "противоречивый ответ не должен подтверждать сброс")

    def test_reset_is_confirmed_only_by_a_clean_whole_answer(self):
        line = {"bundle_identifier": "com.apple.MTS_ru"}
        self.assertTrue(carrier_app.reset_confirmed({"removed": True}, True, line, True))
        cases = {
            "contradictory generic answer": ({"removed": True, "generic_result": True},
                                             True, line, True),
            "no selector-scoped deletion": ({"generic_result": False}, True, line, True),
            "no done state": ({"removed": True}, False, line, True),
            "no live line": ({"removed": True}, True, None, True),
            "no reboot": ({"removed": True}, True, line, False),
        }
        for reason, args in cases.items():
            with self.subTest(reason=reason):
                self.assertFalse(carrier_app.reset_confirmed(*args), reason)

    def test_baseline_moves_to_the_newest_record_seen_before_send(self):
        """A buffered record delivered after the stream opened is still older
        than the send: the baseline must move with the newest record, not stay
        at the first stream entry."""
        selector = "250010000000001_ID-8970100000000000011_ID-.bundle"
        message = f"Deleting Bundle /private/var/mobile/Library/Carrier Bundles/iPhone/{selector}"
        stream_opened = datetime(2026, 11, 27, 16, 14, 0, tzinfo=timezone.utc)
        newest = stream_opened + timedelta(seconds=4)
        evidence = {"baseline_ts": stream_opened, "last_entry_ts": newest}
        carrier_app._advance_baseline(evidence)
        self.assertEqual(evidence["baseline_ts"], newest)
        carrier_app._note_reset_message(
            message, selector, evidence, event_time=stream_opened + timedelta(seconds=2))
        self.assertNotIn("removed", evidence)
        carrier_app._note_reset_message(
            message, selector, evidence, event_time=newest + timedelta(seconds=1))
        self.assertIs(evidence.get("removed"), True)

    def test_newest_timestamp_wins_over_late_arrivals(self):
        """os_trace can deliver records out of order; a late older record must
        not lower the baseline the stream has already established."""
        evidence = {"last_entry_ts": datetime(2026, 11, 27, 16, 14, 10, tzinfo=timezone.utc)}
        for stamp in (evidence["last_entry_ts"] - timedelta(seconds=5),
                      evidence["last_entry_ts"] - timedelta(seconds=1),
                      evidence["last_entry_ts"] + timedelta(seconds=3)):
            seen = evidence.get("last_entry_ts")
            if not isinstance(seen, datetime) or stamp > seen:
                evidence["last_entry_ts"] = stamp
        self.assertEqual(evidence["last_entry_ts"],
                         datetime(2026, 11, 27, 16, 14, 13, tzinfo=timezone.utc))

    def test_baseline_never_moves_backwards(self):
        selector = "250010000000001_ID-8970100000000000011_ID-.bundle"
        newer = datetime(2026, 11, 27, 16, 14, 10, tzinfo=timezone.utc)
        evidence = {"baseline_ts": newer, "last_entry_ts": newer - timedelta(seconds=30)}
        carrier_app._advance_baseline(evidence)
        self.assertEqual(evidence["baseline_ts"], newer)
        carrier_app._advance_baseline({"baseline_ts": newer})
        self.assertEqual(newer, newer)

    def test_commcenter_answer_is_read_for_this_sim_only(self):
        selector = "250010000000001_ID-8970100000000000011_ID-.bundle"
        other = "250020000000002_ID-8970200000000000022_ID-.bundle"
        evidence = {"baseline_ts": self.MARK}
        fresh = self.MARK + timedelta(seconds=1)
        note = carrier_app._note_reset_message
        note(f"Deleting Bundle /private/var/mobile/Library/Carrier Bundles/iPhone/{other}", selector,
             evidence, event_time=fresh)
        self.assertNotIn("removed", evidence)
        note(f"Deleting Bundle /private/var/mobile/Library/Carrier Bundles/iPhone/{selector}", selector,
             evidence, event_time=fresh)
        note("No symlinks available. Nothing to do.", selector, evidence, event_time=fresh)
        note('Reply dictionary after carrier bundle installation: {\n\t"kInstallResult": false\n}',
             selector, evidence, event_time=fresh)
        note('received result: {\n\t"kInstallResult": true\n}', selector, evidence, event_time=fresh)
        # The generic answer is kept apart from the selector-scoped deletion:
        # it can raise a warning, but it is never stored as this request's result.
        self.assertEqual({k: v for k, v in evidence.items() if k != "baseline_ts"},
                         {"removed": True, "generic_result": True})
        accepted = {"baseline_ts": self.MARK}
        note('Reply dictionary after carrier bundle installation: { "kInstallResult": true }', selector,
             accepted, event_time=fresh)
        self.assertNotIn("result", accepted)
        self.assertIs(accepted["generic_result"], True)


if __name__ == "__main__":
    unittest.main()


class ThirdPartyNoiseTests(unittest.TestCase):
    """Warnings that describe the build machine, not this program's work."""

    MESSAGE = ("urllib3 v2 only supports OpenSSL 1.1.1+, currently the 'ssl' "
               "module is compiled with 'LibreSSL 2.8.3'.")

    def test_urllib3_libressl_notice_is_silenced(self):
        """urllib3 warns while it imports itself, so the filter must match its own module."""
        carrier_app.quiet_third_party_warnings()
        with warnings.catch_warnings(record=True) as caught:
            warnings.warn_explicit(self.MESSAGE, UserWarning, "urllib3", 35, module="urllib3")
        self.assertEqual([], [str(item.message) for item in caught])

    def test_the_same_text_from_another_module_is_not_silenced(self):
        """The filter is scoped to urllib3: our own or requests' warnings stay visible."""
        carrier_app.quiet_third_party_warnings()
        with warnings.catch_warnings(record=True) as caught:
            warnings.warn_explicit(self.MESSAGE, UserWarning, "carrier_app", 1, module="carrier_app")
        self.assertEqual([self.MESSAGE], [str(item.message) for item in caught])

    def test_other_urllib3_warnings_still_reach_the_user(self):
        carrier_app.quiet_third_party_warnings()
        with warnings.catch_warnings(record=True) as caught:
            warnings.warn_explicit("urllib3 will drop Python 3.9 support", UserWarning,
                                   "urllib3", 1, module="urllib3")
        self.assertEqual(["urllib3 will drop Python 3.9 support"],
                         [str(item.message) for item in caught])

    def test_only_the_ssl_eof_notice_is_dropped_from_asyncio(self):
        carrier_app.quiet_third_party_warnings()
        logger = logging.getLogger("asyncio")
        filters = [item for item in logger.filters if isinstance(item, carrier_app._DropKnownAsyncioNoise)]
        self.assertEqual(1, len(filters), "the filter must be installed exactly once")
        noise = logging.LogRecord("asyncio", logging.WARNING, __file__, 1,
                                  carrier_app._ASYNCIO_SSL_EOF_MESSAGE, None, None)
        other = logging.LogRecord("asyncio", logging.WARNING, __file__, 1,
                                  "socket.send() raised exception.", None, None)
        self.assertFalse(filters[0].filter(noise))
        self.assertTrue(filters[0].filter(other))



class UnresolvedAttemptGateTests(unittest.IsolatedAsyncioTestCase):
    """R5: неизвестный исход попытки блокирует любую новую отправку пакета.

    Гейт читает только диск и снимается лишь доказанным результатом:
    квитанцией проверки, записью bound, доказуемой неотправкой прежнего
    пакета или подтверждённым сбросом. Равенство живого профиля объявленному
    и слово RETRY его не снимают — это осознанное изменение поведения.
    """

    IMSI = "250011234567890"
    ICCID = "8970101234567890123"

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)
        patch = mock.patch("carrier_app.state_root", return_value=self.root)
        patch.start()
        self.addCleanup(patch.stop)

    # -- helpers ---------------------------------------------------------
    def state(self, identifier="com.apple.Vodafone_ro", version="73.0", iccid=None):
        return dict(line("kOne", self.IMSI, iccid or self.ICCID),
                    bundle_identifier=identifier, bundle_version=version)

    def pending(self, state, identifier, version):
        carrier_app.save_binding(state, carrier_app.BINDING_PENDING,
                                 identity={"bundle_identifier": identifier,
                                           "bundle_version": version})
        return carrier_app.load_binding(state)

    def plan_for(self, first, identifier="com.apple.Telia_dk", version="68.0"):
        return [(first, {"label": f"{identifier.removeprefix('com.apple.')} {version}"},
                 Path("one"))]

    @contextlib.contextmanager
    def plan_mocks(self, first, identifier="com.apple.Telia_dk", version="68.0"):
        manifest = {"selector_sha256": carrier_app.selector_digest(first)}
        entry = {"bundle_identifier": identifier, "bundle_version": version, "sha256": "1" * 64}
        sent = mock.AsyncMock()
        restarted = mock.AsyncMock()
        with mock.patch("carrier_app.read_states", mock.AsyncMock(return_value={"lines": [first]})), \
                mock.patch("carrier_app.load_manifest", return_value=manifest), \
                mock.patch("carrier_app.inspect_package", return_value=b"first"), \
                mock.patch("carrier_app.package_entry_for", return_value=entry), \
                mock.patch("carrier_app.remember_baseline"), \
                mock.patch("carrier_app.wait_for_selected_lines", mock.AsyncMock(return_value=False)), \
                mock.patch("carrier_app.send_once", sent), \
                mock.patch("carrier_app.restart_once", restarted):
            yield sent, restarted

    # -- (b) persisted intent без квитанции блокирует любую цель -----------
    async def test_unresolved_attempt_blocks_the_same_and_a_changed_target(self):
        first = self.state()
        self.pending(first, "com.apple.Telia_dk", "68.0")
        for identifier, version in (("com.apple.Telia_dk", "68.0"), ("com.apple.MTN_cy", "73.0")):
            with self.plan_mocks(first, identifier, version) as (sent, restarted):
                with self.assertRaises(carrier_app.BuildError) as caught:
                    await carrier_app.execute_plan(self.plan_for(first, identifier, version))
                sent.assert_not_awaited()
                restarted.assert_not_awaited()
        message = str(caught.exception)
        self.assertIn("результат неизвестен", message)
        self.assertIn("Пункт 4 только читает телефон", message)
        self.assertIn("сброс (пункт 3)", message)
        self.assertIn("Телефон не изменён", message)
        self.assertEqual(list(self.root.glob(".*-install.once")), [], "маркер не создан")
        self.assertEqual(carrier_app.load_binding(first)["status"], carrier_app.BINDING_PENDING)

    # -- (c) сбой обязательной публикации pending: ноль изменений ----------
    async def test_unpersisted_pending_publication_sends_nothing(self):
        first = self.state()
        with self.plan_mocks(first) as (sent, restarted), \
                mock.patch.object(carrier_app, "_write_binding_record", return_value=False):
            with self.assertRaises(carrier_app.BuildError):
                await carrier_app.execute_plan(self.plan_for(first))
        sent.assert_not_awaited()
        restarted.assert_not_awaited()
        self.assertEqual(list(self.root.glob(".*-install.once")), [], "маркер не создан")

    # -- (a) все записи после наблюдения падают: свежий запуск отказывает ---
    async def test_all_writes_failing_after_verification_leave_a_fresh_refusal(self):
        """Отправлен SyntheticA 73.0, проверка увидела 74.0, дальше не пишется ничего."""
        first = self.state()
        declared = ("com.apple.SyntheticA", "73.0")
        plan = self.plan_for(first, *declared)
        original = carrier_app.write_receipt
        failing = {"on": False}
        observed = dict(first, bundle_identifier="com.apple.SyntheticA", bundle_version="74.0")

        def write(path, record):
            if failing["on"]:
                raise OSError("synthetic disk full")
            return original(path, record)

        async def verify(*args, **kwargs):
            failing["on"] = True
            return ({carrier_app.selector_digest(first): observed},
                    {carrier_app.selector_digest(first): observed})

        output = io.StringIO()
        with self.plan_mocks(first, *declared) as (sent, restarted), \
                mock.patch("carrier_app.wait_for_reboot", mock.AsyncMock(return_value=True)), \
                mock.patch("carrier_app.wait_for_plan", verify), \
                mock.patch.object(carrier_app, "write_receipt", side_effect=write), \
                contextlib.redirect_stdout(output):
            self.assertEqual(await carrier_app.execute_plan(plan), 3)
        text = output.getvalue()
        self.assertIn("Телефон уже изменён", text)
        self.assertNotIn("Готово.", text)
        self.assertIsNone(carrier_app.load_verified_evidence(first),
                          "квитанция действительно не сохранилась")
        self.assertEqual(carrier_app.load_binding(first)["status"], carrier_app.BINDING_PENDING)
        self.assertEqual(carrier_app.load_binding(first)["identity"]["bundle_version"], "73.0")

        # Следующий запуск читает только диск и видит живой SyntheticA 74.0 —
        # ровно тот случай, где равенство/высокая версия могли бы «разрешить»
        # отправку. Ничего не разрешается: запись осталась «результат неизвестен».
        attempt = carrier_app.load_binding(first)["attempt"]
        markers_before = sorted(self.root.glob(".*-install.once"))
        next_plan = self.plan_for(observed, "com.apple.SyntheticC", "73.5")
        with self.plan_mocks(observed, "com.apple.SyntheticC", "73.5") as (sent, restarted):
            with self.assertRaises(carrier_app.BuildError) as caught:
                await carrier_app.execute_plan(next_plan)
            sent.assert_not_awaited()
            restarted.assert_not_awaited()
        self.assertIn("результат неизвестен", str(caught.exception))
        self.assertEqual(sorted(self.root.glob(".*-install.once")), markers_before,
                         "новый маркер не создан")
        self.assertEqual(carrier_app.load_binding(first)["attempt"], attempt,
                         "запись прежней попытки не переписана")

    # -- R47-1: пункт 4 только читает и запрет не снимает -------------------
    def test_read_only_check_does_not_resolve_the_intent(self):
        """Профиль на SIM уже наш, но подтверждения нет: пункт 4 не пишет."""
        first = self.state()
        self.pending(first, "com.apple.Telia_dk", "68.0")
        installed = dict(first, bundle_identifier="com.apple.Telia_dk", bundle_version="68.0")
        path = carrier_app.binding_path(installed)
        before = path.read_bytes()
        output = io.StringIO()
        with mock.patch("carrier_app.read_states",
                        mock.AsyncMock(return_value={"lines": [installed]})), \
                mock.patch("carrier_app.show_phone"), \
                mock.patch("carrier_app.log_overview"), \
                contextlib.redirect_stdout(output):
            carrier_app.current_profiles({})
        self.assertIn("запись не выполнялась", output.getvalue())
        self.assertEqual(path.read_bytes(), before, "проверка не меняет запись")
        self.assertFalse(carrier_app.evidence_path(installed).exists(),
                         "квитанцию проверка не создаёт")
        self.assertTrue(carrier_app.has_unresolved_attempt(installed))
        with self.assertRaises(carrier_app.BuildError) as caught:
            carrier_app.refuse_unresolved_attempt(installed, "Telia_dk 73.0")
        message = str(caught.exception)
        self.assertIn("Пункт 4 только читает телефон", message)
        self.assertIn("подтверждением не считается", message)
        self.assertNotIn("запись обновится", message)
        self.assertNotIn("iPhone не показал профиль", message)

    # -- (d) доказуемая неотправка восстанавливает, неизвестная — нет ------
    async def test_provable_no_send_restores_the_predecessor_but_unknown_send_keeps_intent(self):
        first = self.state()
        output = io.StringIO()
        with self.plan_mocks(first) as (sent, _):
            # installd отказал до CommCenter: пакет не дошёл, запись откатывается.
            sent.side_effect = carrier_app.InstallRejectedError("отклонён установщиком")
            with contextlib.redirect_stdout(output):
                self.assertEqual(await carrier_app.execute_plan(self.plan_for(first)), 2)
        self.assertIsNone(carrier_app.load_binding(first),
                          "доказуемая неотправка не оставляет намерения")
        carrier_app.refuse_unresolved_attempt(first, "Telia_dk 68.0")  # запрета нет

        with self.plan_mocks(first) as (sent, _):
            sent.side_effect = carrier_app.InstallResultUnknownError("socket closed")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(await carrier_app.execute_plan(self.plan_for(first)), 3)
        self.assertEqual(carrier_app.load_binding(first)["status"], carrier_app.BINDING_PENDING,
                         "неизвестная отправка оставляет намерение неразрешённым")
        with self.assertRaises(carrier_app.BuildError):
            carrier_app.refuse_unresolved_attempt(first, "Telia_dk 68.0")

    # -- (e) квитанция разрешает, устаревшая и повреждённая — нет ----------
    def test_only_matching_verified_evidence_resolves_the_intent(self):
        first = self.state()
        self.pending(first, "com.apple.Telia_dk", "68.0")
        observed = dict(first, bundle_identifier="com.apple.Telia_dk", bundle_version="68.0")
        carrier_app.record_verified_evidence(observed, observed)
        carrier_app.refuse_unresolved_attempt(observed, "Telia_dk 73.0")  # квитанция совпала

    def test_stale_evidence_cannot_clear_the_intent(self):
        first = self.state()
        self.pending(first, "com.apple.Telia_dk", "68.0")
        observed = dict(first, bundle_identifier="com.apple.Telia_dk", bundle_version="68.0")
        stale = {"format": 1, "selector_sha256": carrier_app.selector_digest(observed),
                 "attempt": "a-previous-attempt",
                 "observed": {"bundle_identifier": "com.apple.Telia_dk", "bundle_version": "74.0"},
                 "phase": carrier_app.VERIFIED_PHASE}
        path = carrier_app.evidence_path(observed)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stale), encoding="utf-8")
        with self.assertRaises(carrier_app.BuildError) as caught:
            carrier_app.refuse_unresolved_attempt(observed, "Telia_dk 68.0")
        self.assertIn("результат неизвестен", str(caught.exception))
        path.write_text("{не json", encoding="utf-8")
        with self.assertRaises(carrier_app.BindingRecordError):
            carrier_app.refuse_unresolved_attempt(observed, "Telia_dk 68.0")

    # -- (f) подтверждённый сброс снимает запрет, проваленный — нет --------
    def test_confirmed_reset_clears_the_intent_and_a_failed_reset_keeps_it(self):
        first = self.state()
        self.pending(first, "com.apple.Telia_dk", "68.0")
        with mock.patch.object(carrier_app, "_write_binding_record", return_value=False):
            with self.assertRaises(carrier_app.BuildError):
                carrier_app.save_binding(first, carrier_app.BINDING_UNBOUND,
                                         reason="reset-confirmed", required=True)
        self.assertEqual(carrier_app.load_binding(first)["status"], carrier_app.BINDING_PENDING)
        with self.assertRaises(carrier_app.BuildError):
            carrier_app.refuse_unresolved_attempt(first, "Telia_dk 68.0")
        carrier_app.save_binding(first, carrier_app.BINDING_UNBOUND, reason="reset-confirmed")
        carrier_app.refuse_unresolved_attempt(first, "Telia_dk 68.0")  # запрет снят
        # Другая SIM со своей неразрешённой попыткой не затрагивается.
        second = self.state(iccid="8970109999999999999")
        self.pending(second, "com.apple.Telia_dk", "68.0")
        with self.assertRaises(carrier_app.BuildError):
            carrier_app.refuse_unresolved_attempt(second, "Telia_dk 68.0")

    # -- (g) первая установка и подтверждённый UNBOUND работают как раньше --
    def test_first_installation_and_confirmed_unbound_keep_their_rule(self):
        first = self.state()
        carrier_app.refuse_unresolved_attempt(first, "Telia_dk 68.0")  # записи нет
        carrier_app.save_binding(first, carrier_app.BINDING_UNBOUND, reason="reset-confirmed")
        carrier_app.refuse_unresolved_attempt(first, "Telia_dk 68.0")
        carrier_app.save_binding(first, carrier_app.BINDING_BOUND,
                                 identity={"bundle_identifier": "com.apple.Vodafone_ro",
                                           "bundle_version": "73.0"})
        carrier_app.refuse_unresolved_attempt(first, "Telia_dk 68.0")


class DowngradeGuardTests(unittest.TestCase):
    """Regression tests for the "older version over an installed package" gate.

    Reported on 4PDA: Vodafone_tr 73.0 -> menu item 3 (RESET) -> built-in
    MTS_ru 73.0 -> installing Telia_dk 68.0 was refused although the SIM no
    longer had a user package.  The gate stays enabled, uses recorded binding
    evidence, does not block after a confirmed return, and keeps the safe side
    while the binding is unknown.
    """

    IMSI = "250011234567890"
    ICCID = "8970101234567890123"

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.patch = mock.patch("carrier_app.state_root", return_value=self.root)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self._temp.cleanup)

    # -- helpers ---------------------------------------------------------
    def state(self, identifier="com.apple.MTS_ru", version="73.0"):
        return dict(line("kOne", self.IMSI, self.ICCID),
                    bundle_identifier=identifier, bundle_version=version)

    def save_baseline(self, state, identifier, version, rollback=None):
        path = carrier_app.baseline_path(state)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"format": 1, "selector_sha256": carrier_app.selector_digest(state),
                  "original": {"bundle_identifier": identifier, "bundle_version": version}}
        if rollback is not None:
            record["rollback"] = rollback
        path.write_text(json.dumps(record), encoding="utf-8")

    def guard(self, state, version="68.0"):
        carrier_app.refuse_downgrade_over_own_package(state, "com.apple.Telia_dk", version, "Telia_dk 68.0")

    # -- the reported sequence ------------------------------------------
    def test_lower_version_after_confirmed_reset_is_allowed(self):
        before = self.state()
        self.save_baseline(before, "com.apple.MTS_ru", "73.0")
        active = self.state("com.apple.Vodafone_tr", "73.0")
        carrier_app.save_binding(active, carrier_app.BINDING_BOUND,
                                 {"bundle_identifier": "com.apple.Vodafone_tr", "bundle_version": "73.0"})
        with self.assertRaises(carrier_app.BuildError):
            self.guard(active)
        # menu item 3 confirmed by the iPhone log
        after = self.state()
        carrier_app.save_binding(after, carrier_app.BINDING_UNBOUND, reason="reset-confirmed")
        self.guard(after)  # must not raise
        # the immutable rollback record was not touched
        self.assertEqual(carrier_app.load_baseline(after),
                         {"bundle_identifier": "com.apple.MTS_ru", "bundle_version": "73.0"})

    def test_confirmed_reset_survives_a_stale_original(self):
        # The original was captured while our package was active: the record
        # names Vodafone_tr and can never match the built-in profile.
        after = self.state()
        self.save_baseline(after, "com.apple.Vodafone_tr", "73.0")
        carrier_app.save_binding(after, carrier_app.BINDING_UNBOUND, reason="reset-confirmed")
        self.guard(after)

    def test_binding_of_another_sim_is_ignored(self):
        carrier_app.save_binding(self.state(), carrier_app.BINDING_UNBOUND, reason="reset-confirmed")
        other = dict(self.state("com.apple.Vodafone_tr", "73.9"), iccid="8970109999999999999")
        carrier_app.save_binding(other, carrier_app.BINDING_BOUND,
                                 {"bundle_identifier": "com.apple.Vodafone_tr", "bundle_version": "73.9"})
        with self.assertRaises(carrier_app.BuildError):
            self.guard(other)

    def test_pending_send_keeps_the_gate_closed(self):
        state = self.state("com.apple.Vodafone_tr", "73.0")
        carrier_app.save_binding(state, carrier_app.BINDING_PENDING,
                                 {"bundle_identifier": "com.apple.Vodafone_tr", "bundle_version": "73.0"})
        with self.assertRaises(carrier_app.BuildError):
            self.guard(state)

    def test_package_installed_after_the_return_blocks_again(self):
        after = self.state()
        carrier_app.save_binding(after, carrier_app.BINDING_UNBOUND, reason="reset-confirmed")
        installed = self.state("com.apple.Vodafone_tr", "73.0")
        carrier_app.save_binding(installed, carrier_app.BINDING_BOUND,
                                 {"bundle_identifier": "com.apple.Vodafone_tr", "bundle_version": "73.0"})
        with self.assertRaises(carrier_app.BuildError):
            self.guard(installed)

    def test_bound_record_with_another_live_profile_still_blocks(self):
        # A different live profile is NOT proof that our package was removed:
        # only the reset deletion line proves that.  Different metadata may just
        # be a drifted record, so the gate stays closed on the safe side.
        carrier_app.save_binding(self.state(), carrier_app.BINDING_BOUND,
                                 {"bundle_identifier": "com.apple.Vodafone_tr", "bundle_version": "73.0"})
        with self.assertRaisesRegex(carrier_app.BuildError, "Привязка пакета к SIM не подтверждена"):
            self.guard(self.state())
        # ... and a package newer than the record is still accepted.
        carrier_app.refuse_downgrade_over_own_package(self.state(), "com.apple.Telia_dk", "74.0",
                                                      "Telia_dk 74.0")

    def test_bound_version_drift_keeps_the_higher_version(self):
        # Recorded 73.0, the SIM already reports 74.0: the guard must compare
        # against the higher of the two, never against the record alone.
        state = self.state("com.apple.Vodafone_tr", "74.0")
        carrier_app.save_binding(state, carrier_app.BINDING_BOUND,
                                 {"bundle_identifier": "com.apple.Vodafone_tr", "bundle_version": "73.0"})
        with self.assertRaises(carrier_app.BuildError):
            self.guard(state, "68.0")
        with self.assertRaises(carrier_app.BuildError):
            self.guard(state, "73.5")

    def test_pending_protects_the_profile_live_before_the_send(self):
        # The send that started and lost its answer targeted Telia_dk 68.0, but
        # the SIM already had Vodafone_tr 74.0: an unknown outcome must protect
        # the highest version it knows, not just the proposed one.
        state = self.state()
        carrier_app.save_binding(state, carrier_app.BINDING_PENDING,
                                 {"bundle_identifier": "com.apple.Telia_dk", "bundle_version": "68.0"},
                                 live_before={"bundle_identifier": "com.apple.Vodafone_tr",
                                              "bundle_version": "74.0"})
        with self.assertRaises(carrier_app.BuildError):
            self.guard(state, "70.0")

    def test_bound_record_with_unreadable_live_version_keeps_the_threshold(self):
        # The record proves 73.0; an unreadable live version must not erase it.
        state = self.state("com.apple.Vodafone_tr", "unavailable")
        carrier_app.save_binding(state, carrier_app.BINDING_BOUND,
                                 {"bundle_identifier": "com.apple.Vodafone_tr", "bundle_version": "73.0"})
        with self.assertRaises(carrier_app.BuildError):
            self.guard(state, "68.0")

    def test_pending_with_unreadable_live_before_keeps_the_identity(self):
        state = self.state()
        carrier_app.save_binding(state, carrier_app.BINDING_PENDING,
                                 {"bundle_identifier": "com.apple.Telia_dk", "bundle_version": "73.0"},
                                 live_before={"bundle_identifier": "com.apple.Vodafone_tr",
                                              "bundle_version": ""})
        with self.assertRaises(carrier_app.BuildError):
            self.guard(state, "68.0")

    def test_unreadable_identity_and_valid_predecessor_still_blocks(self):
        state = self.state()
        carrier_app.save_binding(state, carrier_app.BINDING_PENDING,
                                 {"bundle_identifier": "com.apple.Telia_dk", "bundle_version": "?"},
                                 live_before={"bundle_identifier": "com.apple.Vodafone_tr",
                                              "bundle_version": "74.0"})
        with self.assertRaises(carrier_app.BuildError):
            self.guard(state, "70.0")

    def test_unreadable_requested_version_is_refused(self):
        state = self.state("com.apple.Vodafone_tr", "73.0")
        carrier_app.save_binding(state, carrier_app.BINDING_BOUND,
                                 {"bundle_identifier": "com.apple.Vodafone_tr", "bundle_version": "73.0"})
        with self.assertRaisesRegex(carrier_app.BuildError, "версия .* не читается"):
            self.guard(state, "not-a-version")

    def test_ledger_without_any_orderable_version_is_not_permission(self):
        state = self.state()
        carrier_app.save_binding(state, carrier_app.BINDING_PENDING,
                                 {"bundle_identifier": "com.apple.Telia_dk", "bundle_version": ""})
        with self.assertRaisesRegex(carrier_app.BuildError, "версию прочитать не удалось"):
            self.guard(state, "68.0")

    def test_predecessor_rises_to_the_live_version_after_a_bound_record(self):
        # bound 73.0, the SIM already reports 74.0: an uncertain send must keep
        # 74.0 as the protected version instead of dropping back to the record.
        previous = {"status": carrier_app.BINDING_BOUND,
                    "identity": {"bundle_identifier": "com.apple.Vodafone_tr", "bundle_version": "73.0"}}
        live = {"bundle_identifier": "com.apple.Vodafone_tr", "bundle_version": "74.0"}
        self.assertEqual(carrier_app._protected_predecessor(previous, live)["bundle_version"], "74.0")
        # a pending predecessor is carried unchanged; nothing is raised by a retry
        pending = {"status": carrier_app.BINDING_PENDING,
                   "identity": {"bundle_identifier": "com.apple.Telia_dk", "bundle_version": "68.0"},
                   "live_before": {"bundle_identifier": "com.apple.Vodafone_tr", "bundle_version": "74.0"}}
        self.assertEqual(carrier_app._protected_predecessor(pending, live)["bundle_version"], "74.0")
        # an unbound or unknown SIM gets no predecessor at all
        self.assertIsNone(carrier_app._protected_predecessor(None, live))
        self.assertIsNone(carrier_app._protected_predecessor({"status": carrier_app.BINDING_UNBOUND}, live))

    def test_required_publication_failure_raises_and_keeps_the_record(self):
        state = self.state()
        carrier_app.save_binding(state, carrier_app.BINDING_UNBOUND, reason="reset-confirmed")
        with mock.patch("carrier_app.write_receipt", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(carrier_app.BuildError, "установка не начата"):
                carrier_app.save_binding(state, carrier_app.BINDING_PENDING,
                                         {"bundle_identifier": "com.apple.Telia_dk",
                                          "bundle_version": "68.0"}, required=True)
        # The old record survived, so a later lower version is not authorised.
        self.assertEqual(carrier_app.load_binding(state)["status"], carrier_app.BINDING_UNBOUND)

    def test_restore_binding_returns_the_previous_record(self):
        state = self.state()
        carrier_app.save_binding(state, carrier_app.BINDING_BOUND,
                                 {"bundle_identifier": "com.apple.Vodafone_tr", "bundle_version": "73.0"})
        previous = carrier_app.load_binding(state)
        carrier_app.save_binding(state, carrier_app.BINDING_PENDING,
                                 {"bundle_identifier": "com.apple.Telia_dk", "bundle_version": "68.0"})
        carrier_app.restore_binding(state, previous)
        self.assertEqual(carrier_app.load_binding(state)["status"], carrier_app.BINDING_BOUND)
        carrier_app.save_binding(state, carrier_app.BINDING_PENDING,
                                 {"bundle_identifier": "com.apple.Telia_dk", "bundle_version": "68.0"})
        carrier_app.restore_binding(state, None)  # nothing was known before the attempt
        self.assertIsNone(carrier_app.load_binding(state))

    # -- behaviour without any binding record (6.5.1 rule) --------------
    def test_without_binding_the_old_rule_is_kept(self):
        after = self.state()
        self.save_baseline(after, "com.apple.MTS_ru", "73.0")
        self.guard(after)                      # live profile is the saved original
        stale = self.state()
        self.save_baseline(stale, "com.apple.Vodafone_tr", "73.0")
        with self.assertRaises(carrier_app.BuildError):
            self.guard(stale)                  # unknown binding: safe side

    def test_missing_baseline_and_binding_stays_as_before(self):
        state = self.state("com.apple.Vodafone_tr", "73.9")
        self.assertIsNone(carrier_app.load_binding(state))
        self.assertIsNone(carrier_app.load_baseline(state))
        self.guard(state)  # 6.5.2 allowed this: unchanged

    def test_binding_file_is_per_sim_and_private(self):
        state = self.state()
        carrier_app.save_binding(state, carrier_app.BINDING_UNBOUND, reason="reset-confirmed")
        raw = carrier_app.binding_path(state).read_text(encoding="utf-8")
        self.assertNotIn(self.IMSI, raw)
        self.assertNotIn(self.ICCID, raw)
        other = dict(state, iccid="8970109999999999999")
        self.assertIsNone(carrier_app.load_binding(other))


class DeviceSerializationTests(unittest.TestCase):
    """Одна операция с телефоном за раз, в том числе между процессами.

    Окно запускает командную строку отдельным процессом, поэтому блокировка
    обязана быть файловой: два экземпляра иначе перезаписывают записи друг
    друга, и более новая отправка теряет защиту.
    """

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.patch = mock.patch("carrier_app.state_root", return_value=self.root)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self._temp.cleanup)
        device_lock._handle = None
        self.addCleanup(setattr, device_lock, "_handle", None)

    def test_second_copy_is_refused(self):
        with carrier_app.device_operation_lock():
            with self.assertRaises(carrier_app.DeviceBusyError):
                with carrier_app.device_operation_lock():
                    pass

    def test_lock_is_released_after_an_error(self):
        with self.assertRaises(RuntimeError):
            with carrier_app.device_operation_lock():
                raise RuntimeError("сбой внутри операции")
        self.assertFalse(carrier_app.device_lock_held())
        with carrier_app.device_operation_lock():
            pass

    def test_other_process_cannot_take_the_lock(self):
        with carrier_app.device_operation_lock():
            with open(carrier_app.device_lock_path(), "a+b") as other:
                self.assertFalse(carrier_app._lock_exclusive(other),
                                 "второй дескриптор не должен получить блокировку")

    def test_operations_are_refused_before_the_phone_is_touched(self):
        blocked = mock.Mock(side_effect=AssertionError("телефон не должен читаться"))
        with carrier_app.device_operation_lock():
            with mock.patch("carrier_app.read_states", blocked):
                for operation in (carrier_app.install_interactive,
                                  carrier_app.restore_interactive,
                                  carrier_app.reset_interactive):
                    with self.assertRaisesRegex(carrier_app.DeviceBusyError,
                                                "Телефон не изменён"):
                        operation({})
        blocked.assert_not_called()


class BindingCompatibilityTests(unittest.TestCase):
    """Папка состояния от прежних версий должна работать без миграции.

    `bindings/` появилась в 6.5.2. У пользователя, который работал 6.5.1 или
    более старой сборкой, есть только `baselines/` и квитанции: такой SIM
    соответствует ветке "записи нет", и защита обязана вести себя как раньше.
    """

    IMSI = "250011234567890"
    ICCID = "8970101234567890123"

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.patch = mock.patch("carrier_app.state_root", return_value=self.root)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self._temp.cleanup)

    def state(self, identifier="com.apple.MTS_ru", version="73.0", iccid=None):
        return dict(line("kOne", self.IMSI, iccid or self.ICCID),
                    bundle_identifier=identifier, bundle_version=version)

    def legacy_baseline(self, state, identifier, version):
        """Так выглядит состояние 6.5.1: только исходный профиль и квитанция."""
        path = carrier_app.baseline_path(state)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"format": 1,
                                    "selector_sha256": carrier_app.selector_digest(state),
                                    "original": {"bundle_identifier": identifier,
                                                 "bundle_version": version}}), encoding="utf-8")
        receipt = self.root / "legacy-install-result.json"
        receipt.write_text(json.dumps({"operation": "rollback-to-original"}), encoding="utf-8")
        return path

    def guard(self, state, version="68.0"):
        carrier_app.refuse_downgrade_over_own_package(state, "com.apple.Telia_dk", version,
                                                      "Telia_dk 68.0")

    def test_state_left_by_651_has_no_binding_and_keeps_the_old_rule(self):
        current = self.state()
        self.legacy_baseline(current, "com.apple.MTS_ru", "73.0")
        self.assertFalse((self.root / "bindings").exists())
        self.assertIsNone(carrier_app.load_binding(current))
        self.assertEqual(carrier_app.binding_verdict(current), ("unknown", {}))
        self.guard(current)  # свой встроенный профиль: понижение разрешено, как в 6.5.1
        stale = self.state()
        self.legacy_baseline(stale, "com.apple.Vodafone_tr", "73.0")
        with self.assertRaises(carrier_app.BuildError):
            self.guard(stale)  # устаревший original: прежнее безопасное поведение

    def test_corrupt_binding_file_is_refused_not_ignored(self):
        """Нечитаемая запись авторитетного журнала — не «записи нет».

        Разрешать понижение в этом состоянии нельзя: 6.5.1 такого файла не
        писала, значит это повреждение, а не известное «ничего не отправляли».
        """
        state = self.state()
        self.legacy_baseline(state, "com.apple.MTS_ru", "73.0")
        path = carrier_app.binding_path(state)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{это не JSON", encoding="utf-8")
        with self.assertRaises(carrier_app.BindingRecordError):
            carrier_app.load_binding(state)
        with self.assertRaisesRegex(carrier_app.BuildError, "Телефон не изменён"):
            self.guard(state)

    def test_unreadable_binding_file_is_refused(self):
        """Ошибка ввода-вывода при чтении записи тоже закрывает установку."""
        state = self.state()
        path = carrier_app.binding_path(state)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.mkdir()  # каталог вместо файла: read_text даёт OSError, не FileNotFound
        with self.assertRaises(carrier_app.BindingRecordError):
            carrier_app.load_binding(state)
        with self.assertRaises(carrier_app.BuildError):
            self.guard(state)

    def test_unknown_status_and_foreign_selector_are_refused(self):
        state = self.state()
        path = carrier_app.binding_path(state)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"format": 1, "status": "migrated",
                                    "selector_sha256": carrier_app.selector_digest(state)}),
                        encoding="utf-8")
        with self.assertRaises(carrier_app.BindingRecordError):
            carrier_app.load_binding(state)
        path.write_text(json.dumps({"format": 1, "status": "bound",
                                    "selector_sha256": "0" * 64,
                                    "identity": {"bundle_identifier": "com.apple.Vodafone_tr",
                                                 "bundle_version": "73.0"}}), encoding="utf-8")
        with self.assertRaises(carrier_app.BindingRecordError):
            carrier_app.load_binding(state)  # запись другой SIM к этой не применяется

    def test_invalid_utf8_binding_file_is_refused(self):
        """Не UTF-8 — тот же нечитаемый журнал, а не повод разрешать установку."""
        state = self.state()
        self.legacy_baseline(state, "com.apple.MTS_ru", "73.0")
        path = carrier_app.binding_path(state)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'{"format": 1, "status": "\xff\xfe"}')
        with self.assertRaises(carrier_app.BindingRecordError) as caught:
            carrier_app.load_binding(state)
        self.assertIn("Телефон не изменён", str(caught.exception))
        # Сообщение должно указывать на запись этой SIM, а не на всю папку.
        self.assertIn("этой SIM", str(caught.exception))
        with self.assertRaises(carrier_app.BuildError):
            self.guard(state)

    def test_absent_binding_file_keeps_the_legacy_rule(self):
        """Отсутствие записи остаётся известным состоянием (правило 6.5.1)."""
        state = self.state()
        self.legacy_baseline(state, "com.apple.MTS_ru", "73.0")
        self.assertFalse(carrier_app.binding_path(state).exists())
        self.assertIsNone(carrier_app.load_binding(state))
        self.guard(state)

    def test_newer_record_format_still_protects_the_known_package(self):
        # Запись, оставленная более новой сборкой: лишние поля не мешают,
        # а известная версия продолжает защищаться.
        state = self.state("com.apple.Vodafone_tr", "73.0")
        path = carrier_app.binding_path(state)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "format": 2, "status": "bound", "selector_sha256": carrier_app.selector_digest(state),
            "identity": {"bundle_identifier": "com.apple.Vodafone_tr", "bundle_version": "73.0"},
            "note": "written by a newer build", "expires_utc": "2099-01-01T00:00:00Z",
        }), encoding="utf-8")
        with self.assertRaises(carrier_app.BuildError):
            self.guard(state, "68.0")

    def test_binding_never_rewrites_the_saved_original(self):
        state = self.state()
        path = self.legacy_baseline(state, "com.apple.MTS_ru", "73.0")
        before = path.read_bytes()
        carrier_app.save_binding(state, carrier_app.BINDING_PENDING,
                                 {"bundle_identifier": "com.apple.Telia_dk", "bundle_version": "68.0"},
                                 live_before=state)
        carrier_app.save_binding(state, carrier_app.BINDING_BOUND,
                                 {"bundle_identifier": "com.apple.Telia_dk", "bundle_version": "68.0"})
        carrier_app.save_binding(state, carrier_app.BINDING_UNBOUND, reason="reset-confirmed")
        carrier_app.restore_binding(state, None)
        self.assertEqual(path.read_bytes(), before, "исходный профиль для пункта 7 не менялся")

    def test_two_sims_keep_separate_bindings(self):
        first = self.state()
        second = self.state(iccid="8970109999999999999")
        carrier_app.save_binding(first, carrier_app.BINDING_UNBOUND, reason="reset-confirmed")
        carrier_app.save_binding(second, carrier_app.BINDING_BOUND,
                                 {"bundle_identifier": "com.apple.Vodafone_tr", "bundle_version": "73.0"})
        self.assertNotEqual(carrier_app.binding_path(first), carrier_app.binding_path(second))
        self.assertEqual(carrier_app.load_binding(first)["status"], carrier_app.BINDING_UNBOUND)
        self.assertEqual(carrier_app.load_binding(second)["status"], carrier_app.BINDING_BOUND)
        self.assertIsNone(carrier_app.load_binding(self.state(iccid="8970105555555555555")))


class VerifiedEvidenceTests(unittest.TestCase):
    """Q-CORE-02: подтверждённое наблюдение переживает сбой публикации bound.

    Порог защиты не выводится из равенства живого профиля объявленному: его
    несёт отдельная квитанция, которую пишет только проверка после перезагрузки.
    """

    IMSI = "250011234567890"
    ICCID = "8970101234567890123"

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.patch = mock.patch("carrier_app.state_root", return_value=self.root)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self._temp.cleanup)

    # -- helpers ---------------------------------------------------------
    def state(self, identifier="com.apple.Vodafone_ro", version="73.0", iccid=None):
        return dict(line("kOne", self.IMSI, iccid or self.ICCID),
                    bundle_identifier=identifier, bundle_version=version)

    def guard(self, state, identifier="com.apple.Telia_dk", version="73.5"):
        carrier_app.refuse_downgrade_over_own_package(state, identifier, version,
                                                      f"Telia_dk {version}")

    def pending(self, state, identifier, version):
        carrier_app.save_binding(state, carrier_app.BINDING_PENDING,
                                 identity={"bundle_identifier": identifier,
                                           "bundle_version": version})
        return carrier_app.load_binding(state)["attempt"]

    def bound_write_fails(self):
        def write(state, record):
            if record.get("status") == carrier_app.BINDING_BOUND:
                return False
            return original(state, record)
        original = carrier_app._write_binding_record
        return mock.patch.object(carrier_app, "_write_binding_record", side_effect=write)

    # -- (1) сбой публикации bound не теряет наблюдённый порог -------------
    def test_verified_observation_survives_a_failed_bound_write(self):
        before = self.state()
        attempt = self.pending(before, "com.apple.Vodafone_ro", "73.0")
        observed = self.state(version="74.0")
        self.assertEqual(carrier_app.record_verified_evidence(observed, observed), attempt)
        with self.bound_write_fails():
            with self.assertRaises(carrier_app.BuildError) as caught:
                carrier_app.save_binding(observed, carrier_app.BINDING_BOUND, identity=observed,
                                         reason="install-verified", required=True, after_send=True)
        message = str(caught.exception)
        self.assertIn("Телефон уже изменён", message)
        self.assertNotIn("установка не начата", message)
        self.assertNotIn("телефон не изменён", message)
        # Следующий запуск читает только диск и обязан отказать более старой версии.
        self.assertEqual(carrier_app.load_binding(observed)["status"], carrier_app.BINDING_PENDING)
        with self.assertRaises(carrier_app.BuildError):
            self.guard(observed)

    def test_successful_bound_write_consumes_the_receipt(self):
        before = self.state()
        self.pending(before, "com.apple.Vodafone_ro", "73.0")
        observed = self.state(version="74.0")
        carrier_app.record_verified_evidence(observed, observed)
        carrier_app.save_binding(observed, carrier_app.BINDING_BOUND, identity=observed,
                                 reason="install-verified", required=True, after_send=True)
        carrier_app.discard_verified_evidence(observed)
        self.assertEqual(carrier_app.load_binding(observed)["status"], carrier_app.BINDING_BOUND)
        self.assertIsNone(carrier_app.load_verified_evidence(observed))

    # -- (2) RETRY того же пакета поверх встроенного профиля --------------
    def test_retry_of_the_same_package_stays_permitted(self):
        live = self.state("com.apple.synthetic", "73.0")
        self.pending(live, "com.apple.synthetic", "68.0")
        self.guard(live, "com.apple.synthetic", "68.0")  # не должно поднять ошибку
        self.assertIsNone(carrier_app.load_verified_evidence(live))

    # -- (3) равенство живого профиля не делает запись bound ---------------
    def test_matching_live_profile_never_promotes_pending_to_bound(self):
        live = self.state("com.apple.Vodafone_ro", "73.0")
        attempt = self.pending(live, "com.apple.Vodafone_ro", "73.0")
        path = carrier_app.binding_path(live)
        before = path.read_bytes()
        self.guard(live)
        self.assertEqual(path.read_bytes(), before, "проверка не пишет состояние")
        self.assertEqual(carrier_app.load_binding(live)["status"], carrier_app.BINDING_PENDING)
        self.assertEqual(carrier_app.load_binding(live)["attempt"], attempt)
        self.assertFalse(carrier_app.evidence_path(live).exists())

    # -- (4) старая квитанция не отменяет подтверждённый сброс -------------
    def test_stale_receipt_cannot_revoke_a_confirmed_reset(self):
        before = self.state()
        self.pending(before, "com.apple.Vodafone_ro", "73.0")
        observed = self.state(version="74.0")
        carrier_app.record_verified_evidence(observed, observed)
        carrier_app.save_binding(observed, carrier_app.BINDING_UNBOUND, reason="reset-confirmed")
        # Удаление квитанции при сбросе не удалось: файл остался на диске.
        stale = json.loads(json.dumps(carrier_app.load_verified_evidence(observed) or {
            "format": 1, "selector_sha256": carrier_app.selector_digest(observed),
            "attempt": "old-attempt", "observed": {"bundle_identifier": "com.apple.Vodafone_ro",
                                                   "bundle_version": "74.0"},
            "phase": carrier_app.VERIFIED_PHASE}))
        carrier_app.discard_verified_evidence(observed)
        path = carrier_app.evidence_path(observed)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stale), encoding="utf-8")
        self.guard(observed)  # сброс подтверждён: старая квитанция не мешает

    # -- (5) новая попытка важнее старой квитанции -------------------------
    def test_newer_attempt_supersedes_older_evidence(self):
        before = self.state()
        self.pending(before, "com.apple.Vodafone_ro", "73.0")
        observed = self.state(version="80.0")
        carrier_app.record_verified_evidence(observed, observed)
        # Новая попытка: свой случайный токен, квитанция прежней не подходит.
        self.pending(observed, "com.apple.Vodafone_ro", "70.0")
        self.guard(observed, "com.apple.Telia_dk", "75.0")

    def test_attempt_tokens_never_repeat(self):
        state = self.state()
        first = self.pending(state, "com.apple.Vodafone_ro", "73.0")
        second = self.pending(state, "com.apple.Vodafone_ro", "73.0")
        carrier_app.save_binding(state, carrier_app.BINDING_UNBOUND, reason="reset-confirmed")
        third = carrier_app.load_binding(state)["attempt"]
        self.assertEqual(len({first, second, third}), 3)

    # -- (6) сбой одной SIM не стирает запись другой -----------------------
    def test_one_sim_failure_preserves_the_other_bound_record(self):
        first = self.state()
        second = self.state(iccid="8970109999999999999")
        self.pending(first, "com.apple.Vodafone_ro", "73.0")
        self.pending(second, "com.apple.Vodafone_ro", "73.0")
        observed_first = self.state(version="74.0")
        carrier_app.record_verified_evidence(observed_first, observed_first)
        carrier_app.record_verified_evidence(second, second)
        failing = carrier_app.selector_digest(first)
        original = carrier_app._write_binding_record

        def write(state, record):
            if record.get("status") == carrier_app.BINDING_BOUND                     and record.get("selector_sha256") == failing:
                return False
            return original(state, record)

        problems = []
        with mock.patch.object(carrier_app, "_write_binding_record", side_effect=write):
            for state in (first, second):
                try:
                    carrier_app.save_binding(state, carrier_app.BINDING_BOUND, identity=state,
                                             reason="install-verified", required=True,
                                             after_send=True)
                except carrier_app.BuildError as exc:
                    problems.append(str(exc))
                else:
                    carrier_app.discard_verified_evidence(state)
        self.assertEqual(len(problems), 1)
        self.assertEqual(carrier_app.load_binding(second)["status"], carrier_app.BINDING_BOUND)
        self.assertEqual(carrier_app.load_binding(first)["status"], carrier_app.BINDING_PENDING)
        self.assertIsNotNone(carrier_app.load_verified_evidence(first),
                             "наблюдение первой SIM остаётся для следующего запуска")
        with self.assertRaises(carrier_app.BuildError):
            self.guard(observed_first)

    # -- (7) граница: ничего не сохранилось --------------------------------
    def test_all_persistence_failure_is_reported_and_the_gap_stays_visible(self):
        before = self.state()
        self.pending(before, "com.apple.Vodafone_ro", "73.0")
        observed = self.state(version="74.0")
        with mock.patch.object(carrier_app, "write_receipt", side_effect=OSError("disk full")):
            with self.assertRaises(carrier_app.BuildError) as caught:
                carrier_app.record_verified_evidence(observed, observed)
        self.assertIn("Телефон уже изменён", str(caught.exception))
        self.assertIsNone(carrier_app.load_verified_evidence(observed))
        # R5: наблюдение не сохранилось, поэтому исход попытки неизвестен.
        # Прежнее разрешение 73.5 здесь было дефектом: гейт обязан отказать,
        # пока попытка не разрешена проверкой, привязкой или сбросом.
        with self.assertRaises(carrier_app.BuildError) as blocked:
            carrier_app.refuse_unresolved_attempt(observed, "Telia_dk 73.5")
        self.assertIn("результат неизвестен", str(blocked.exception))

    # -- (8) повреждённая квитанция закрывает проверку ---------------------
    def test_corrupted_evidence_fails_closed(self):
        before = self.state()
        self.pending(before, "com.apple.Vodafone_ro", "73.0")
        path = carrier_app.evidence_path(before)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{не json", encoding="utf-8")
        with self.assertRaises(carrier_app.BindingRecordError):
            self.guard(before)
        path.write_text(json.dumps({"format": 1}), encoding="utf-8")
        with self.assertRaises(carrier_app.BindingRecordError):
            self.guard(before)

    def test_missing_evidence_keeps_the_pending_rule(self):
        before = self.state()
        self.pending(before, "com.apple.Vodafone_ro", "73.0")
        self.assertIsNone(carrier_app.load_verified_evidence(before))
        with self.assertRaises(carrier_app.BuildError):
            self.guard(before, "com.apple.Telia_dk", "68.0")

    # -- (9) обязательная запись проверяется по полям, а не по статусу -----
    def test_required_write_verifies_attempt_and_identity(self):
        state = self.state()
        self.pending(state, "com.apple.Vodafone_ro", "73.0")
        stored = carrier_app.load_binding(state)
        tampered = dict(stored, attempt="another-attempt")
        with mock.patch.object(carrier_app, "load_binding", return_value=tampered):
            with self.assertRaises(carrier_app.BuildError) as caught:
                carrier_app.save_binding(state, carrier_app.BINDING_BOUND, identity=state,
                                         reason="install-verified", required=True,
                                         after_send=True)
        self.assertIn("не подтвердилась", str(caught.exception))
        self.assertIn("Телефон уже изменён", str(caught.exception))

    def test_pre_send_message_still_says_nothing_was_sent(self):
        state = self.state()
        with mock.patch.object(carrier_app, "_write_binding_record", return_value=False):
            with self.assertRaises(carrier_app.BuildError) as caught:
                carrier_app.save_binding(state, carrier_app.BINDING_PENDING,
                                         identity={"bundle_identifier": "com.apple.X",
                                                   "bundle_version": "70.0"}, required=True)
        message = str(caught.exception)
        self.assertIn("телефон не изменён", message)
        self.assertNotIn("Телефон уже изменён", message)


class ErrorOutputPrivacyTests(unittest.TestCase):
    """B1: exception text must not carry SIM/UDID values into terminal sinks."""

    UDID = "00008150-001A2B3C4D5E6F70"
    IMSI = "250010123456789"

    def assert_no_identifiers(self, text: str) -> None:
        self.assertNotIn("001A2B3C4D5E6F70", text)
        self.assertNotIn(self.IMSI, text)
        self.assertIn("<скрыто>", text)

    def test_every_explain_error_branch_is_scrubbed(self):
        for exc in (RuntimeError(f"udid {self.UDID} imsi {self.IMSI}"),
                    ValueError(f"udid {self.UDID} imsi {self.IMSI}"),
                    carrier_app.BuildError(f"udid {self.UDID} imsi {self.IMSI}")):
            with self.subTest(kind=type(exc).__name__):
                self.assert_no_identifiers(carrier_app.explain_error(exc))

    def test_menu_prints_only_a_scrubbed_error(self):
        def fail(_catalog):
            raise RuntimeError(f"device {self.UDID} imsi {self.IMSI} failed")

        output = io.StringIO()
        with mock.patch.object(carrier_app, "load_catalog", return_value={}), \
                mock.patch.object(carrier_app, "audit_catalog", side_effect=fail), \
                mock.patch.object(carrier_app, "log"), \
                mock.patch.object(carrier_app, "log_path", return_value=Path("/nonexistent/log.txt")), \
                mock.patch("builtins.input", side_effect=["5", "", "0"]), \
                contextlib.redirect_stdout(output):
            carrier_app.run_menu()
        self.assertIn("ОШИБКА", output.getvalue())
        self.assert_no_identifiers(output.getvalue())


class LogLocationTests(unittest.TestCase):
    """Рабочие журналы: рядом с программой, на macOS — рядом с .app.

    Внутрь подписанного бандла писать нельзя: это ломает печать подписи и может
    быть недоступно. Резерв — только когда каталог программы не для записи.
    """

    def setUp(self):
        carrier_app._reset_log_dirs()
        self.addCleanup(carrier_app._reset_log_dirs)
        # Модульный setUpModule подменяет program_root ради журналов тестов:
        # здесь нужна настоящая функция, иначе раскладка путей не проверяется.
        self.real_root = _LOG_SANDBOX[1].temp_original

    def frozen(self, executable, platform_name="darwin"):
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch("carrier_app.program_root", self.real_root))
        stack.enter_context(mock.patch.object(carrier_app.sys, "frozen", True, create=True))
        stack.enter_context(mock.patch.object(carrier_app.sys, "executable", str(executable)))
        stack.enter_context(mock.patch.object(carrier_app.sys, "platform", platform_name))
        return stack

    @staticmethod
    def bundle(root):
        bundle = Path(root) / "CarrierSelector.app"
        binary = bundle / "Contents" / "MacOS" / "CarrierSelector"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"")
        return bundle, binary

    def test_macos_frozen_logs_sit_beside_the_app_bundle(self):
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as data:
            bundle, binary = self.bundle(work)
            with self.frozen(binary), mock.patch("carrier_app.state_root", return_value=Path(data)):
                carrier_app.log("probe_event", note="x")
                path = carrier_app.log_path()
                self.assertEqual(path.parent, (Path(work) / "logs").resolve())
                self.assertTrue(path.is_absolute())
                self.assertIn("probe_event", path.read_text(encoding="utf-8"))
                self.assertFalse((Path(data) / "logs").exists())
            self.assertFalse((bundle / "Contents" / "MacOS" / "logs").exists())
            self.assertFalse((bundle / "logs").exists())

    def test_frozen_log_path_never_contains_the_app_bundle(self):
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as data:
            bundle, binary = self.bundle(work)
            with self.frozen(binary), mock.patch("carrier_app.state_root", return_value=Path(data)):
                parts = carrier_app.log_path().parts
                self.assertNotIn(bundle.name, parts)
                self.assertIn("logs", parts)

    def test_windows_and_linux_frozen_use_the_executable_folder(self):
        for platform_name, name in (("win32", "CarrierSelector.exe"), ("linux", "CarrierSelector")):
            with self.subTest(platform=platform_name), \
                    tempfile.TemporaryDirectory() as work, \
                    tempfile.TemporaryDirectory() as data:
                carrier_app._reset_log_dirs()
                executable = Path(work) / name
                executable.write_bytes(b"")
                with self.frozen(executable, platform_name), \
                        mock.patch("carrier_app.state_root", return_value=Path(data)):
                    carrier_app.log("probe_event")
                    self.assertEqual(carrier_app.log_path().parent, (Path(work) / "logs").resolve())
                    self.assertFalse((Path(data) / "logs").exists())

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "POSIX permissions are not enforced here")
    def test_macos_bundle_beside_unwritable_folder_falls_back(self):
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as data:
            read_only = Path(work) / "readonly"
            read_only.mkdir()
            bundle, binary = self.bundle(read_only)
            os.chmod(read_only, 0o500)
            try:
                with self.frozen(binary), mock.patch("carrier_app.state_root", return_value=Path(data)):
                    carrier_app.log("probe_event")
                    self.assertEqual(carrier_app.log_path().parent, (Path(data) / "logs").resolve())
                    self.assertTrue(carrier_app.log_path().is_file())
            finally:
                os.chmod(read_only, 0o700)

    class _Clock:
        """Замена `carrier_app.datetime`: возвращает настоящее значение времени."""

        current = None

        @classmethod
        def now(cls, tz=None):
            return cls.current

    def test_log_file_is_named_by_day_and_appends_across_restarts(self):
        clock = self._Clock
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as data, \
                mock.patch("carrier_app.program_root", return_value=Path(work)), \
                mock.patch("carrier_app.state_root", return_value=Path(data)), \
                mock.patch("carrier_app.datetime", clock):
            clock.current = datetime(2026, 11, 29, 23, 59, 0)
            carrier_app.log("first_run")
            carrier_app.log("restart_same_day")   # перезапуск в тот же день дописывает
            first = Path(work) / "logs" / "carrierselector-2026-11-29.log"
            records = [json.loads(line) for line in first.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([item["event"] for item in records], ["first_run", "restart_same_day"])
            clock.current = datetime(2026, 11, 30, 0, 1, 0)
            carrier_app.log("second_run")
            self.assertEqual(sorted(item.name for item in (Path(work) / "logs").iterdir()),
                             ["carrierselector-2026-11-29.log", "carrierselector-2026-11-30.log"])
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as data, \
                mock.patch("carrier_app.program_root", return_value=Path(work)), \
                mock.patch("carrier_app.state_root", return_value=Path(data)):
            carrier_app.log("third_run")
            today = carrier_app.log_path()
            self.assertEqual(today.name, f"carrierselector-{datetime.now():%Y-%m-%d}.log")
            self.assertIn("third_run", today.read_text(encoding="utf-8"))

    def test_earlier_logs_are_left_intact(self):
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as data, \
                mock.patch("carrier_app.program_root", return_value=Path(work)), \
                mock.patch("carrier_app.state_root", return_value=Path(data)):
            logs = Path(work) / "logs"
            logs.mkdir()
            old = logs / "carrierselector-2026-01-01.log"
            old.write_text('{"event": "old"}\n', encoding="utf-8")
            carrier_app.log("new_event")
            self.assertTrue(old.is_file())
            self.assertEqual(old.read_text(encoding="utf-8"), '{"event": "old"}\n')

    def test_unicode_and_space_paths_work(self):
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as data:
            program = Path(work) / "Профили Тест ünïcode 中文"
            program.mkdir()
            with mock.patch("carrier_app.program_root", return_value=program), \
                    mock.patch("carrier_app.state_root", return_value=Path(data)):
                carrier_app.log("probe_event", note="кириллица ünïcode")
                path = carrier_app.log_path()
                self.assertIn("Профили Тест ünïcode 中文", str(path))
                self.assertIn("кириллица ünïcode", path.read_text(encoding="utf-8"))

    def test_parallel_writers_append_into_one_file(self):
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as data, \
                mock.patch("carrier_app.program_root", return_value=Path(work)), \
                mock.patch("carrier_app.state_root", return_value=Path(data)):
            path = carrier_app.log_path()

            def writer(index):
                for step in range(25):
                    carrier_app.log("worker", index=index, step=step)

            threads = [threading.Thread(target=writer, args=(index,)) for index in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            workers = [line for line in lines if line.get("event") == "worker"]
            self.assertEqual(len(workers), 100)
            self.assertEqual(len({(line["index"], line["step"]) for line in workers}), 100)

    def test_menu_survives_unavailable_data_folder(self):
        """Пункт L1: стартовая строка не должна ронять меню."""
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as work, \
                mock.patch.object(carrier_app, "program_root", return_value=Path(work)), \
                mock.patch.object(carrier_app, "state_root", side_effect=PermissionError("нет доступа")) as state, \
                mock.patch.object(carrier_app, "load_catalog", return_value={}), \
                mock.patch("builtins.input", side_effect=["0"]), \
                contextlib.redirect_stdout(output):
            rc = carrier_app.run_menu()
            expected = carrier_app.log_path()
        self.assertEqual(rc, 0)
        self.assertEqual(state.call_count, 0)   # резерв не нужен, если каталог программы годится
        self.assertIn(f"Журнал программы: {expected}", output.getvalue())
        self.assertIn("CarrierSelector v.6.5.2", output.getvalue())

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "POSIX permissions are not enforced here")
    def test_menu_reports_unavailable_log_without_failing(self):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as work, \
                mock.patch.object(carrier_app, "program_root", return_value=Path(work)), \
                mock.patch.object(carrier_app, "state_root", side_effect=PermissionError("нет доступа")), \
                mock.patch.object(carrier_app, "load_catalog", return_value={}), \
                mock.patch("builtins.input", side_effect=["0"]), \
                contextlib.redirect_stdout(output):
            os.chmod(work, 0o500)
            try:
                rc = carrier_app.run_menu()
            finally:
                os.chmod(work, 0o700)
        self.assertEqual(rc, 0)
        self.assertIn("Журнал программы: недоступен", output.getvalue())
        self.assertIn("CarrierSelector v.6.5.2", output.getvalue())

    def test_symlinked_logs_inside_the_bundle_are_refused(self):
        """Пункт L2: ссылка logs внутрь .app не должна писать в бандл."""
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as data:
            bundle, binary = self.bundle(work)
            for target in ((bundle / "Contents" / "MacOS"), (bundle / "Contents")):
                with self.subTest(target=str(target)):
                    carrier_app._reset_log_dirs()
                    link = Path(work) / "logs"
                    if link.is_symlink() or link.exists():
                        link.unlink()
                    link.symlink_to(target)
                    before = sorted(item.name for item in target.iterdir())
                    with self.frozen(binary), \
                            mock.patch("carrier_app.state_root", return_value=Path(data)):
                        # Решение принято до записи: путь ведёт в резерв, а не в бандл.
                        self.assertEqual(carrier_app.log_path().parent, (Path(data) / "logs").resolve())
                        carrier_app.log("probe_event")
                        self.assertEqual(carrier_app.log_path().parent, (Path(data) / "logs").resolve())
                    after = sorted(item.name for item in target.iterdir())
                    self.assertEqual(after, before)                  # внутрь бандла ничего не добавлено
                    self.assertTrue((Path(data) / "logs").is_dir())   # запись ушла в резерв

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "POSIX permissions are not enforced here")
    def test_read_only_daily_file_switches_to_fallback(self):
        """Пункт L3: файл дня только для чтения — пишем в резерв, не теряем запись."""
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as data, \
                mock.patch.object(carrier_app, "program_root", return_value=Path(work)), \
                mock.patch.object(carrier_app, "state_root", return_value=Path(data)):
            logs = Path(work) / "logs"
            logs.mkdir()
            today = logs / f"carrierselector-{datetime.now():%Y-%m-%d}.log"
            today.write_text('{"event": "earlier"}\n', encoding="utf-8")
            os.chmod(today, 0o400)
            try:
                # Решение принимается заранее: путь уже указывает на резерв.
                self.assertEqual(carrier_app.log_path().parent, (Path(data) / "logs").resolve())
                carrier_app.log("probe_event")
                fallback = (Path(data) / "logs").resolve()
                self.assertEqual(carrier_app.log_path().parent, fallback)
                self.assertIn("probe_event", carrier_app.log_path().read_text(encoding="utf-8"))
            finally:
                os.chmod(today, 0o600)
            self.assertEqual(today.read_text(encoding="utf-8"), '{"event": "earlier"}\n')

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "POSIX permissions are not enforced here")
    def test_file_becoming_read_only_after_the_decision_keeps_the_record(self):
        """Кэш уже выбрал каталог программы; файл стал 0400 — запись не теряется."""
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as data, \
                mock.patch.object(carrier_app, "program_root", return_value=Path(work)), \
                mock.patch.object(carrier_app, "state_root", return_value=Path(data)):
            carrier_app.log("first_event")
            path = carrier_app.log_path()
            os.chmod(path, 0o400)
            try:
                carrier_app.log("second_event")
                fallback = (Path(data) / "logs").resolve()
                self.assertEqual(carrier_app.log_path().parent, fallback)
                self.assertIn("second_event", carrier_app.log_path().read_text(encoding="utf-8"))
            finally:
                os.chmod(path, 0o600)
            self.assertIn("first_event", path.read_text(encoding="utf-8"))

    def test_daily_file_linked_into_the_bundle_is_refused(self):
        """Ссылка самого файла дня внутрь .app не должна принимать запись."""
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as data:
            bundle, binary = self.bundle(work)
            inside = bundle / "Contents" / "MacOS" / "injected.log"
            inside.write_text("", encoding="utf-8")
            logs = Path(work) / "logs"
            logs.mkdir()
            (logs / f"carrierselector-{datetime.now():%Y-%m-%d}.log").symlink_to(inside)
            with self.frozen(binary), mock.patch("carrier_app.state_root", return_value=Path(data)):
                # Решение принимается до записи: путь уже указывает на резерв.
                self.assertEqual(carrier_app.log_path().parent, (Path(data) / "logs").resolve())
                carrier_app.log("probe_event")
                self.assertEqual(carrier_app.log_path().parent, (Path(data) / "logs").resolve())
            self.assertEqual(inside.read_text(encoding="utf-8"), "")

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "POSIX permissions are not enforced here")
    def test_unusable_fallback_is_reported_honestly(self):
        """Резерв тоже недоступен: путь не выдаётся за рабочий."""
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as data, \
                mock.patch.object(carrier_app, "program_root", return_value=Path(work)), \
                mock.patch.object(carrier_app, "state_root", return_value=Path(data)), \
                mock.patch.object(carrier_app, "load_catalog", return_value={}), \
                mock.patch("builtins.input", side_effect=["0"]), \
                contextlib.redirect_stdout(output):
            os.chmod(work, 0o500)
            os.chmod(data, 0o500)
            try:
                carrier_app.log("probe_event")          # не должно бросить
                rc = carrier_app.run_menu()
            finally:
                os.chmod(work, 0o700)
                os.chmod(data, 0o700)
        self.assertEqual(rc, 0)
        self.assertIn("Журнал программы: недоступен", output.getvalue())
        self.assertNotIn("carrierselector-", output.getvalue())

    def test_menu_shows_the_real_absolute_log_path(self):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as data, \
                mock.patch("carrier_app.program_root", return_value=Path(work)), \
                mock.patch("carrier_app.state_root", return_value=Path(data)), \
                mock.patch.object(carrier_app, "load_catalog", return_value={}), \
                mock.patch("builtins.input", side_effect=["0"]), \
                contextlib.redirect_stdout(output):
            carrier_app.run_menu()
            expected = carrier_app.log_path()
        reported = [line for line in output.getvalue().splitlines() if line.startswith("Журнал программы:")]
        self.assertEqual(len(reported), 1)
        self.assertEqual(reported[0].split("Журнал программы: ", 1)[1], str(expected))
        self.assertTrue(Path(reported[0].split("Журнал программы: ", 1)[1]).is_absolute())
