"""Канал состояния: подтверждение приглашений и владелец операции.

Проверяется настоящий launcher, а не копия его логики: обёртка input(),
публикация ready/consumed и сохранение critical во время защищённой
операции. Файл состояния временный, ввод подменяется.
"""

from __future__ import annotations

import builtins
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import launcher


class StateChannelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / "state.json")
        patcher = mock.patch.dict(os.environ, {
            launcher.STATE_ENV: self.path,
            launcher.TOKEN_ENV: "token-1",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        self._saved = (launcher._prompt_gen, launcher._consumed_gen,
                       launcher._critical_owner, launcher._state_rev)
        self.addCleanup(self._restore)

    def _restore(self):
        (launcher._prompt_gen, launcher._consumed_gen,
         launcher._critical_owner, launcher._state_rev) = self._saved
        launcher._prompt_gen = 0
        launcher._consumed_gen = 0
        launcher._critical_owner = None

    def read(self):
        return json.loads(Path(self.path).read_text(encoding="utf-8"))

    def _guarded(self, fake):
        """Обёртка launcher ставится поверх подставного ввода."""
        patcher = mock.patch.object(builtins, "input", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        launcher._guard_input()

    def test_exact_prompts_are_classified(self):
        seen = {}

        def fake_input(prompt=""):
            seen[prompt] = self.read()
            return ""

        self._guarded(fake_input)
        builtins.input(launcher.MENU_PROMPT)
        builtins.input("Нажмите Enter, чтобы вернуться в меню... ")

        menu = seen[launcher.MENU_PROMPT]
        pause = seen["Нажмите Enter, чтобы вернуться в меню... "]
        self.assertEqual("menu", menu["ready"])
        self.assertEqual("pause", pause["ready"])

    def test_other_prompts_publish_no_ready(self):
        """Выбор пакета и подтверждение RETRY не выдают себя за меню."""
        seen = {}

        def fake_input(prompt=""):
            seen[prompt] = self.read()
            return ""

        self._guarded(fake_input)
        builtins.input("Пакет или поиск: ")
        builtins.input("Для повторной отправки введите RETRY (или Q): ")

        for prompt, payload in seen.items():
            self.assertNotIn("ready", payload, prompt)

    def test_pause_prefix_extension_is_not_pause(self):
        """Похожий текст — не пауза: сравнение только целиком."""
        seen = {}

        def fake_input(prompt=""):
            seen[prompt] = self.read()
            return ""

        self._guarded(fake_input)
        builtins.input("Нажмите Enter, чтобы вернуться в меню — другой запрос")
        self.assertNotIn("ready", seen["Нажмите Enter, чтобы вернуться в меню — другой запрос"])

    def test_consumption_publishes_phase(self):
        """После ввода публикуется отдельная фаза приёма без ready."""
        seen = {}

        def fake_input(prompt=""):
            return "x"

        self._guarded(fake_input)
        builtins.input(launcher.MENU_PROMPT)
        data = self.read()
        self.assertEqual("consumed", data.get("phase"))
        self.assertNotIn("ready", data)
        self.assertEqual(data["gen"], data["consumed"])

    def test_consumption_marks_the_exact_prompt(self):
        self._guarded(lambda prompt="": "x")
        builtins.input(launcher.MENU_PROMPT)
        data = self.read()
        self.assertEqual(data["gen"], data["consumed"],
                         "приём должен относиться именно к этому приглашению")

    def test_critical_owner_survives_prompt_publication(self):
        """Во время защищённой операции ввод не снимает владельца."""
        inside = {}

        def fake_input(prompt=""):
            inside.update(self.read())
            return "RETRY"

        self._guarded(fake_input)
        launcher._write_state("install", required=True)
        try:
            builtins.input("Для повторной отправки введите RETRY (или Q): ")
            after = self.read()
        finally:
            launcher._write_state(None)

        self.assertEqual("install", inside.get("critical"))
        self.assertEqual("install", after.get("critical"),
                         "владелец операции не должен теряться после ввода")
        self.assertIsNone(self.read().get("critical"))

    def test_failed_write_does_not_clear_owner(self):
        self._guarded(lambda prompt="": "y")
        launcher._write_state("reset", required=True)
        try:
            with mock.patch.object(launcher.os, "replace", side_effect=OSError("диск")):
                builtins.input(launcher.MENU_PROMPT)
            # Неудачная публикация не должна менять уже записанного владельца.
            self.assertEqual("reset", self.read()["critical"])
        finally:
            launcher._write_state(None)
        self.assertIsNone(self.read()["critical"])


if __name__ == "__main__":
    unittest.main()
