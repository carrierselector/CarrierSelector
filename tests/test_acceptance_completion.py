"""P3: приёмка не принимает незавершённый диагностический сценарий.

`acceptance/accept_zip.py` решает, доказал ли сценарий своё завершение, по
трём полям отчёта. Без них «ввода не было», отзыв права и страховочный
таймер выглядят как успешные счётчики поведения. Здесь проверяется сама
`script_completion_problems` — то есть production-путь валидации, а не копия
правила в тесте.
"""

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "accept_zip_under_test", ROOT / "acceptance" / "accept_zip.py")
accept = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(accept)


class ScriptCompletionProblemsTests(unittest.TestCase):
    def payload(self, **overrides):
        base = {"steps_left": 0, "script_revoked": False, "finish_reason": "script",
                "marks": {"prompts": 2, "unknown": 2, "menu": 2, "child_done": 0,
                          "traceback": 0}}
        base.update(overrides)
        return base

    def test_finished_scenario_has_no_problems(self):
        self.assertEqual([], accept.script_completion_problems(self.payload()))

    def test_unfinished_queue_is_rejected(self):
        problems = accept.script_completion_problems(self.payload(steps_left=1))
        self.assertEqual(1, len(problems))
        self.assertIn("шагов осталось", problems[0])

    def test_revoked_permission_is_rejected(self):
        problems = accept.script_completion_problems(self.payload(script_revoked=True))
        self.assertEqual(1, len(problems))
        self.assertIn("право отозвано", problems[0])

    def test_watchdog_close_is_not_script_completion(self):
        problems = accept.script_completion_problems(
            self.payload(finish_reason="watchdog"))
        self.assertEqual(1, len(problems))
        self.assertIn("закрытие", problems[0])

    def test_failed_script_close_is_rejected(self):
        problems = accept.script_completion_problems(
            self.payload(finish_reason="script-failed", script_revoked=True))
        self.assertEqual(2, len(problems))

    def test_missing_fields_are_rejected(self):
        for field in ("steps_left", "script_revoked", "finish_reason"):
            payload = self.payload()
            payload.pop(field)
            with self.subTest(field=field):
                self.assertTrue(accept.script_completion_problems(payload),
                                f"без {field} отчёт принят")

    def test_non_dict_report_is_rejected(self):
        self.assertTrue(accept.script_completion_problems(None))
        self.assertTrue(accept.script_completion_problems([]))


if __name__ == "__main__":
    unittest.main()
