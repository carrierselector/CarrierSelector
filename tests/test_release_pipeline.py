"""Exercise the Ubuntu release scripts locally without calling GitHub."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
PLATFORMS = ('Linux-x64', 'Windows-x64', 'macOS-Apple-Silicon', 'macOS-Intel')


@unittest.skipUnless(os.name == 'posix' and shutil.which('sha256sum'),
                     'Ubuntu release scripts require POSIX shell and sha256sum')
class ReleasePipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.source = self.base / 'uploads'
        self.source.mkdir()
        self.dest = self.base / 'dist'
        self.env = dict(os.environ, RELEASE_TAG='v6.5.2')
        # Test fixtures must never appear as real release evidence in a CI summary.
        self.env.pop('GITHUB_STEP_SUMMARY', None)

    def archives(self, count=4):
        for platform in PLATFORMS[:count]:
            folder = self.source / platform / 'gui' / 'out'
            folder.mkdir(parents=True)
            (folder / f'CarrierSelector-v6.5.2-{platform}.zip').write_bytes(platform.encode())

    def script(self, name, *args):
        return subprocess.run(['bash', str(ROOT / '.github' / 'scripts' / name),
                               *map(str, args)], cwd=ROOT, env=self.env,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def prepare(self):
        return self.script('prepare-release.sh', self.source, self.dest)

    def test_four_flat_names_and_real_checksum_verification(self):
        self.archives()
        result = self.prepare()
        self.assertEqual(result.returncode, 0, result.stdout)
        lines = (self.dest / 'SHA256SUMS.txt').read_text().splitlines()
        self.assertEqual(len(lines), 4)
        self.assertTrue(all('/' not in line for line in lines))
        self.assertEqual(result.stdout.count(': OK'), 4)

    def test_three_archives_cannot_create_manifest(self):
        self.archives(3)
        result = self.prepare()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Expected four ZIPs', result.stdout)
        self.assertFalse(self.dest.exists())

    def test_name_version_and_duplicate_platform_gates(self):
        for replacement in ('bad.zip', 'CarrierSelector-v6.5.3-Linux-x64.zip',
                            'CarrierSelector-v6.5.2-Windows-x64.zip'):
            with self.subTest(replacement=replacement):
                shutil.rmtree(self.source)
                self.source.mkdir()
                self.archives()
                source = next(self.source.rglob('*Linux*.zip'))
                source.rename(source.with_name(replacement))
                result = self.prepare()
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertFalse(self.dest.exists())

    def test_tag_must_match_asset_version(self):
        self.archives()
        self.env['RELEASE_TAG'] = 'v6.5.3'
        result = self.prepare()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Tag/asset version mismatch', result.stdout)

    def fake_github(self, existing='', corrupt=False, remote_sha=None):
        """Replace only the network CLI; hashing/copy/comparison remain real."""
        self.archives()
        result = self.prepare()
        self.assertEqual(result.returncode, 0, result.stdout)
        binary = self.base / 'bin'
        binary.mkdir()
        fake = binary / 'gh'
        fake.write_text('''#!/usr/bin/env python3
import json, os, pathlib, shutil, sys
args = sys.argv[1:]
with open(os.environ['CALLS'], 'a') as stream:
    stream.write(json.dumps(args) + '\\n')
if args[0] == 'api':
    if any('/commits/' in arg for arg in args):
        print(os.environ['REMOTE_SHA'])
    else:
        print(os.environ['EXISTING'])
elif args[:2] == ['release', 'download']:
    dest = pathlib.Path(args[args.index('--dir') + 1])
    for source in pathlib.Path(os.environ['ASSETS']).iterdir():
        shutil.copyfile(source, dest / source.name)
    if os.environ['CORRUPT'] == '1':
        next(dest.glob('*.zip')).write_bytes(b'corrupt download')
elif args[:2] == ['release', 'view']:
    print('true')
elif args[:2] not in (['release', 'create'], ['release', 'upload']):
    raise SystemExit('Unexpected gh call')
''')
        fake.chmod(0o755)
        sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
        self.calls = self.base / 'calls.jsonl'
        self.env.update(PATH=str(binary) + os.pathsep + self.env['PATH'],
                        GH_REPO='example/fixture', RELEASE_SHA=sha,
                        REMOTE_SHA=remote_sha or sha, EXISTING=existing,
                        ASSETS=str(self.dest), CALLS=str(self.calls),
                        CORRUPT=str(int(corrupt)), GITHUB_STEP_SUMMARY=str(self.base / 'summary'))

    def draft(self):
        return self.script('draft-release.sh', self.dest, self.base / 'verify')

    def test_published_release_is_not_changed(self):
        self.fake_github(existing='false')
        result = self.draft()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Refusing to change a published release', result.stdout)
        self.assertNotIn('"upload"', self.calls.read_text())
        self.assertNotIn('"create"', self.calls.read_text())

    def test_remote_tag_mismatch_stops_before_release_mutation(self):
        self.fake_github(remote_sha='0' * 40)
        result = self.draft()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Remote tag no longer points', result.stdout)
        self.assertNotIn('"release"', self.calls.read_text())

    def test_draft_creation_and_repeated_upload_verify_exact_bytes(self):
        self.fake_github()
        result = self.draft()
        self.assertEqual(result.returncode, 0, result.stdout)
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        create = next(call for call in calls if call[:2] == ['release', 'create'])
        self.assertIn('--draft', create)
        self.assertIn('--verify-tag', create)
        shutil.rmtree(self.base / 'verify')
        self.calls.write_text('')
        self.env['EXISTING'] = 'true'
        result = self.draft()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertNotIn('"create"', self.calls.read_text())
        self.assertIn('"--clobber"', self.calls.read_text())

    def test_downloaded_byte_mismatch_fails(self):
        self.fake_github(existing='true', corrupt=True)
        result = self.draft()
        self.assertNotEqual(result.returncode, 0)


if __name__ == '__main__':
    unittest.main()
