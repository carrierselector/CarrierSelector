"""Automatic retry may repeat only proven pre-runner capacity cancellations."""
import importlib.util
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def load_module():
    path = ROOT / ".github" / "scripts" / "classify-retry.py"
    spec = importlib.util.spec_from_file_location("classify_retry", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RetryClassifierTests(unittest.TestCase):
    def setUp(self):
        self.module = load_module()

    @staticmethod
    def job(name, conclusion, steps=0, runner_id=0):
        return {"name": name, "conclusion": conclusion,
                "steps": [{"name": f"s{index}"} for index in range(steps)],
                "runner_id": runner_id}

    def test_only_capacity_cancellations_are_retryable(self):
        verdict = self.module.verdict([
            self.job("Package macOS-ARM64", "cancelled"),
            self.job("Tests ubuntu", "success", steps=10, runner_id=5),
        ])
        self.assertTrue(verdict.startswith("RETRY"), verdict)

    def test_executed_failure_blocks_retry(self):
        verdict = self.module.verdict([
            self.job("Package macOS-ARM64", "cancelled"),
            self.job("Tests windows", "failure", steps=7, runner_id=9),
        ])
        self.assertTrue(verdict.startswith("BLOCK"), verdict)
        self.assertIn("Tests windows", verdict)

    def test_cancelled_after_runner_started_blocks_retry(self):
        verdict = self.module.verdict([self.job("Package macOS-ARM64", "cancelled", runner_id=42)])
        self.assertTrue(verdict.startswith("BLOCK"), verdict)

    def test_no_failed_jobs_blocks_retry(self):
        verdict = self.module.verdict([self.job("Tests", "success", steps=3, runner_id=1)])
        self.assertTrue(verdict.startswith("BLOCK"), verdict)


if __name__ == "__main__":
    unittest.main()
