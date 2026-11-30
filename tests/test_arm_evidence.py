"""ARM release gate: capacity may be tolerated, nothing else."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == 'posix' and shutil.which('bash') and shutil.which('python3'),
                     'ARM evidence verifier requires POSIX shell and python3')
class ArmEvidenceTests(unittest.TestCase):
    """The ARM release gate may tolerate proven capacity, nothing else."""

    SHA = 'a' * 40
    RUN_URL = 'https://example.invalid/run/1'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        fake = self.bin / 'gh'
        fake.write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
if not args or args[0] != 'api':
    raise SystemExit('unexpected gh call: ' + ' '.join(args))
path = args[1].split('?', 1)[0]
scenario = json.loads(pathlib.Path(os.environ['SCENARIO']).read_text())
if path.endswith('/jobs'):
    print(json.dumps({'jobs': scenario['jobs']}))
elif path.endswith('/annotations'):
    print(json.dumps(scenario['annotations']))
elif path.endswith('/runs'):
    counter = pathlib.Path(os.environ['STATE_FILE'])
    seen = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(seen + 1))
    sequence = scenario['runs_sequence']
    print(json.dumps({'workflow_runs': sequence[min(seen, len(sequence) - 1)]}))
else:
    raise SystemExit('unexpected endpoint: ' + path)
''')
        fake.chmod(0o755)
        self.summary = self.base / 'summary.md'
        self.env = dict(
            os.environ,
            PATH=str(self.bin) + os.pathsep + os.environ['PATH'],
            GH_REPO='example/fixture',
            RELEASE_SHA=self.SHA,
            ARM_WORKFLOW='arm-tests.yml',
            ARM_WAIT_SECONDS='1',
            ARM_POLL_SECONDS='0',
            GITHUB_STEP_SUMMARY=str(self.summary),
            STATE_FILE=str(self.base / 'polls'),
            SCENARIO=str(self.base / 'scenario.json'),
        )
        self.env.pop('GH_TOKEN', None)

    def scenario(self, runs, jobs=(), annotations=()):
        (self.base / 'scenario.json').write_text(json.dumps({
            'runs_sequence': [[dict(run) for run in runs]],
            'jobs': [dict(job) for job in jobs],
            'annotations': [dict(item) for item in annotations],
        }))

    @staticmethod
    def _run_fixture(conclusion, status='completed', sha=None, event='push'):
        return {
            'id': 1, 'status': status, 'conclusion': conclusion,
            'html_url': ArmEvidenceTests.RUN_URL,
            'head_sha': sha or ArmEvidenceTests.SHA,
            'created_at': '2026-11-30T17:00:00Z', 'event': event,
        }

    @staticmethod
    def job(conclusion, steps=30, name='Tests macos-15', runner_id=None, labels=('macos-15',)):
        if runner_id is None:
            runner_id = 0 if conclusion == 'cancelled' else 424242
        return {'id': 11, 'name': name, 'conclusion': conclusion,
                'steps': [{'name': f'step {index}'} for index in range(steps)],
                'runner_id': runner_id, 'labels': list(labels)}

    def verify(self):
        return subprocess.run(
            ['bash', str(ROOT / '.github' / 'scripts' / 'verify-arm-evidence.sh')],
            cwd=ROOT, env=self.env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def test_successful_arm_run_passes(self):
        self.scenario([self._run_fixture('success')], [self.job('success')])
        result = self.verify()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn('ARM tests succeeded', result.stdout)
        self.assertIn('executed and passed', self.summary.read_text())

    def test_capacity_cancellation_before_start_is_tolerated_with_quote(self):
        message = 'The job was not acquired by Runner of type hosted even after multiple attempts'
        self.scenario([self._run_fixture('failure')], [self.job('cancelled', steps=0)],
                      [{'annotation_level': 'failure', 'message': message}])
        result = self.verify()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn('cancelled before runner acquisition', result.stdout)
        summary = self.summary.read_text()
        self.assertIn(message, summary)
        self.assertIn('did not execute', summary)
        self.assertIn(self.RUN_URL, summary)

    def test_executed_arm_failure_is_not_tolerated(self):
        self.scenario([self._run_fixture('failure')], [self.job('failure', steps=30)])
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('real ARM test failure', result.stdout)

    def test_manual_run_cancellation_is_rejected(self):
        self.scenario([self._run_fixture('cancelled')], [self.job('cancelled', steps=0)])
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('cancelled at the run level', result.stdout)

    def test_unsupported_runner_configuration_is_not_capacity(self):
        message = "The configuration 'macos-14-arm64-us-default' is not supported"
        self.scenario([self._run_fixture('failure')], [self.job('cancelled', steps=0)],
                      [{'annotation_level': 'failure', 'message': message}])
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('unsupported runner configuration', result.stdout)

    def test_cancellation_without_annotation_is_rejected(self):
        self.scenario([self._run_fixture('failure')], [self.job('cancelled', steps=0)])
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('without the GitHub capacity annotation', result.stdout)

    def test_missing_evidence_within_bound_fails(self):
        self.scenario([])
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('unavailable within bound', result.stdout)

    def test_queued_run_is_waited_for_then_accepted(self):
        (self.base / 'scenario.json').write_text(json.dumps({
            'runs_sequence': [[self._run_fixture('success', status='queued')],
                              [self._run_fixture('success')]],
            'jobs': [self.job('success')],
            'annotations': [],
        }))
        self.env['ARM_WAIT_SECONDS'] = '20'
        result = self.verify()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn('is queued, waiting', result.stdout)

    def test_run_for_another_commit_is_not_evidence(self):
        self.scenario([self._run_fixture('success', sha='b' * 40)], [self.job('success')])
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('unavailable within bound', result.stdout)

    def test_cancelled_after_runner_assignment_is_rejected(self):
        # Early runner assignment means the job could have run: not capacity.
        self.scenario([self._run_fixture('failure')],
                      [self.job('cancelled', steps=0, runner_id=777)],
                      [{'annotation_level': 'failure',
                        'message': 'The job was not acquired by Runner of type hosted even after multiple attempts'}])
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('after a runner', result.stdout)

    def test_cancelled_with_wrong_runner_labels_is_rejected(self):
        self.scenario([self._run_fixture('failure')],
                      [self.job('cancelled', steps=0, labels=('ubuntu-latest',))],
                      [{'annotation_level': 'failure',
                        'message': 'The job was not acquired by Runner of type hosted even after multiple attempts'}])
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('macOS arm64 job was expected', result.stdout)

    def test_truncated_capacity_annotation_is_rejected(self):
        self.scenario([self._run_fixture('failure')], [self.job('cancelled', steps=0)],
                      [{'annotation_level': 'failure',
                        'message': 'the job was not acquired by runner'}])
        result = self.verify()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('without the GitHub capacity annotation', result.stdout)
