import argparse
import asyncio
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import carrier_app
from tools import install_prepared_pair as installer
from tools import read_phone_carrier_state as reader


class LegacyConfirmationTests(unittest.TestCase):
    def test_unhashed_recovery_requires_explicit_confirmation(self):
        legacy = {"bundle_identifier": "com.apple.test", "bundle_version": "1.0"}
        for answer, expected in (("NO", None), ("YES", legacy)):
            with self.subTest(answer=answer), \
                    mock.patch.object(carrier_app, "load_baseline", return_value=None), \
                    mock.patch.object(carrier_app, "recover_legacy_baseline", side_effect=[None, legacy]), \
                    mock.patch.object(carrier_app, "recover_private_state_baseline", return_value=None), \
                    mock.patch.object(carrier_app, "native_firmware_version", return_value=None), \
                    mock.patch.object(carrier_app, "baseline_path"), \
                    mock.patch.object(carrier_app, "make_private_dir"), \
                    mock.patch.object(carrier_app, "selector_digest", return_value="digest"), \
                    mock.patch.object(carrier_app, "write_receipt"), \
                    mock.patch("builtins.input", return_value=answer):
                self.assertEqual(carrier_app.remember_baseline({}), expected)


class IdentityTests(unittest.IsolatedAsyncioTestCase):
    async def read(self, row, root, second=None):
        values = {reader.IMSI_KEY: root[0], reader.ICCID_KEY: root[1]}
        if second:
            values.update({reader.IMSI_KEY + "2": second[0], reader.ICCID_KEY + "2": second[1]})
        async def get_value(key=None):
            return values if key is None else [row] if key == "CarrierBundleInfoArray" else values.get(key, "")
        device = SimpleNamespace(get_value=mock.AsyncMock(side_effect=get_value), close=mock.AsyncMock())
        usb = SimpleNamespace(connection_type="USB", serial="phone-a")
        with mock.patch("pymobiledevice3.usbmux.list_devices", mock.AsyncMock(return_value=[usb])), \
                mock.patch("pymobiledevice3.lockdown.create_using_usbmux", mock.AsyncMock(return_value=device)):
            return (await reader.read_states())["lines"][0]

    async def test_rejects_conflicts_and_uncorroborated_partial_sources(self):
        cases = [({reader.ICCID_KEY: "card-a"}, ("subscriber-b", "card-b")),
                 ({reader.IMSI_KEY: "subscriber-a"}, ("subscriber-b", "card-b")),
                 ({reader.ICCID_KEY: "card-a"}, ("subscriber-b", ""))]
        for row, source in cases:
            with self.subTest(case=row):
                result = await self.read(row, source)
                self.assertFalse(result["imsi"] and result["iccid"])

    async def test_corroborated_pair_is_allowed(self):
        result = await self.read({reader.ICCID_KEY: "card-a"}, ("subscriber-a", "card-a"))
        self.assertEqual((result["imsi"], result["iccid"]), ("subscriber-a", "card-a"))
        self.assertFalse(result["conflict"])

    async def test_ambiguous_dual_source_is_rejected(self):
        result = await self.read({"Slot": "kTwo"}, ("subscriber-a", "card-a"),
                                 ("subscriber-b", "card-b"))
        self.assertTrue(result["conflict"])
        self.assertFalse(result["imsi"] and result["iccid"])


class ResetEvidenceTests(unittest.TestCase):
    def test_interleaved_unscoped_results_never_correlate(self):
        events = ['"kInstallResult": false', "Install bundle: unrelated",
                  "No symlinks available", "Deleting Bundle Carrier Bundles/iPhone/target",
                  '"kInstallResult": true', '"kInstallResult": false']
        mark = datetime(2026, 11, 27, 16, 14, 0, tzinfo=timezone.utc)
        evidence = {"baseline_ts": mark}
        for index, event in enumerate(events):
            carrier_app._note_reset_message(event, "target", evidence,
                                            event_time=mark + timedelta(seconds=index + 1))
            self.assertNotIn("result", evidence)
            self.assertNotIn("transaction_correlated", evidence)
        self.assertTrue(evidence["removed"])

    def test_order_and_selector_do_not_correlate_generic_results(self):
        scenarios = [
            ['"kInstallResult": false', "Install bundle: other", "No symlinks available"],
            ["Install bundle: target", "No symlinks available", '"kInstallResult": false'],
            ["Deleting Bundle Carrier Bundles/iPhone/target", '"kInstallResult": true',
             "Install bundle: target", '"kInstallResult": false'],
            ["Install bundle: target", "Deleting Bundle Carrier Bundles/iPhone/target",
             '"kInstallResult": false selector=target'],
        ]
        for events in scenarios:
            with self.subTest(events=events):
                evidence = {}
                for event in events:
                    carrier_app._note_reset_message(event, "target", evidence)
                    self.assertNotIn("result", evidence)
                    self.assertIsNot(evidence.get("transaction_correlated"), True)
                self.assertEqual(bool(evidence.get("install_seen")), "Install bundle: target" in events)


class ResetWatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_initialization_failure_and_silent_stream_never_signal_started(self):
        for mode in ("failure", "silent"):
            class Trace:
                def __init__(self, lockdown): pass
                async def __aenter__(self): return self
                async def __aexit__(self, *args): return False
                async def get_pid_list(self):
                    return {"Payload": {"1": {"ProcessName": "CommCenter"}}}
                async def syslog(self, pid):
                    if mode == "failure":
                        raise OSError("stream initialization failed")
                    await asyncio.Event().wait()
                    yield None
            services = types.ModuleType("pymobiledevice3.services")
            services.__path__ = []
            trace = types.ModuleType("pymobiledevice3.services.os_trace")
            trace.OsTraceService = Trace
            device = SimpleNamespace(close=mock.AsyncMock())
            started, answered, evidence = asyncio.Event(), asyncio.Event(), {}
            with self.subTest(mode=mode), \
                    mock.patch.dict(sys.modules, {"pymobiledevice3.services": services,
                                                "pymobiledevice3.services.os_trace": trace}), \
                    mock.patch("pymobiledevice3.lockdown.create_using_usbmux",
                               mock.AsyncMock(return_value=device)):
                try:
                    await asyncio.wait_for(carrier_app.watch_reset_answer(
                        None, "target", started, answered, evidence), 0.02)
                except asyncio.TimeoutError:
                    self.assertEqual(mode, "silent")
                self.assertFalse(started.is_set())
                self.assertFalse(answered.is_set())
                self.assertIs(evidence["transaction_correlated"], False)
                device.close.assert_awaited_once()

    async def test_unscoped_result_does_not_stop_watcher_and_timeout_is_unknown(self):
        seen = []
        class Trace:
            def __init__(self, lockdown):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def get_pid_list(self):
                return {"Payload": {"1": {"ProcessName": "CommCenter"}}}
            async def syslog(self, pid):
                for message in ('"kInstallResult": false', "Install bundle: target",
                                "Deleting Bundle Carrier Bundles/iPhone/target",
                                '"kInstallResult": true'):
                    seen.append(message)
                    yield SimpleNamespace(message=message)
                await asyncio.Event().wait()
        services = types.ModuleType("pymobiledevice3.services")
        services.__path__ = []
        trace_module = types.ModuleType("pymobiledevice3.services.os_trace")
        trace_module.OsTraceService = Trace
        device = SimpleNamespace(close=mock.AsyncMock())
        started, answered, evidence = asyncio.Event(), asyncio.Event(), {}
        with mock.patch.dict(sys.modules, {"pymobiledevice3.services": services,
                                           "pymobiledevice3.services.os_trace": trace_module}), \
                mock.patch("pymobiledevice3.lockdown.create_using_usbmux", mock.AsyncMock(return_value=device)):
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(carrier_app.watch_reset_answer(None, "target", started, answered, evidence), 0.02)
        self.assertEqual(len(seen), 4)
        self.assertTrue(started.is_set())
        self.assertFalse(answered.is_set())
        self.assertIs(evidence["transaction_correlated"], False)
        self.assertTrue(evidence["install_seen"])
        # Deletion seen while our reset has not been sent yet proves nothing:
        # it may belong to an earlier operation on the same SIM.
        self.assertNotIn("removed", evidence)
        self.assertNotIn("result", evidence)
        device.close.assert_awaited_once()

    async def test_deletion_after_send_is_attributed_to_this_request(self):
        seen = []

        class Trace:
            def __init__(self, lockdown):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def get_pid_list(self):
                return {"Payload": {"1": {"ProcessName": "CommCenter"}}}
            async def syslog(self, pid):
                # Первая запись становится отметкой до отправки, поэтому
                # удаление обязано прийти следующей: время записи — на телефоне.
                mark = datetime(2026, 11, 27, 16, 14, 0, tzinfo=timezone.utc)
                for index, message in enumerate(("No symlinks available",
                                                 "Deleting Bundle Carrier Bundles/iPhone/target")):
                    seen.append(message)
                    yield SimpleNamespace(message=message,
                                          timestamp=mark + timedelta(seconds=index))
                await asyncio.Event().wait()

        services = types.ModuleType("pymobiledevice3.services")
        services.__path__ = []
        trace_module = types.ModuleType("pymobiledevice3.services.os_trace")
        trace_module.OsTraceService = Trace
        device = SimpleNamespace(close=mock.AsyncMock())
        started, answered, evidence = asyncio.Event(), asyncio.Event(), {"send_started": True}
        with mock.patch.dict(sys.modules, {"pymobiledevice3.services": services,
                                           "pymobiledevice3.services.os_trace": trace_module}), \
                mock.patch("pymobiledevice3.lockdown.create_using_usbmux", mock.AsyncMock(return_value=device)):
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(carrier_app.watch_reset_answer(None, "target", started, answered, evidence), 0.02)
        self.assertTrue(evidence["removed"])
        self.assertNotIn("result", evidence)


