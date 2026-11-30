"""One macos-15 grant must serve ARM tests, packaging and acceptance."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ArmConsolidationTests(unittest.TestCase):
    def read(self, name):
        return (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")

    def test_arm_package_job_runs_the_shared_tests(self):
        text = self.read("gui-ci.yml")
        self.assertIn("uses: ./.github/actions/platform-tests", text)
        self.assertIn("if: matrix.label == 'macOS-ARM64'", text)
        # Тесты не должны быть отключаемыми: никакого continue-on-error.
        self.assertNotIn("continue-on-error", text)

    def test_arm_acceptance_runs_inside_the_build_job(self):
        text = self.read("gui-ci.yml")
        self.assertIn("acceptance/accept_zip.py", text)
        self.assertIn("name: CarrierSelector-zip-macOS-Apple-Silicon", text)
        self.assertIn("if-no-files-found: error", text)

    def test_acceptance_workflow_no_longer_duplicates_the_arm_platform(self):
        # ARM-приёмка живёт в сборочном job gui-ci.yml; отдельный job требовал
        # бы вторую выдачу macos-15. Job-level if не может читать matrix,
        # поэтому ARM просто исключён из матрицы accept.
        acceptance = self.read("acceptance.yml")
        self.assertNotIn("macOS-Apple-Silicon", acceptance)
        self.assertNotIn("skip_macos_arm", acceptance)
        self.assertIn("acceptance/accept_zip.py", self.read("gui-ci.yml"))

    def test_publish_needs_build_and_accept_only(self):
        text = self.read("release.yml")
        self.assertIn("needs: [build, accept]", text)
        self.assertNotIn("verify-arm", text)


if __name__ == "__main__":
    unittest.main()
