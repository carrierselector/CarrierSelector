import argparse
import asyncio
import contextlib
import hashlib
import io
import json
import plistlib
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pymobiledevice3.exceptions import ConnectionTerminatedError, DeviceNotFoundError

from tools.build_selector_ipcc import BuildError, normalized_selector
from tools import device_lock, install_prepared_pair
from tools.install_prepared_pair import (
    InstallResultUnknownError, PreTransferConnectionError, RestartResultUnknownError,
    check_state, restart_once, safe_state, send_once, version_tuple,
)


class InstallPreflightTests(unittest.TestCase):
    def manifest(self):
        selector = normalized_selector("250011234567890", "8970101234567890123")
        return {
            "selector_sha256": hashlib.sha256(selector.encode()).hexdigest(),
            "target": {
                "product": "iPhone16,1", "hardware": "D83AP",
                "version": "27.0.1", "build": "24A446",
            },
        }

    def state(self):
        return {
            "product": "iPhone16,1",
            "hardware": "D83AP",
            "version": "27.0.1",
            "build": "24A446",
            "imsi": "250011234567890",
            "iccid": "8970101234567890123",
            "bundle_identifier": "com.apple.MTS_ru",
        }

    def test_exact_target_and_sim_pass(self):
        check_state(self.state(), self.manifest(), "forward")

    def test_other_build_is_allowed(self):
        state = self.state()
        state.update(version="27.2", build="24B119")
        check_state(state, self.manifest(), "forward")

    def test_other_model_is_allowed(self):
        state = self.state()
        state.update(product="iPhone17,2", hardware="D94AP")
        check_state(state, self.manifest(), "forward")

    def test_other_sim_is_rejected(self):
        state = self.state()
        state["iccid"] = state["iccid"][:-1] + "4"
        with self.assertRaisesRegex(BuildError, "SIM does not match"):
            check_state(state, self.manifest(), "forward")

    def test_safe_state_omits_sim_identifiers(self):
        state = self.state()
        state.update(imsi="secret-imsi", iccid="secret-iccid")
        encoded = json.dumps(safe_state(state))
        self.assertNotIn("secret-imsi", encoded)
        self.assertNotIn("secret-iccid", encoded)

    def test_numeric_bundle_versions(self):
        self.assertGreater(version_tuple("73.0"), version_tuple("72.0"))

    def test_family_target_accepts_listed_board(self):
        manifest = self.manifest()
        manifest["target"] = {
            "products": ["iPhone16,1", "iPhone16,2"],
            "hardwares": ["D83AP", "D84AP"],
            "version": "27.0.1", "build": "24A446",
        }
        check_state(self.state(), manifest, "forward")


class SendOnceReconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_device_disappearing_before_transfer_is_reconnected_without_resend(self):
        candidate = SimpleNamespace(connection_type="USB", serial="phone")
        phone = SimpleNamespace(close=mock.AsyncMock())
        installed = mock.AsyncMock()

        class Service:
            def __init__(self, _phone):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

            install_from_bytes = installed

        with mock.patch("pymobiledevice3.usbmux.list_devices", mock.AsyncMock(return_value=[candidate])), \
                mock.patch("pymobiledevice3.lockdown.create_using_usbmux", mock.AsyncMock(
                    side_effect=[DeviceNotFoundError("transient"), phone]
                )) as connect, \
                mock.patch("pymobiledevice3.services.installation_proxy.InstallationProxyService", Service), \
                mock.patch("tools.install_prepared_pair.asyncio.sleep", mock.AsyncMock()):
            await send_once(b"ipcc")

        self.assertEqual(connect.await_count, 2)
        installed.assert_awaited_once_with(b"ipcc")
        phone.close.assert_awaited_once()

    async def test_service_failure_before_transfer_is_safe_to_retry(self):
        candidate = SimpleNamespace(connection_type="USB", serial="phone")
        phone = SimpleNamespace(close=mock.AsyncMock())

        class Service:
            def __init__(self, _phone):
                pass

            async def __aenter__(self):
                raise DeviceNotFoundError("service unavailable")

            async def __aexit__(self, *_):
                return False

        with mock.patch("pymobiledevice3.usbmux.list_devices", mock.AsyncMock(return_value=[candidate])), \
                mock.patch("pymobiledevice3.lockdown.create_using_usbmux", mock.AsyncMock(return_value=phone)), \
                mock.patch("pymobiledevice3.services.installation_proxy.InstallationProxyService", Service):
            with self.assertRaises(PreTransferConnectionError):
                await send_once(b"ipcc", expected_serial="phone")
        phone.close.assert_awaited_once()

    async def test_any_failure_after_transfer_starts_is_never_treated_as_safe_retry(self):
        candidate = SimpleNamespace(connection_type="USB", serial="phone")
        phone = SimpleNamespace(close=mock.AsyncMock())
        installed = mock.AsyncMock(side_effect=ConnectionTerminatedError("closed"))

        class Service:
            def __init__(self, _phone):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

            install_from_bytes = installed

        with mock.patch("pymobiledevice3.usbmux.list_devices", mock.AsyncMock(return_value=[candidate])), \
                mock.patch("pymobiledevice3.lockdown.create_using_usbmux", mock.AsyncMock(return_value=phone)), \
                mock.patch("pymobiledevice3.services.installation_proxy.InstallationProxyService", Service):
            with self.assertRaises(InstallResultUnknownError):
                await send_once(b"ipcc", expected_serial="phone")
        installed.assert_awaited_once_with(b"ipcc")

    async def test_service_close_after_reported_completion_does_not_resend_or_fail(self):
        candidate = SimpleNamespace(connection_type="USB", serial="phone")
        phone = SimpleNamespace(close=mock.AsyncMock())
        installed = mock.AsyncMock()

        class Service:
            def __init__(self, _phone):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                raise ConnectionTerminatedError("closed after completion")

            install_from_bytes = installed

        with mock.patch("pymobiledevice3.usbmux.list_devices", mock.AsyncMock(return_value=[candidate])), \
                mock.patch("pymobiledevice3.lockdown.create_using_usbmux", mock.AsyncMock(return_value=phone)), \
                mock.patch("pymobiledevice3.services.installation_proxy.InstallationProxyService", Service):
            await send_once(b"ipcc", expected_serial="phone")
        installed.assert_awaited_once_with(b"ipcc")

    async def test_only_the_install_progress_bar_is_replaced(self):
        """installd reports no PercentComplete for a carrier bundle, so the bar
        of pymobiledevice3 would sit at 0 % through a successful install.  Only
        that bar object is replaced: stderr and logging stay live."""
        candidate = SimpleNamespace(connection_type="USB", serial="phone")
        phone = SimpleNamespace(close=mock.AsyncMock())
        from pymobiledevice3.progress import ProgressBar as RealBar
        from pymobiledevice3.services import installation_proxy
        seen = []

        class Service:
            def __init__(self, _phone):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

            async def install_from_bytes(self, _payload, *_args, **_kwargs):
                seen.append(installation_proxy.ProgressBar)
                print("installd: application verified", file=sys.stderr)

        captured = io.StringIO()
        with mock.patch("pymobiledevice3.usbmux.list_devices", mock.AsyncMock(return_value=[candidate])), \
                mock.patch("pymobiledevice3.lockdown.create_using_usbmux", mock.AsyncMock(return_value=phone)), \
                mock.patch("pymobiledevice3.services.installation_proxy.InstallationProxyService", Service), \
                contextlib.redirect_stderr(captured):
            await send_once(b"ipcc", expected_serial="phone")
        self.assertIsNot(seen[0], RealBar, "the bar of installation_proxy must be replaced")
        self.assertIn("installd: application verified", captured.getvalue(),
                      "real stderr output must survive")
        self.assertIs(installation_proxy.ProgressBar, RealBar, "the original bar must be restored")

    def test_silent_bar_draws_nothing_and_keeps_the_bar_api(self):
        from pymobiledevice3.progress import ProgressBar as RealBar
        from pymobiledevice3.services import installation_proxy

        captured = io.StringIO()
        with contextlib.redirect_stderr(captured), \
                install_prepared_pair._without_install_progress_bar():
            with installation_proxy.ProgressBar(total=100, desc="install") as bar:
                bar.n = 40
                bar.update(12)
                self.assertEqual(52.0, bar.n)
            bar.close()
        self.assertEqual("", captured.getvalue())
        self.assertIs(installation_proxy.ProgressBar, RealBar)

    def test_progress_bar_is_restored_when_the_install_raises(self):
        from pymobiledevice3.progress import ProgressBar as RealBar
        from pymobiledevice3.services import installation_proxy

        with self.assertRaises(RuntimeError):
            with install_prepared_pair._without_install_progress_bar():
                raise RuntimeError("boom")
        self.assertIs(installation_proxy.ProgressBar, RealBar)


class RestartReconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_restart_reconnects_before_command_and_sends_command_once(self):
        candidate = SimpleNamespace(connection_type="USB", serial="phone")
        phone = SimpleNamespace(close=mock.AsyncMock())
        restarted = mock.AsyncMock()

        class Service:
            def __init__(self, _phone):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

            restart = restarted

        with mock.patch("pymobiledevice3.usbmux.list_devices", mock.AsyncMock(return_value=[candidate])), \
                mock.patch("pymobiledevice3.lockdown.create_using_usbmux", mock.AsyncMock(
                    side_effect=[DeviceNotFoundError("transient"), phone]
                )) as connect, \
                mock.patch("pymobiledevice3.services.diagnostics.DiagnosticsService", Service), \
                mock.patch("tools.install_prepared_pair.asyncio.sleep", mock.AsyncMock()):
            await restart_once(expected_serial="phone")
        self.assertEqual(connect.await_count, 2)
        restarted.assert_awaited_once_with()

    async def test_restart_disconnect_after_command_is_ambiguous_and_not_resent(self):
        candidate = SimpleNamespace(connection_type="USB", serial="phone")
        phone = SimpleNamespace(close=mock.AsyncMock())
        restarted = mock.AsyncMock(side_effect=ConnectionTerminatedError("restarting"))

        class Service:
            def __init__(self, _phone):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

            restart = restarted

        with mock.patch("pymobiledevice3.usbmux.list_devices", mock.AsyncMock(return_value=[candidate])), \
                mock.patch("pymobiledevice3.lockdown.create_using_usbmux", mock.AsyncMock(return_value=phone)), \
                mock.patch("pymobiledevice3.services.diagnostics.DiagnosticsService", Service):
            with self.assertRaises(RestartResultUnknownError):
                await restart_once(expected_serial="phone")
        restarted.assert_awaited_once_with()


