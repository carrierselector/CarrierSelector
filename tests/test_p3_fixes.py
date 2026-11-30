import argparse
import asyncio
import hashlib
import io
import json
import os
import plistlib
import re
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest import mock

from tools import build_selector_ipcc as builder
from tools import install_prepared_pair as installer
from tools import package_release
from python_assets import start


class PackageInspectionTests(unittest.TestCase):
    def package(self, directory, duplicate=False):
        path = directory / 'package.ipcc'
        selector = 'test.bundle'
        root = 'Payload/' + selector + '/'
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr(root, b'')
            archive.writestr(root + 'Info.plist', plistlib.dumps({'CFBundleIdentifier': 'com.apple.test', 'CFBundleVersion': '1'}))
            archive.writestr(root + 'carrier.plist', b'payload')
            if duplicate:
                archive.writestr(root + 'carrier.plist', b'other')
        manifest = {'selector_sha256': hashlib.sha256(selector.encode()).hexdigest(),
                    'packages': [{'role': 'forward', 'file': path.name, 'bundle_identifier': 'com.apple.test',
                                  'bundle_version': '1', 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}]}
        return path, manifest

    def test_metadata_and_signatures_use_hashed_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            path, manifest = self.package(directory)
            original = path.read_bytes()
            real_read = Path.read_bytes
            def replace_after_read(target):
                data = real_read(target)
                if target == path:
                    path.write_bytes(b'replaced')
                return data
            with mock.patch.object(Path, 'read_bytes', replace_after_read), \
                    mock.patch.object(installer, 'verify_apple_signatures') as verify:
                self.assertEqual(installer.inspect_package(directory, 'forward', manifest), original)
            self.assertEqual(verify.call_args.args[0]['carrier.plist'], b'payload')

    def test_signature_failure_and_duplicates_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            _, manifest = self.package(directory)
            with mock.patch.object(installer, 'verify_apple_signatures', side_effect=builder.BuildError('invalid signature')):
                with self.assertRaises(builder.BuildError):
                    installer.inspect_package(directory, 'forward', manifest)
            _, manifest = self.package(directory, duplicate=True)
            with self.assertRaises(builder.BuildError):
                installer.inspect_package(directory, 'forward', manifest)