class ResetLivenessTests(unittest.IsolatedAsyncioTestCase):
    async def test_failure_timeout_and_changed_presend_state_prevent_send(self):
        for mode in ("failure", "timeout", "stops", "changed"):
            async def watcher(serial, selector, started, answered, evidence):
                if mode == "failure":
                    evidence["log_error"] = "OSError"
                    return
                if mode != "timeout":
                    started.set()
                if mode == "stops":
                    await asyncio.sleep(0)
                    return
                await asyncio.Event().wait()
            item = {"state": {"slot": "kOne", "udid": "device-a"},
                    "digest": "digest", "selector": "target", "payload": b"test"}
            initial = {"udid": "device-a", "lines": []}
            current = {"udid": "device-b" if mode == "changed" else "device-a", "lines": []}
            send = mock.AsyncMock()
            with self.subTest(mode=mode), \
                    mock.patch.object(carrier_app, "read_states", mock.AsyncMock(side_effect=[initial, current])), \
                    mock.patch.object(carrier_app, "log_overview"), \
                    mock.patch.object(carrier_app, "_reset_line", return_value={}), \
                    mock.patch.object(carrier_app, "watch_reset_answer", side_effect=watcher), \
                    mock.patch.object(carrier_app, "send_once", send), \
                    mock.patch.object(carrier_app, "RESET_LOG_START_TIMEOUT", 0.01), \
                    mock.patch.object(carrier_app, "RESET_LOG_SETTLE", 0.01):
                self.assertEqual(await carrier_app.execute_reset([item]), 2)
                send.assert_not_awaited()


class RestartVerificationTests(unittest.IsolatedAsyncioTestCase):
    async def verify(self, devices, state, timeout=1.0):
        # Время управляется тестом: часы подставляются явно, а шаг опроса
        # сдвигает их сам. Результат не зависит от загрузки машины.
        args = argparse.Namespace(slot="test", direction="forward", verify_timeout=timeout)
        clock = {"now": 0.0}

        async def poll():
            return devices.pop(0) if len(devices) > 1 else devices[0]

        async def step(delay):
            clock["now"] += delay if delay > 0 else 0.001

        with mock.patch("pymobiledevice3.usbmux.list_devices", side_effect=poll), \
                mock.patch.object(installer, "read_state", mock.AsyncMock(return_value=state)), \
                mock.patch.object(installer, "check_state"), \
                mock.patch.object(installer, "VERIFY_POLL_INTERVAL", 0.25), \
                mock.patch.object(installer.asyncio, "sleep", step):
            return await installer.wait_for_verified_state(
                args, {}, "com.apple.test", "1.0", "phone-a", clock=lambda: clock["now"])

    async def test_reboot_and_same_phone_required(self):
        phone = SimpleNamespace(connection_type="USB", serial="phone-a")
        good = {"udid": "phone-a", "bundle_identifier": "com.apple.test", "bundle_version": "1.0"}
        wrong = dict(good, udid="phone-b")
        self.assertIsNone(await self.verify([[phone]], good))
        self.assertIsNone(await self.verify([[], [phone]], wrong))
        self.assertEqual(await self.verify([[], [phone]], good), good)
        self.assertIsNone(await self.verify([[]], good))

    async def test_deadline_is_enforced_on_the_injected_clock(self):
        """Дедлайн считается по подставленным часам, а не по реальному времени."""
        phone = SimpleNamespace(connection_type="USB", serial="phone-a")
        good = {"udid": "phone-a", "bundle_identifier": "com.apple.test", "bundle_version": "1.0"}
        self.assertIsNone(await self.verify([[], [phone]], good, timeout=0.1))


if __name__ == "__main__":
    unittest.main()