class StandaloneExecuteNeedsTheSharedLockTests(unittest.IsolatedAsyncioTestCase):
    """Отдельный --execute не работает рядом с операцией, занявшей телефон."""

    def args(self, root: Path, *, execute: bool) -> argparse.Namespace:
        pair = root / "pair"
        pair.mkdir(parents=True, exist_ok=True)
        return argparse.Namespace(pair=pair, state_dir=None, slot="kOne",
                                  direction="forward", command="install", execute=execute)

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)
        patch = mock.patch("carrier_app.state_root", return_value=self.root)
        patch.start()
        self.addCleanup(patch.stop)
        device_lock._handle = None
        self.addCleanup(setattr, device_lock, "_handle", None)

    async def test_a_held_lock_stops_the_mutating_run_before_any_read(self):
        """Ноль чтений состояния, ноль отправок, ноль изменений маркера."""
        planning = mock.Mock(side_effect=AssertionError("состояние читать нельзя"))
        with device_lock.device_operation_lock(), \
                mock.patch.object(install_prepared_pair, "load_manifest", planning):
            with self.assertRaises(device_lock.DeviceBusyError):
                await install_prepared_pair.run(self.args(self.root, execute=True))
        planning.assert_not_called()
        self.assertEqual(list(self.root.glob(".*sent*")), [], "маркер не создан")

    async def test_the_mutating_run_holds_the_lock_while_it_plans(self):
        seen = {}

        def manifest(_pair):
            seen["held"] = device_lock.lock_held()
            raise BuildError("остановка после первой проверки")

        with mock.patch.object(install_prepared_pair, "load_manifest", manifest):
            with self.assertRaises(BuildError):
                await install_prepared_pair.run(self.args(self.root, execute=True))
        self.assertTrue(seen.get("held"), "проверка плана должна идти под блокировкой")

    async def test_preflight_stays_read_only_and_takes_no_lock(self):
        def manifest(_pair):
            raise BuildError("остановка после первой проверки")

        with mock.patch.object(install_prepared_pair, "load_manifest", manifest):
            with self.assertRaises(BuildError):
                await install_prepared_pair.run(self.args(self.root, execute=False))
        self.assertFalse(device_lock.lock_held())