class ReceiptTests(unittest.TestCase):
    def test_replace_failure_preserves_old_receipt_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'baseline.json'
            path.write_text('{"old": true}')
            with mock.patch.object(installer.os, 'replace', side_effect=OSError('failure')):
                with self.assertRaises(OSError):
                    installer.write_receipt(path, {'new': True})
            self.assertEqual(json.loads(path.read_text()), {'old': True})
            self.assertEqual(list(Path(temp).iterdir()), [path])
            installer.write_receipt(path, {'new': True})
            self.assertEqual(json.loads(path.read_text()), {'new': True})
            if os.name == 'posix':
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class ReleaseChecksumTests(unittest.TestCase):
    def test_recursive_checksum_covers_runtime_and_catalog(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ('runtime/python.exe', 'app/embedded_catalog/catalog.json', 'app/main.py'):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(name)
            package_release.write_sums(root)
            lines = (root / 'SHA256.txt').read_text().splitlines()
            names = [line.split('  ', 1)[1] for line in lines]
            self.assertEqual(names, ['app/embedded_catalog/catalog.json', 'app/main.py', 'runtime/python.exe'])
            (root / 'runtime/python.exe').write_text('changed')
            expected = lines[-1].split('  ', 1)[0]
            self.assertNotEqual(expected, package_release.sha256(root / names[-1]))


class GidTests(unittest.TestCase):
    def test_builder_rejects_gid_before_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for mode in ('argument', 'state'):
                output = root / mode
                state = root / 'state.json'
                state.write_text(json.dumps({'imsi': '1', 'iccid': '2', 'gid1': 'AA'}))
                args = argparse.Namespace(state_json=state if mode == 'state' else None,
                                          imsi='1', iccid='2', gid1='AA' if mode == 'argument' else None,
                                          output=output)
                with self.assertRaisesRegex(builder.BuildError, 'GID1'):
                    builder.build_pair(args)
                self.assertFalse(output.exists())


class MarkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_definite_no_send_clears_marker(self):
        for error, cleared in ((installer.InstallRejectedError('rejected'), True),
                               (installer.PreTransferConnectionError('not sent'), True),
                               (installer.InstallResultUnknownError('unknown'), False)):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                manifest = {'selector_sha256': 's', 'packages': [{'role': 'forward', 'bundle_identifier': 'com.apple.test',
                                                                   'bundle_version': '1', 'sha256': 'x'}]}
                args = argparse.Namespace(pair=root, state_dir=root, slot='one', direction='forward', command='switch', execute=True)
                state = {'udid': 'mock-device', 'imsi': '250011234567890',
                         'iccid': '8970101234567890123',
                         'bundle_identifier': 'com.apple.other', 'bundle_version': '1'}
                with mock.patch('carrier_app.state_root', return_value=root), \
                        mock.patch.object(installer, 'load_manifest', return_value=manifest), \
                        mock.patch.object(installer, 'inspect_package', return_value=b'payload'), \
                        mock.patch.object(installer, 'read_state', mock.AsyncMock(return_value=state)), \
                        mock.patch.object(installer, 'check_state'), \
                        mock.patch.object(installer, 'send_once', mock.AsyncMock(side_effect=error)):
                    with self.assertRaises(type(error)):
                        await installer.run(args)
                self.assertEqual(not list(root.glob('*.once')), cleared)

    async def test_restart_uncertainty_keeps_marker(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manifest = {'selector_sha256': 's', 'packages': [{'role': 'forward', 'bundle_identifier': 'com.apple.test',
                                                               'bundle_version': '1', 'sha256': 'x'}]}
            args = argparse.Namespace(pair=root, state_dir=root, slot='one', direction='forward', command='switch', execute=True)
            state = {'udid': 'mock-device', 'imsi': '250011234567890',
                     'iccid': '8970101234567890123',
                     'bundle_identifier': 'com.apple.other', 'bundle_version': '1'}
            with mock.patch('carrier_app.state_root', return_value=root), \
                    mock.patch.object(installer, 'load_manifest', return_value=manifest), \
                    mock.patch.object(installer, 'inspect_package', return_value=b'payload'), \
                    mock.patch.object(installer, 'read_state', mock.AsyncMock(return_value=state)), \
                    mock.patch.object(installer, 'check_state'), \
                    mock.patch.object(installer, 'send_once', mock.AsyncMock()), \
                    mock.patch.object(installer, 'restart_once', mock.AsyncMock(
                        side_effect=installer.RestartResultUnknownError('unknown'))):
                with self.assertRaises(installer.RestartResultUnknownError):
                    await installer.run(args)
            self.assertEqual(len(list(root.glob('*.once'))), 1)


class VersionTests(unittest.TestCase):
    def test_python_and_dependency_gates(self):
        self.assertEqual(start.MIN_PYTHON, (3, 12))
        for pmd, crypto, expected in [('11.49.1', '43.0.0', True), ('11.55', '43.0.0', False),
                                      ('11.49.1', '42.0.0', False)]:
            with self.subTest(pmd=pmd, crypto=crypto), mock.patch('importlib.metadata.version', side_effect=[pmd, crypto]):
                self.assertEqual(start.dependencies_ready(), expected)


class ReadmeVersionTests(unittest.TestCase):
    """Archives ship these files verbatim, so a stale header reaches users."""

    def test_every_archive_readme_names_the_current_version(self):
        version = package_release.app_version()
        readmes = [
            Path('mac_assets/README-Apple-Silicon.txt'),
            Path('mac_assets/README-Intel.txt'),
            Path('linux_assets/README.txt'),
            Path('windows_assets/README.txt'),
        ]
        for readme in readmes:
            with self.subTest(readme=str(readme)):
                first = readme.read_text(encoding='utf-8').splitlines()[0]
                self.assertIn(f'v.{version}', first)
                self.assertIn(f'ЧТО НОВОГО В v{version}', readme.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()


class WorkflowGuardTests(unittest.TestCase):
    """The workflows must fail on a broken launch and on a shrinking test suite."""

    def read(self, name):
        return Path('.github/workflows') .joinpath(name).read_text(encoding='utf-8')

    def test_smoke_test_reports_a_non_zero_exit_instead_of_masking_it(self):
        build = self.read('gui-ci.yml')
        self.assertIn('sys.exit(1)', build)
        self.assertIn('CarrierSelector v.', build)

    def test_each_workflow_runs_the_discovery_check(self):
        # Общие тестовые шаги вынесены в composite action: проверка должна
        # находиться либо в самом workflow, либо в действии, которое он
        # вызывает. Ссылка на несуществующее действие — отдельная ошибка.
        for name in ('gui-ci.yml', 'tests.yml', 'arm-tests.yml'):
            with self.subTest(workflow=name):
                sources = [self.read(name)]
                for local in re.findall(r'uses:\s*(\./\.github/actions/[\w./-]+)',
                                        sources[0]):
                    action = Path(local) / 'action.yml'
                    self.assertTrue(action.is_file(), f'{name}: нет {action}')
                    sources.append(action.read_text(encoding='utf-8'))
                self.assertTrue(
                    any('python tools/check_test_discovery.py' in source
                        for source in sources),
                    f'{name} не запускает проверку обнаружения тестов')


class DiscoveryCheckTests(unittest.TestCase):
    """tools/check_test_discovery.py must catch a file that stopped running."""

    def test_the_real_suite_loses_no_file(self):
        from tools import check_test_discovery
        self.assertEqual([], check_test_discovery.missing_modules(Path('tests')))

    def test_a_file_without_tests_is_reported(self):
        from tools import check_test_discovery
        stem = f'test_fixture_{uuid.uuid4().hex}'
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / f'{stem}_cases.py').write_text(
                'import unittest\n\nclass T(unittest.TestCase):\n'
                '    def test_ok(self):\n        pass\n', encoding='utf-8')
            (root / f'{stem}_nothing.py').write_text('"""No tests here."""\n', encoding='utf-8')
            self.assertEqual([f'{stem}_nothing'], check_test_discovery.missing_modules(root))

    def test_main_fails_when_a_file_is_missing_from_discovery(self):
        from tools import check_test_discovery
        stem = f'test_fixture_{uuid.uuid4().hex}'
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / f'{stem}.py').write_text('"""No tests here."""\n', encoding='utf-8')
            self.assertEqual(1, check_test_discovery.main(['prog', str(root)]))
