import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
LAUNCHERS = (("CarrierSelector.sh", "/bin/sh"), ("CarrierSelector.command", "/bin/zsh"))


class PythonLauncherTests(unittest.TestCase):
    def run_launcher(self, script, shell, minor, alias):
        if not Path(shell).exists():
            self.skipTest(f"{shell} unavailable")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker = root / "start-called"
            fake = root / alias
            fake.write_text('''#!/bin/sh
if [ "$1" = "-c" ]; then
  exec "$SYSTEM_PYTHON" -c 'import sys; sys.version_info=(3,int(sys.argv[1])); exec(sys.argv[2])' "$FAKE_MINOR" "$2"
fi
: > "$LAUNCH_MARKER"
exit 0
''')
            fake.chmod(0o755)
            (root / "dirname").symlink_to("/usr/bin/dirname")
            env = dict(os.environ, PATH=str(root), SYSTEM_PYTHON=sys.executable,
                       FAKE_MINOR=str(minor), LAUNCH_MARKER=str(marker))
            result = subprocess.run([shell, str(ROOT / "python_assets" / script)],
                                    input="\n", text=True, capture_output=True, env=env, timeout=10)
            return result.returncode, result.stdout, marker.exists()

    def test_unsupported_versions_are_rejected_before_start(self):
        for script, shell in LAUNCHERS:
            for minor in (10, 11):
                for alias in ("python3", f"python3.{minor}"):
                    with self.subTest(script=script, minor=minor, alias=alias):
                        code, output, invoked = self.run_launcher(script, shell, minor, alias)
                        self.assertEqual(code, 2, output)
                        self.assertIn("3.12", output)
                        self.assertFalse(invoked, "start.py must not run for unsupported Python")

    def test_supported_interpreter_starts_app(self):
        for script, shell in LAUNCHERS:
            for alias in ("python3", "python3.12"):
                with self.subTest(script=script, alias=alias):
                    code, _, invoked = self.run_launcher(script, shell, 12, alias)
                    self.assertEqual(code, 0)
                    self.assertTrue(invoked)


if __name__ == "__main__":
    unittest.main()