class StandaloneBindingLedgerTests(unittest.IsolatedAsyncioTestCase):
    """Отдельный --execute идёт через те же правила привязки, что и меню."""

    IMSI = "250011234567890"
    ICCID = "8970101234567890123"
    UDID = "00008150-000000000000002E"

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)
        patch = mock.patch("carrier_app.state_root", return_value=self.root)
        patch.start()
        self.addCleanup(patch.stop)
        device_lock._handle = None
        self.addCleanup(setattr, device_lock, "_handle", None)
        self.app = install_prepared_pair.app_module()
        self.digest = hashlib.sha256(
            normalized_selector(self.IMSI, self.ICCID).encode()).hexdigest()

    def args(self, *, execute=True, direction="forward", command="install"):
        pair = self.root / "pair"
        pair.mkdir(parents=True, exist_ok=True)
        return argparse.Namespace(pair=pair, state_dir=None, slot="kOne",
                                  direction=direction, command=command, execute=execute,
                                  verify_timeout=0)

    def state(self, identifier="com.apple.Vodafone_ro", version="73.0"):
        return {"product": "iPhone16,1", "hardware": "D83AP", "version": "27.0.1",
                "build": "24A446", "slot": "kOne", "udid": self.UDID,
                "imsi": self.IMSI, "iccid": self.ICCID,
                "bundle_identifier": identifier, "bundle_version": version}

    def manifest(self, identifier="com.apple.Telia_dk", version="68.0"):
        return {"method": "paired-ipcc-outer-selector", "selector_fields": ["IMSI", "ICCID"],
                "selector_sha256": self.digest,
                "target": {"product": "iPhone16,1", "hardware": "D83AP",
                           "version": "27.0.1", "build": "24A446"},
                "packages": [{"role": "forward", "file": "forward.ipcc",
                              "bundle_identifier": identifier, "bundle_version": version,
                              "sha256": "a" * 64}]}

    def write_binding(self, status, identifier="com.apple.Vodafone_ro", version="73.0"):
        state = self.state()
        self.app.save_binding(state, status,
                              identity={"bundle_identifier": identifier, "bundle_version": version},
                              live_before={"bundle_identifier": identifier, "bundle_version": version},
                              reason="test")
        return self.app.load_binding(state)

    def patches(self, manifest=None, state=None):
        manifest = manifest or self.manifest()
        state = state or self.state()
        return [
            mock.patch.object(install_prepared_pair, "load_manifest", return_value=manifest),
            mock.patch.object(install_prepared_pair, "inspect_package", return_value=b"payload"),
            mock.patch.object(install_prepared_pair, "read_state", mock.AsyncMock(return_value=state)),
            mock.patch.object(install_prepared_pair, "send_once", mock.AsyncMock()),
            mock.patch.object(install_prepared_pair, "restart_once", mock.AsyncMock()),
            mock.patch.object(install_prepared_pair, "wait_for_verified_state", mock.AsyncMock(return_value=None)),
        ]

    async def test_bound_73_refuses_standalone_68_before_any_send(self):
        """Меню и отдельный запуск отказывают одинаково: ноль изменений телефона."""
        self.write_binding(self.app.BINDING_BOUND)
        with self.assertRaisesRegex(BuildError, "более старая версия"):
            self.app.refuse_downgrade_over_own_package(
                self.state(), "com.apple.Telia_dk", "68.0", "Telia_dk 68.0")
        mocks = self.patches()
        for patcher in mocks:
            patcher.start()
            self.addCleanup(patcher.stop)
        with self.assertRaisesRegex(BuildError, "более старая версия"):
            await install_prepared_pair.run(self.args())
        install_prepared_pair.send_once.assert_not_called()
        install_prepared_pair.restart_once.assert_not_called()
        self.assertEqual(list(self.root.glob(".*sent*")), [], "маркер не создан")
        binding = self.app.load_binding(self.state())
        self.assertEqual(binding["status"], self.app.BINDING_BOUND, "запись не изменилась")
        self.assertEqual(binding["identity"]["bundle_version"], "73.0")

    async def test_uncertain_standalone_keeps_pending_and_blocks_the_next_lower(self):
        """Неизвестный исход остаётся pending: пункт меню с 68.0 отказывает."""
        self.write_binding(self.app.BINDING_UNBOUND, identifier="com.apple.MTS_ru", version="62.0")
        mocks = self.patches(manifest=self.manifest("com.apple.Vodafone_ro", "73.0"),
                             state=self.state("com.apple.MTS_ru", "62.0"))
        for patcher in mocks:
            patcher.start()
            self.addCleanup(patcher.stop)
        install_prepared_pair.send_once.side_effect = InstallResultUnknownError("socket closed")
        with self.assertRaises(InstallResultUnknownError):
            await install_prepared_pair.run(self.args())
        binding = self.app.load_binding(self.state())
        self.assertEqual(binding["status"], self.app.BINDING_PENDING, "исход неизвестен — запись держится")
        self.assertEqual(binding["identity"]["bundle_version"], "73.0")
        with self.assertRaisesRegex(BuildError, "более старая версия"):
            self.app.refuse_downgrade_over_own_package(
                self.state("com.apple.MTS_ru", "62.0"), "com.apple.Telia_dk", "68.0", "Telia_dk 68.0")

    async def test_standalone_revert_keeps_the_verified_threshold(self):
        """R45-1 для отдельного запуска: revert не «отмывает» наблюдённый порог."""
        state = self.state()
        # Отправленный пакет ниже встроенного 74.0: живёт другой идентификатор.
        self.app.save_binding(state, self.app.BINDING_PENDING,
                              identity={"bundle_identifier": "com.apple.SyntheticB",
                                        "bundle_version": "68.0"},
                              reason="test")
        observed = self.state("com.apple.SyntheticA", "74.0")
        self.app.record_verified_evidence(observed, observed)
        with self.assertRaisesRegex(BuildError, "более старая версия"):
            self.app.refuse_downgrade_over_own_package(observed, "com.apple.Telia_dk",
                                                       "73.5", "Telia_dk 73.5")
        manifest = self.manifest("com.apple.SyntheticB", "68.0")
        manifest["packages"][0]["role"] = "revert"
        mocks = self.patches(manifest=manifest, state=observed)
        for patcher in mocks:
            patcher.start()
            self.addCleanup(patcher.stop)
        install_prepared_pair.send_once.side_effect = InstallResultUnknownError("socket closed")
        with self.assertRaises(InstallResultUnknownError):
            await install_prepared_pair.run(self.args(direction="revert", command="switch"))
        binding = self.app.load_binding(observed)
        self.assertEqual(binding["status"], self.app.BINDING_PENDING)
        self.assertEqual(binding["live_before"]["bundle_version"], "74.0",
                         "наблюдённый порог переносится в новую попытку")
        with self.assertRaisesRegex(BuildError, "более старая версия"):
            self.app.refuse_downgrade_over_own_package(observed, "com.apple.Telia_dk",
                                                       "73.5", "Telia_dk 73.5")

    async def test_unresolved_attempt_blocks_standalone_forward_and_revert(self):
        """R5: неразрешённая попытка закрывает отдельный запуск в обе стороны."""
        self.write_binding(self.app.BINDING_PENDING)
        before = self.app.load_binding(self.state())
        for direction, command in (("forward", "install"), ("revert", "switch")):
            manifest = self.manifest()
            if direction == "revert":
                manifest["packages"][0]["role"] = "revert"
            mocks = self.patches(manifest=manifest)
            for patcher in mocks:
                patcher.start()
                self.addCleanup(patcher.stop)
            with self.assertRaisesRegex(BuildError, "результат неизвестен"):
                await install_prepared_pair.run(
                    self.args(direction=direction, command=command))
            install_prepared_pair.send_once.assert_not_called()
            install_prepared_pair.restart_once.assert_not_called()
            self.assertEqual(list(self.root.glob(".*sent*")), [], "маркер не создан")
            after = self.app.load_binding(self.state())
            self.assertEqual(after["status"], self.app.BINDING_PENDING)
            self.assertEqual(after["attempt"], before["attempt"], "запись не переписана")

    async def test_already_active_switch_keeps_the_marker_of_an_unresolved_attempt(self):
        """R47-3: no-op по равенству профиля не стирает след неразрешённой попытки."""
        manifest = self.manifest("com.apple.Telia_dk", "68.0")
        manifest["packages"][0]["role"] = "revert"  # направление revert требует пакет revert
        material = {
            "selector": manifest["selector_sha256"],
            "target": manifest["target"],
            "packages": [
                {key: package.get(key)
                 for key in ("role", "bundle_identifier", "bundle_version", "sha256")}
                for package in manifest["packages"]
            ],
        }
        key = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()[:16]
        marker = self.args().pair / f".{key}-revert-switch-sent.once"
        marker.write_text("attempted\n", encoding="utf-8")
        state = self.state("com.apple.Telia_dk", "68.0")
        self.app.save_binding(state, self.app.BINDING_PENDING,
                              identity={"bundle_identifier": "com.apple.Telia_dk",
                                        "bundle_version": "68.0"},
                              reason="test")
        before = self.app.load_binding(state)
        # Манифест и состояние совпадают, поэтому срабатывает ранний выход.
        for patcher in self.patches(manifest=manifest, state=state):
            patcher.start()
            self.addCleanup(patcher.stop)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = await install_prepared_pair.run(self.args(direction="revert", command="switch"))
        self.assertEqual(code, 0)
        self.assertIn("no install or reboot attempted", output.getvalue())
        self.assertIn("Previous attempt is unresolved", output.getvalue())
        self.assertTrue(marker.exists(), "маркер неразрешённой попытки сохранён")
        install_prepared_pair.send_once.assert_not_called()
        after = self.app.load_binding(state)
        self.assertEqual(after["status"], self.app.BINDING_PENDING)
        self.assertEqual(after["attempt"], before["attempt"])

    async def test_already_active_switch_without_intent_clears_the_marker(self):
        """Без неразрешённой попытки no-op по-прежнему убирает свой маркер."""
        manifest = self.manifest("com.apple.Telia_dk", "68.0")
        manifest["packages"][0]["role"] = "revert"
        material = {
            "selector": manifest["selector_sha256"],
            "target": manifest["target"],
            "packages": [
                {key: package.get(key)
                 for key in ("role", "bundle_identifier", "bundle_version", "sha256")}
                for package in manifest["packages"]
            ],
        }
        key = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()[:16]
        marker = self.args().pair / f".{key}-revert-switch-sent.once"
        marker.write_text("attempted\n", encoding="utf-8")
        state = self.state("com.apple.Telia_dk", "68.0")
        for patcher in self.patches(manifest=manifest, state=state):
            patcher.start()
            self.addCleanup(patcher.stop)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = await install_prepared_pair.run(self.args(direction="revert", command="switch"))
        self.assertEqual(code, 0)
        self.assertIn("no install or reboot attempted", output.getvalue())
        self.assertNotIn("Previous attempt is unresolved", output.getvalue())
        self.assertFalse(marker.exists(), "маркер завершённого повтора убран")

    async def test_pending_cannot_be_published_means_no_send(self):
        """Если запись до отправки не сохранилась, пакет не отправляется."""
        mocks = self.patches()
        for patcher in mocks:
            patcher.start()
            self.addCleanup(patcher.stop)
        with mock.patch.object(self.app, "_write_binding_record", return_value=False):
            with self.assertRaisesRegex(BuildError, "не удалось сохранить состояние привязки"):
                await install_prepared_pair.run(self.args())
        install_prepared_pair.send_once.assert_not_called()
        self.assertEqual(list(self.root.glob(".*sent*")), [], "маркер не создан")

    def test_direct_script_import_has_no_duplicate_app_module(self):
        """Отдельный скрипт поднимает приложение без второй копии правил."""
        script = Path(install_prepared_pair.__file__).resolve()
        done = subprocess.run([sys.executable, str(script), "--help"],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertIn("--execute", done.stdout)
        self.assertEqual(install_prepared_pair.app_module().__name__, "carrier_app")


class StandalonePostSendPersistenceTests(unittest.IsolatedAsyncioTestCase):
    """R49-1: служебная квитанция не решает судьбу наблюдённого профиля."""

    IMSI = "250011234567890"
    ICCID = "8970101234567890123"
    UDID = "00008150-000000000000002E"
    OBSERVED = {"bundle_identifier": "com.apple.Vodafone_ro", "bundle_version": "74.0"}

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)
        self.addCleanup(setattr, device_lock, "_handle", None)
        device_lock._handle = None
        patches = [
            mock.patch("carrier_app.state_root", return_value=self.root),
            mock.patch.object(device_lock, "device_lock_path",
                              return_value=self.root / "device.lock"),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.app = install_prepared_pair.app_module()
        self.digest = hashlib.sha256(
            normalized_selector(self.IMSI, self.ICCID).encode()).hexdigest()

    def state(self):
        return {"product": "iPhone16,1", "hardware": "D83AP", "version": "27.0.1",
                "build": "24A446", "slot": "kOne", "udid": self.UDID,
                "imsi": self.IMSI, "iccid": self.ICCID,
                "bundle_identifier": "com.apple.MTS_ru", "bundle_version": "73.0"}

    def manifest(self):
        return {"method": "paired-ipcc-outer-selector", "selector_fields": ["IMSI", "ICCID"],
                "selector_sha256": self.digest,
                "target": {"product": "iPhone16,1", "hardware": "D83AP",
                           "version": "27.0.1", "build": "24A446"},
                "packages": [{"role": "forward", "file": "forward.ipcc",
                              "bundle_identifier": "com.apple.Vodafone_ro",
                              "bundle_version": "73.0", "sha256": "a" * 64}]}

    def args(self):
        pair = self.root / "pair"
        pair.mkdir(parents=True, exist_ok=True)
        return argparse.Namespace(pair=pair, state_dir=pair, slot="kOne",
                                  direction="forward", command="switch", execute=True,
                                  verify_timeout=0)

    def writer_patch(self, ledger_writer):
        """Подмена низкоуровневой записи журнала (настоящий save_binding остаётся)."""
        if ledger_writer is None:
            return contextlib.nullcontext()
        return mock.patch.object(self.app, "_write_binding_record", side_effect=ledger_writer)

    def reset_ledger(self):
        """Чистое состояние перед каждой итерацией: записи, квитанция, маркер."""
        observed = dict(self.state(), **self.OBSERVED)
        self.app.restore_binding(observed, None)
        self.app.discard_verified_evidence(observed)
        for path in (self.root / "pair").glob("*.once"):
            path.unlink()

    @contextlib.contextmanager
    def switch(self, *, receipt_fails=None, evidence_fails=False, bound_fails=False,
               ledger_writer=None):
        """Настоящий run() с подменённым транспортом и точечными сбоями записи."""
        args = self.args()
        after = dict(self.state(), **self.OBSERVED)
        real_write = install_prepared_pair.write_receipt
        real_record = self.app.record_verified_evidence
        real_save = self.app.save_binding
        calls = {"receipts": []}

        def write(path, record):
            calls["receipts"].append(str(record.get("phase")))
            if receipt_fails and str(record.get("phase")) in receipt_fails:
                raise OSError("synthetic receipt disk full")
            return real_write(path, record)

        def record(state, observed, attempt=None):
            if evidence_fails:
                raise self.app.BuildError(
                    "не удалось сохранить квитанцию проверки этой SIM. Телефон уже изменён")
            return real_record(state, observed, attempt)

        def save(target, status, **k):
            # До отправки pending должен записываться нормально: предмет теста —
            # сбой публикации bound уже после того, как телефон изменён.
            if bound_fails and str(status) == self.app.BINDING_BOUND:
                raise self.app.BuildError(
                    "не удалось сохранить состояние привязки SIM. Телефон уже изменён "
                    "и iPhone показал профиль, но локальная защита не сохранена")
            return real_save(target, status, **k)

        output = io.StringIO()
        with mock.patch.object(install_prepared_pair, "load_manifest",
                               return_value=self.manifest()), \
                mock.patch.object(install_prepared_pair, "inspect_package",
                                  return_value=b"payload"), \
                mock.patch.object(install_prepared_pair, "read_state",
                                  mock.AsyncMock(return_value=self.state())), \
                mock.patch.object(install_prepared_pair, "send_once",
                                  mock.AsyncMock()) as sent, \
                mock.patch.object(install_prepared_pair, "restart_once",
                                  mock.AsyncMock()) as restarted, \
                mock.patch.object(install_prepared_pair, "wait_for_verified_state",
                                  mock.AsyncMock(return_value=after)), \
                mock.patch.object(install_prepared_pair, "write_receipt", side_effect=write), \
                mock.patch.object(self.app, "record_verified_evidence", side_effect=record), \
                mock.patch.object(self.app, "save_binding", side_effect=save), \
                self.writer_patch(ledger_writer), \
                contextlib.redirect_stdout(output):
            code = asyncio.run(install_prepared_pair.run(args))
        yield code, output.getvalue(), sent, restarted, calls["receipts"]

    def test_auxiliary_receipt_failures_never_discard_the_verified_profile(self):
        """Сбой служебной квитанции на любом этапе не отменяет bound и квитанцию."""
        for phase in ("install_complete", "restart_requested", "verified"):
            self.reset_ledger()
            with self.subTest(phase=phase), self.switch(receipt_fails={phase}) as (
                    code, out, sent, restarted, calls):
                self.assertIn(phase, calls, "сбой действительно произошёл на этом этапе")
                self.assertEqual(code, 0, out)
                self.assertEqual(sent.await_count, 1)
                self.assertEqual(restarted.await_count, 1)
                binding = self.app.load_binding(dict(self.state(), **self.OBSERVED))
                self.assertEqual(binding["status"], self.app.BINDING_BOUND)
                self.assertEqual(binding["identity"]["bundle_version"], "74.0")
                self.assertIn("ВНИМАНИЕ: служебная квитанция не сохранена", out)
                self.assertIn("запись привязки сохранена", out)
                self.assertEqual(list((self.root / "pair").glob("*.once")), [],
                                 "маркер убран: попытка разрешена")

    def test_all_auxiliary_receipts_failing_still_publishes_bound(self):
        self.reset_ledger()
        every = ("install_complete", "restart_requested", "verified")
        with self.switch(receipt_fails=set(every)) as (code, out, sent, restarted, calls):
            self.assertEqual(sorted(set(calls)), sorted(every))
            self.assertEqual(code, 0, out)
            binding = self.app.load_binding(dict(self.state(), **self.OBSERVED))
            self.assertEqual(binding["status"], self.app.BINDING_BOUND)
            self.assertIsNone(self.app.load_verified_evidence(
                dict(self.state(), **self.OBSERVED)), "квитанция использована")

    def test_real_writer_refusing_bound_is_reported_and_keeps_evidence(self):
        """R50-P3-1: настоящий save_binding, отказ низкоуровневой записи bound."""
        self.reset_ledger()
        real_write = self.app._write_binding_record

        def writer(state, record):
            if str(record.get("status")) == self.app.BINDING_BOUND:
                return False
            return real_write(state, record)

        with self.switch(ledger_writer=writer) as (code, out, sent, restarted, _calls):
            self.assertEqual(code, 3, out)
            self.assertEqual(sent.await_count, 1)
            self.assertEqual(restarted.await_count, 1)
            observed = dict(self.state(), **self.OBSERVED)
            self.assertEqual(self.app.load_binding(observed)["status"], self.app.BINDING_PENDING)
            self.assertIsNotNone(self.app.load_verified_evidence(observed),
                                 "квитанция проверки удерживает наблюдённый профиль")
            self.assertIn("записи привязки НЕТ, но квитанция проверки сохранена", out)
            self.assertIn("Сброс не требуется", out)
            self.assertNotIn("Готово", out)
            self.assertEqual(len(list((self.root / "pair").glob("*.once"))), 1,
                             "маркер сохранён: следующий запуск не отправит вслепую")

    def test_real_readback_mismatch_is_reported_and_needs_required_write(self):
        """R50-P3-1: перечитывание вернуло чужой токен — публикация не подтверждена."""
        self.reset_ledger()
        real_write = self.app._write_binding_record

        def writer(state, record):
            if str(record.get("status")) == self.app.BINDING_BOUND:
                return real_write(state, dict(record, attempt="tampered-attempt"))
            return real_write(state, record)

        with self.switch(ledger_writer=writer) as (code, out, sent, restarted, _calls):
            self.assertEqual(code, 3, out)
            self.assertEqual(sent.await_count, 1)
            self.assertEqual(restarted.await_count, 1)
            observed = dict(self.state(), **self.OBSERVED)
            self.assertIn("причина: запись привязки не записалась или не совпала "
                          "при перечитывании", out,
                          "сработала обязательная сверка записи, а не только статус")
            self.assertIn("iPhone уже изменён", out)
            self.assertIsNotNone(self.app.load_verified_evidence(observed))
            self.assertNotIn("Готово", out)
            self.assertEqual(len(list((self.root / "pair").glob("*.once"))), 1,
                             "маркер сохранён после неподтверждённой публикации")

    def test_evidence_write_failure_with_durable_bound_carries_no_reset_advice(self):
        """R50-P3-2: сбой квитанции при сохранённом bound не даёт советов о сбросе.

        Сбой вводится на низком уровне (`carrier_app.write_receipt` для
        `.verified.json`), поэтому в вывод попало бы и настоящее сообщение
        `record_verified_evidence` с общими советами — их быть не должно.
        """
        self.reset_ledger()
        real_write = self.app.write_receipt

        def write(path, record):
            if str(path).endswith(self.app.VERIFIED_SUFFIX):
                raise OSError("synthetic evidence disk full")
            return real_write(path, record)

        args = self.args()
        observed = dict(self.state(), **self.OBSERVED)
        output = io.StringIO()
        with mock.patch.object(install_prepared_pair, "load_manifest",
                               return_value=self.manifest()), \
                mock.patch.object(install_prepared_pair, "inspect_package",
                                  return_value=b"payload"), \
                mock.patch.object(install_prepared_pair, "read_state",
                                  mock.AsyncMock(return_value=self.state())), \
                mock.patch.object(install_prepared_pair, "send_once",
                                  mock.AsyncMock()) as sent, \
                mock.patch.object(install_prepared_pair, "restart_once",
                                  mock.AsyncMock()) as restarted, \
                mock.patch.object(install_prepared_pair, "wait_for_verified_state",
                                  mock.AsyncMock(return_value=observed)), \
                mock.patch.object(self.app, "write_receipt", side_effect=write), \
                contextlib.redirect_stdout(output):
            code = asyncio.run(install_prepared_pair.run(args))
        out = output.getvalue()
        self.assertEqual(code, 3, out)
        self.assertEqual(sent.await_count, 1)
        self.assertEqual(restarted.await_count, 1)
        # Защита действительно долговечна через bound.
        self.assertEqual(self.app.load_binding(observed)["status"], self.app.BINDING_BOUND)
        self.assertFalse(self.app.has_unresolved_attempt(observed))
        # Сводка и причины не противоречат этому.
        self.assertIn("запись привязки сохранена", out)
        self.assertIn("резервное подтверждение", out)
        self.assertIn("причина: квитанция проверки не записалась", out)
        for contradictory in ("локальная защита", "пока не восстановите состояние",
                              "более старую версию на эту SIM не устанавливайте",
                              "проверка пунктом 4 и сброс пунктом 3",
                              "восстановите состояние"):
            self.assertNotIn(contradictory, out, f"устаревший совет в выводе: {contradictory}")
        self.assertEqual(len(list((self.root / "pair").glob("*.once"))), 1,
                         "маркер сохранён: следующий запуск не отправит вслепую")

    def test_authoritative_failures_are_reported_truthfully_and_keep_the_marker(self):
        observed = dict(self.state(), **self.OBSERVED)
        cases = [
            ({"evidence_fails": True}, "запись привязки сохранена",
             "резервное подтверждение", self.app.BINDING_BOUND),
            ({"bound_fails": True}, "записи привязки НЕТ, но квитанция проверки сохранена",
             "Сброс не требуется", self.app.BINDING_PENDING),
            ({"evidence_fails": True, "bound_fails": True},
             "исход этой установки не подтверждён ничем",
             "iPhone уже изменён", self.app.BINDING_PENDING),
        ]
        for options, expected, second, final_status in cases:
            with self.subTest(options=options):
                self.reset_ledger()
                with self.switch(**options) as (code, out, sent, restarted, _calls):
                    self.assertEqual(code, 3, out)
                    self.assertEqual(sent.await_count, 1)
                    self.assertEqual(restarted.await_count, 1)
                    self.assertIn(expected, out)
                    self.assertIn(second, out)
                    self.assertIn("Повторную отправку не выполняйте", out)
                    self.assertNotIn("Готово", out)
                    self.assertEqual(len(list((self.root / "pair").glob("*.once"))), 1,
                                     "маркер сохранён: следующий запуск не отправит вслепую")
                    self.assertEqual(self.app.load_binding(observed)["status"], final_status,
                                     "сбой квитанции не отменяет запись привязки")


class PreparedPairPathTests(unittest.TestCase):
    """Q-SEC-02: путь пакета из манифеста не выходит за папку пары."""

    IMSI = "250011234567890"
    ICCID = "8970101234567890123"
    UDID = "00008150-000000000000002E"

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)
        self.addCleanup(setattr, device_lock, "_handle", None)
        device_lock._handle = None
        self.pair = self.root / "pair"
        self.pair.mkdir()
        self.digest = hashlib.sha256(
            normalized_selector(self.IMSI, self.ICCID).encode()).hexdigest()

    def package(self, name="forward.ipcc", selector=None, directory=None):
        path = (directory or self.pair) / name
        selector = selector or normalized_selector(self.IMSI, self.ICCID)
        root = f"Payload/{selector}/"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(root, b"")
            archive.writestr(root + "Info.plist",
                             plistlib.dumps({"CFBundleIdentifier": "com.apple.test",
                                             "CFBundleVersion": "1"}))
            archive.writestr(root + "carrier.plist", b"payload")
        return path

    def manifest(self, filename, sha=None):
        return {"method": "paired-ipcc-outer-selector", "selector_fields": ["IMSI", "ICCID"],
                "selector_sha256": self.digest,
                "packages": [{"role": "forward", "file": filename,
                              "bundle_identifier": "com.apple.test", "bundle_version": "1",
                              "sha256": sha or "a" * 64}]}

    def state(self):
        return {"product": "iPhone16,1", "hardware": "D83AP", "version": "27.0.1",
                "build": "24A446", "slot": "kOne", "udid": self.UDID,
                "imsi": self.IMSI, "iccid": self.ICCID,
                "bundle_identifier": "com.apple.MTS_ru", "bundle_version": "73.0"}

    def assert_outside(self, filename):
        with mock.patch.object(install_prepared_pair, "verify_apple_signatures"):
            with self.assertRaises(BuildError):
                install_prepared_pair.inspect_package(self.pair, "forward",
                                                      self.manifest(filename))

    def test_plain_name_is_accepted_and_digest_checked(self):
        path = self.package()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        with mock.patch.object(install_prepared_pair, "verify_apple_signatures"):
            self.assertEqual(
                install_prepared_pair.inspect_package(self.pair, "forward",
                                                      self.manifest("forward.ipcc", digest)),
                path.read_bytes())
        with mock.patch.object(install_prepared_pair, "verify_apple_signatures"):
            with self.assertRaisesRegex(BuildError, "digest changed"):
                install_prepared_pair.inspect_package(self.pair, "forward",
                                                      self.manifest("forward.ipcc"))

    def test_traversal_absolute_and_nested_names_are_refused_before_any_read(self):
        outside = self.root / "outside.ipcc"
        outside.write_bytes(b"external bytes")
        self.package()
        (self.pair / "nested").mkdir()
        self.package("nested.ipcc", directory=self.pair / "nested")
        for name in ("../outside.ipcc", str(outside), "nested/nested.ipcc",
                     "..\\outside.ipcc", "nested\\nested.ipcc", "..", ".", "",
                     "/etc/hosts"):
            with self.subTest(name=name), \
                    mock.patch.object(Path, "read_bytes",
                                      side_effect=AssertionError("read before the check")):
                self.assert_outside(name)

    def test_symlinks_are_refused_even_when_the_target_is_a_valid_package(self):
        """Ссылка отклоняется сама по себе, а не из-за несовпадения байтов."""
        inside = self.package()
        external = self.package("outside.ipcc", directory=self.root)  # валидный пакет рядом
        (self.pair / "link-out.ipcc").symlink_to(external)
        (self.pair / "link-in.ipcc").symlink_to(inside)
        outside_digest = hashlib.sha256(external.read_bytes()).hexdigest()
        inside_digest = hashlib.sha256(inside.read_bytes()).hexdigest()
        with mock.patch.object(install_prepared_pair, "verify_apple_signatures"):
            for name, digest in (("link-out.ipcc", outside_digest),
                                 ("link-in.ipcc", inside_digest)):
                with self.subTest(name=name):
                    with self.assertRaisesRegex(BuildError, "symbolic link"):
                        install_prepared_pair.inspect_package(
                            self.pair, "forward", self.manifest(name, digest))

    def test_bad_name_stops_the_run_before_marker_and_send(self):
        outside = self.root / "outside.ipcc"
        outside.write_bytes(b"external bytes")
        (self.pair / "manifest.json").write_text(
            json.dumps(self.manifest("../outside.ipcc")), encoding="utf-8")
        args = argparse.Namespace(pair=self.pair, state_dir=self.pair, slot="kOne",
                                  direction="forward", command="install", execute=True,
                                  verify_timeout=0)
        with mock.patch.object(device_lock, "device_lock_path",
                               return_value=self.root / "device.lock"), \
                mock.patch.object(install_prepared_pair, "read_state",
                                  mock.AsyncMock(return_value=self.state())), \
                mock.patch.object(install_prepared_pair, "send_once", mock.AsyncMock()) as sent, \
                mock.patch.object(install_prepared_pair, "restart_once", mock.AsyncMock()) as restarted, \
                mock.patch.object(install_prepared_pair, "verify_apple_signatures"):
            with self.assertRaisesRegex(BuildError, "plain file name"):
                asyncio.run(install_prepared_pair.run(args))
        sent.assert_not_called()
        restarted.assert_not_called()
        self.assertEqual(list(self.pair.glob("*.once")), [], "маркер не создан")
        self.assertEqual(list(self.pair.glob(".*.once")), [], "скрытый маркер не создан")


class HelperErrorPrivacyTests(unittest.TestCase):
    """The prepared-pair helper must not echo identifiers from an exception."""

    UDID = "00008150-001A2B3C4D5E6F70"
    IMSI = "250010123456789"

    def test_main_scrubs_identifiers_from_exception_text(self):
        error = BuildError(f"udid {self.UDID} imsi {self.IMSI} rejected")
        stderr = io.StringIO()
        with mock.patch.object(install_prepared_pair, "run", mock.AsyncMock(side_effect=error)), \
                contextlib.redirect_stderr(stderr):
            code = install_prepared_pair.main(["preflight", "forward"])
        self.assertEqual(code, 2)
        text = stderr.getvalue()
        self.assertNotIn("001A2B3C4D5E6F70", text)
        self.assertNotIn(self.IMSI, text)
        self.assertIn("<private identifier>", text)


if __name__ == "__main__":
    unittest.main()
