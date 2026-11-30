"""Регрессионные тесты окна CarrierSelector.

Запуск:
    python -m unittest discover -s gui/tests -t gui -v
"""

from __future__ import annotations

import asyncio
import codecs
import collections
import ctypes
import inspect
import json
import os
import queue
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
GUI = os.path.dirname(HERE)
REPO = os.path.abspath(os.path.join(GUI, ".."))
CORE_DIR = REPO
if GUI not in sys.path:
    sys.path.insert(0, GUI)

from console import Cell, Screen  # noqa: E402
import console  # noqa: E402

import app as gui_app  # noqa: E402

def _display_available():
    """Есть ли настоящий дисплей: без него Tk-тесты пропускаются."""
    try:
        tkinter.Tk().destroy()
    except Exception:
        return False
    return True


def _build_app(*args, **kwargs):
    """App для тестов: нет дисплея — skip, ошибка построения окна — провал."""
    try:
        return gui_app.App(*args, **kwargs)
    except tkinter.TclError as exc:
        if not _display_available():
            raise unittest.SkipTest(f"Tk недоступен: {exc}")
        raise
    except (ImportError, OSError) as exc:
        raise unittest.SkipTest(f"Tk недоступен: {exc}")

import launcher  # noqa: E402


class ScreenTests(unittest.TestCase):
    def test_carriage_return_overwrites_progress(self):
        screen = Screen(6, 40)
        screen.feed("0%\r42%\n")
        self.assertEqual(screen.plain_text().splitlines()[0], "42%")

    def test_empty_line_is_kept(self):
        screen = Screen(6, 40)
        screen.feed("первая\r\n\r\nтретья\r\n")
        lines = screen.plain_text().splitlines()
        self.assertEqual(lines[0], "первая")
        self.assertEqual(lines[1], "")
        self.assertEqual(lines[2], "третья")

    def test_split_utf8_sequence(self):
        screen = Screen(6, 40)
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        for byte in "Привет".encode("utf-8"):
            screen.feed(decoder.decode(bytes([byte])))
        self.assertEqual(screen.plain_text().strip(), "Привет")

    def test_split_escape_sequence(self):
        screen = Screen(6, 40)
        screen.feed("\x1b[3")
        screen.feed("1mкрасный\x1b[0m\n")
        self.assertEqual(screen.plain_text().strip(), "красный")
        spans = screen.visible_lines()[0][1]
        self.assertTrue(any(style and style.get("fg") for _, _, style in spans))

    def test_truecolor_and_256_colors(self):
        screen = Screen(6, 40)
        screen.feed("\x1b[38;2;1;2;3mA\x1b[38;5;196mB\x1b[0m\n")
        self.assertEqual(screen.plain_text().strip(), "AB")
        styles = [style for _, _, style in screen.visible_lines()[0][1] if style]
        self.assertEqual(len(styles), 2)
        self.assertNotEqual(styles[0], styles[1])

    def test_style_change_without_text_change_is_visible(self):
        screen = Screen(6, 40)
        screen.feed("\x1b[31mX\x1b[0m\n")
        first = gui_app.App._signature(*screen.visible_lines()[0])
        screen.feed("\x1b[1;1H\x1b[32mX\x1b[0m")
        second = gui_app.App._signature(*screen.visible_lines()[0])
        self.assertNotEqual(first, second)

    def test_scrollback_keeps_old_lines(self):
        screen = Screen(3, 40)
        screen.feed("1\r\n2\r\n3\r\n4\r\n5\r\n")
        self.assertGreaterEqual(len(screen.history), 2)
        pushed = "".join(cell.ch for cell in screen.history[0]).strip()
        self.assertEqual(pushed, "1")


class ThemeTests(unittest.TestCase):
    """Тёмная тема — полностью чёрная, без цветных и мигающих элементов."""

    def test_dark_theme_is_pure_black(self):
        for key in ("surface", "console", "border"):
            self.assertEqual(gui_app.DARK[key], "#000000", key)

    def test_no_native_scrollbar_arrows(self):
        with open(os.path.join(GUI, "app.py"), encoding="utf-8") as fh:
            source = fh.read()
        self.assertNotIn("tk.Scrollbar", source)
        self.assertNotIn('text="\u203a"', source)

    def test_light_theme_is_pure_white(self):
        for key in ("surface", "console", "border"):
            self.assertEqual(gui_app.LIGHT[key], "#ffffff", key)

    def test_light_theme_text_is_dark(self):
        luminance = gui_app._luminance((0x11, 0x11, 0x11))
        self.assertLess(luminance, 0.1)
        self.assertEqual(gui_app.LIGHT["text"], "#111111")

    def test_light_colors_are_darkened_but_dark_theme_untouched(self):
        bright = (230, 240, 200)
        self.assertEqual(gui_app.theme_color(bright, "dark"), bright)
        adjusted = gui_app.theme_color(bright, "light")
        self.assertLess(gui_app._luminance(adjusted), gui_app._luminance(bright))

    def test_dark_colors_kept_on_white(self):
        dark = (26, 127, 55)
        self.assertEqual(gui_app.theme_color(dark, "light"), dark)

    def test_caret_does_not_blink(self):
        with open(os.path.join(GUI, "app.py"), encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn("insertofftime=0", source)
        self.assertNotIn("insertbackground=pal[\"accent\"]", source)

    def test_link_color_is_only_accent(self):
        self.assertEqual(gui_app.DARK["accent"], "#4c8dff")
        self.assertNotEqual(gui_app.DARK["text"], gui_app.DARK["accent"])


class ConsoleEdgeCaseTests(unittest.TestCase):
    """G6/G7: история, OSC ST, ширина Unicode."""

    def test_history_offsets_differ(self):
        screen = Screen(3, 12)
        screen.feed("".join(f"{i}\r\n" for i in range(9)))
        self.assertNotEqual(screen.plain_text(3).splitlines(), screen.plain_text(5).splitlines())

    def test_history_window_is_contiguous(self):
        screen = Screen(3, 12)
        screen.feed("".join(f"{i}\r\n" for i in range(9)))
        rows = [line for line in screen.plain_text(5).splitlines() if line]
        self.assertEqual(rows, ["2", "3", "4"])

    def test_split_osc_st_terminator(self):
        screen = Screen(4, 40)
        screen.feed("\x1b]8;;https://example.org\x1b")
        screen.feed("\\LABEL\x1b]8;;\x1b\\\n")
        self.assertEqual(screen.plain_text().strip(), "LABEL")

    def test_combining_mark_does_not_advance(self):
        screen = Screen(2, 20)
        screen.feed("A\u0301B\n")
        self.assertEqual(screen.visible_lines()[0][0], "A\u0301B")
        self.assertEqual(screen.cx, 2)

    def test_wide_char_takes_two_columns(self):
        screen = Screen(2, 20)
        screen.feed("漢字\n")
        self.assertEqual(screen.visible_lines()[0][0], "漢字")
        self.assertEqual(screen.cx, 4)


class UnicodeCellTests(unittest.TestCase):
    """Смещение стилей считается в символах, широкая пара не «прячется»."""

    def test_combining_mark_keeps_style_offsets(self):
        from console import Screen

        screen = Screen(10, 3)
        screen.feed("A\u0301\x1b[31mB")
        line, spans = screen.visible_lines(0)[0]
        self.assertEqual(line, "A\u0301B")
        self.assertEqual(spans[0][:2], (2, 3))
        self.assertEqual(line[slice(*spans[0][:2])], "B")

    def test_full_row_combining_span_covers_all_styled_cells(self):
        from console import Screen

        screen = Screen(2, 3)
        screen.feed("A\u0301\x1b[31mBC")
        line, spans = screen.visible_lines(0)[0]
        self.assertEqual(line, "A\u0301BC")
        self.assertEqual(spans[0][:2], (2, 4))
        self.assertEqual(line[slice(*spans[0][:2])], "BC")

    def test_write_into_continuation_cell_is_visible(self):
        from console import Screen

        screen = Screen(10, 3)
        screen.feed("界A\r\x1b[CX")
        self.assertEqual(screen.visible_lines(0)[0][0], " XA")

    def test_overwriting_wide_head_clears_tail(self):
        from console import Screen

        screen = Screen(10, 3)
        screen.feed("界\x08X")
        self.assertEqual(screen.visible_lines(0)[0][0], " X")


class PublicationFailureTests(unittest.TestCase):
    """G1: без подтверждённой публикации состояния операция не начинается."""

    def test_required_write_raises_without_channel(self):
        prev = os.environ.pop(launcher.STATE_ENV, None)
        try:
            with self.assertRaises(launcher.StateChannelError):
                launcher._write_state("install", required=True)
        finally:
            if prev is not None:
                os.environ[launcher.STATE_ENV] = prev

    def test_operation_is_not_run_when_publication_fails(self):
        calls = []

        class Core:
            async def execute_plan(self, *args, **kwargs):
                calls.append(args)
                return "ok"

        prev = os.environ.get(launcher.STATE_ENV)
        os.environ[launcher.STATE_ENV] = os.path.join(tempfile.gettempdir(), "нет-такого-каталога", "state.json")
        try:
            core = Core()
            launcher._hook_critical(core)
            with self.assertRaises(launcher.StateChannelError):
                asyncio.run(core.execute_plan(1))
        finally:
            if prev is None:
                os.environ.pop(launcher.STATE_ENV, None)
            else:
                os.environ[launcher.STATE_ENV] = prev
        self.assertEqual(calls, [])


class FrozenLogPathTests(unittest.TestCase):
    """Журналы в .app: раскладку решает ядро, обёртка её не переопределяет."""

    def test_run_cli_does_not_redirect_program_root(self):
        if launcher.REPO not in sys.path:
            sys.path.insert(0, launcher.REPO)
        import carrier_app

        original = carrier_app.program_root
        calls = []
        with mock.patch.object(carrier_app, "run_menu", side_effect=lambda: calls.append(1) or 0), \
                mock.patch.object(launcher.sys, "frozen", True, create=True):
            launcher.run_cli([])
        self.assertEqual(calls, [1])
        self.assertIs(carrier_app.program_root, original)


class StateFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        self.tmp.close()
        os.unlink(self.tmp.name)
        self.prev = os.environ.get(launcher.STATE_ENV)
        os.environ[launcher.STATE_ENV] = self.tmp.name

    def tearDown(self):
        if self.prev is None:
            os.environ.pop(launcher.STATE_ENV, None)
        else:
            os.environ[launcher.STATE_ENV] = self.prev
        for path in (self.tmp.name, f"{self.tmp.name}.{os.getpid()}.tmp"):
            try:
                os.unlink(path)
            except OSError:
                pass

    def test_state_file_roundtrip(self):
        launcher._write_state("install")
        with open(self.tmp.name, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["critical"], "install")
        launcher._write_state(None)
        with open(self.tmp.name, encoding="utf-8") as fh:
            self.assertIsNone(json.load(fh)["critical"])

    def test_critical_hook_wraps_core_coroutine(self):
        calls = []

        class Core:
            async def execute_plan(self, *args, **kwargs):
                calls.append((args, kwargs))
                return "ok"

        core = Core()
        launcher._hook_critical(core)
        self.assertEqual(asyncio.run(core.execute_plan(1)), "ok")
        self.assertEqual(calls, [((1,), {})])
        with open(self.tmp.name, encoding="utf-8") as fh:
            self.assertIsNone(json.load(fh)["critical"])


class StateProtocolTests(unittest.TestCase):
    """G1/G2: неизвестное состояние обязано блокировать закрытие."""

    def _app(self, token="t-1", payload=None, path=None):
        import types

        class Fake:
            state_token = token

        fake = Fake()
        tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        tmp.close()
        os.unlink(tmp.name)
        fake.state_path = path or tmp.name
        if payload is not None:
            with open(fake.state_path, "w", encoding="utf-8") as fh:
                fh.write(payload)
        self.addCleanup(lambda: os.path.exists(fake.state_path) and os.unlink(fake.state_path))
        return fake

    def test_missing_file_is_unknown(self):
        fake = self._app()
        self.assertEqual(gui_app.App.critical_state(fake), "unknown")

    def test_malformed_json_is_unknown(self):
        fake = self._app(payload="{не json")
        self.assertEqual(gui_app.App.critical_state(fake), "unknown")

    def test_foreign_token_is_unknown(self):
        fake = self._app(payload='{"critical": null, "token": "другой"}')
        self.assertEqual(gui_app.App.critical_state(fake), "unknown")

    def test_idle_and_busy_states(self):
        idle = self._app(payload='{"critical": null, "token": "t-1", "pid": %d}' % os.getpid())
        self.assertIsNone(gui_app.App.critical_state(idle))
        busy = self._app(payload='{"critical": "install", "token": "t-1", "pid": %d}' % os.getpid())
        self.assertEqual(gui_app.App.critical_state(busy), "install")
        other = self._app(payload='{"critical": "неизвестно", "token": "t-1", "pid": %d}' % os.getpid())
        self.assertEqual(gui_app.App.critical_state(other), "busy")

    def test_unknown_blocks_close(self):
        class Fake:
            closed = False
            flashed = ""

            def critical_state(self):
                return "unknown"

            def close(self):
                Fake.closed = True

            def _flash_busy(self, what):
                Fake.flashed = what

        fake = Fake()
        gui_app.App.request_close(fake)
        self.assertFalse(fake.closed)
        self.assertIn("неизвестное состояние", fake.flashed)


class InterruptShortcutTests(unittest.TestCase):
    """G8: Ctrl+C без выделения прерывает операцию, с выделением — копирует."""

    class _Text:
        def __init__(self, selection):
            self.selection = selection
            self.copied = False

        def get(self, _start, _end):
            if not self.selection:
                raise RuntimeError("no selection")
            return "текст"

    class _Fake:
        def __init__(self, selection):
            self.tk = types.SimpleNamespace(TclError=RuntimeError)
            self.text = InterruptShortcutTests._Text(selection)
            self.interrupted = False

        def _interrupt(self, _event=None):
            self.interrupted = True
            return "break"

        def _copy(self, _event=None):
            return "break"

    def test_ctrl_c_without_selection_interrupts(self):
        fake = self._Fake(selection=False)
        gui_app.App._ctrl_c(fake)
        self.assertTrue(fake.interrupted)

    def test_ctrl_c_with_selection_copies(self):
        fake = self._Fake(selection=True)
        gui_app.App._ctrl_c(fake)
        self.assertFalse(fake.interrupted)


class InputQueueTests(unittest.TestCase):
    """G4: короткая запись в PTY не должна терять введённые данные."""

    def test_short_write_is_retried(self):
        session = object.__new__(gui_app.PtySession)
        session.term = None
        session.master = 1
        session.proc = None
        session.pending = b""
        written = []

        real_write = os.write

        def fake_write(fd, data):
            chunk = data[:2]
            written.append(chunk)
            return len(chunk)

        os.write = fake_write
        try:
            session.send(b"abcdef")
        finally:
            os.write = real_write
        self.assertEqual(b"".join(written), b"abcdef")
        self.assertEqual(session.pending, b"")

    def test_eagain_keeps_remainder(self):
        session = object.__new__(gui_app.PtySession)
        session.term = None
        session.master = 1
        session.proc = None
        session.pending = b""

        def blocked(fd, data):
            raise BlockingIOError()

        real_write = os.write
        os.write = blocked
        try:
            session.send(b"xyz")
        finally:
            os.write = real_write
        self.assertEqual(session.pending, b"xyz")


class CloseGuardTests(unittest.TestCase):
    """Закрытие окна во время записи на iPhone должно блокироваться."""

    def _fake(self, critical):
        class Fake:
            closed = False
            flashed = ""

            def critical_state(self):
                return critical

            def close(self):
                Fake.closed = True

            def _flash_busy(self, what):
                Fake.flashed = what

        return Fake()

    def test_close_blocked_during_install(self):
        fake = self._fake("install")
        gui_app.App.request_close(fake)
        self.assertFalse(fake.closed)
        self.assertEqual(fake.flashed, "установка пакета")

    def test_close_blocked_during_reset(self):
        fake = self._fake("reset")
        gui_app.App.request_close(fake)
        self.assertFalse(fake.closed)
        self.assertEqual(fake.flashed, "удаление привязки")

    def test_close_allowed_when_idle(self):
        fake = self._fake(None)
        gui_app.App.request_close(fake)
        self.assertTrue(fake.closed)


class MenuParityTests(unittest.TestCase):
    """Меню в окне обязано совпадать с меню настоящего ядра."""

    def _core_menu_lines(self):
        path = os.path.join(CORE_DIR, "carrier_app.py")
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        block = source[source.index("def run_menu"):]
        lines = re.findall(r'print\(\s*"([^"]*)"\s*\)', block)
        return [line for line in lines if re.match(r"^\d\. ", line)]

    def test_menu_matches_core_source(self):
        expected = self._core_menu_lines()
        self.assertGreaterEqual(len(expected), 8)
        session = gui_app.PtySession(
            [sys.executable, os.path.join(GUI, "launcher.py"), "--cs-cli"],
            {"TERM": "xterm-256color", "COLORTERM": "truecolor", "PYTHONUNBUFFERED": "1"},
            100,
            30,
        )
        screen = Screen(30, 100)
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        deadline = time.time() + 60
        try:
            while time.time() < deadline:
                data = session.read()
                if data:
                    screen.feed(decoder.decode(data))
                text = screen.plain_text()
                if "Выберите действие:" in text and expected[-1] in text:
                    break
                time.sleep(0.05)
        finally:
            session.terminate(grace=1.0)
            session.kill()
            session.close()
        text = screen.plain_text()
        for line in expected:
            self.assertIn(line, text)


class DiagnosticExitTests(unittest.TestCase):
    """Выход и шаги сценария — только по подтверждению самого CLI."""

    def _app(self, state, script="", pending=0):
        app = gui_app.App.__new__(gui_app.App)
        app.offset = 0
        app.diagnostic = True
        app.diagnostic_script = script
        app.diagnostics_note = ""
        app._script_pending = pending
        app._pending_gen = 0
        app._script_revoked = False
        app._script_steps = []
        app._ready_state = lambda: state
        app._pump_once = lambda: None
        app.session = mock.Mock()
        app.session.term = mock.Mock()
        app.play = mock.Mock()
        return app

    def test_menu_confirmation_gives_exit_choice(self):
        app = self._app({"kind": "menu", "gen": 5, "consumed": 5})
        self.assertEqual(b"0\r", app._diagnostic_menu_exit())

    def test_unconsumed_command_blocks_exit(self):
        """Строка отправлена в поколение 7, но ещё не принята."""
        app = self._app({"kind": "menu", "gen": 8, "consumed": 6})
        app._pending_gen = 7
        self.assertIsNone(app._diagnostic_menu_exit())
        self.assertIn("не принята", app.diagnostics_note)

    def test_previously_queued_line_cannot_satisfy_exit(self):
        """Строки идут по одной: пока строка не принята, следующая не уходит."""
        # Пустая строка отправлена в поколение 3 (пауза) и ещё не принята.
        app = self._app({"kind": "pause", "gen": 3, "consumed": 2})
        app._pending_gen = 2
        self.assertTrue(app.play_scripted(""))
        self.assertEqual(3, app._pending_gen)
        # Меню уже появилось, но строка не принята: ни шаг, ни выход.
        app._ready_state = lambda: {"kind": "menu", "gen": 4, "consumed": 2}
        self.assertFalse(app.play_scripted("-1"))
        self.assertIsNone(app._diagnostic_menu_exit())
        # Строка принята: появляется новое меню, теперь -1 можно отправить.
        app._ready_state = lambda: {"kind": "menu", "gen": 5, "consumed": 3}
        self.assertTrue(app.play_scripted("-1"))
        self.assertEqual(5, app._pending_gen)
        # Но выход подождёт приёма уже этой строки.
        app._ready_state = lambda: {"kind": "menu", "gen": 6, "consumed": 3}
        self.assertIsNone(app._diagnostic_menu_exit())

    def test_untrusted_channel_blocks_exit(self):
        app = self._app(None)
        self.assertIsNone(app._diagnostic_menu_exit())
        app.session.send.assert_not_called()

    def test_busy_pause_is_not_an_exit(self):
        """Пауза не даёт выхода: можно только закрыть её пустой строкой."""
        app = self._app({"kind": "pause", "gen": 4, "consumed": 4})
        self.assertIsNone(app._diagnostic_menu_exit())
        app.session.send.assert_called_once_with(b"\r")

    def test_send_requires_accepted_previous_line(self):
        app = self._app({"kind": "menu", "gen": 5, "consumed": 4})
        app._pending_gen = 4
        self.assertTrue(app.play_scripted("1"))
        self.assertEqual(5, app._pending_gen)
        app.play.assert_called_once_with("1")
        # Следующая строка без подтверждения не отправляется.
        self.assertFalse(app.play_scripted("2"))
        self.assertEqual(1, app.play.call_count)

    def test_unknown_state_revokes_permission(self):
        app = self._app(None)
        self.assertFalse(app.play_scripted("1"))
        self.assertTrue(app._script_revoked)
        app._ready_state = lambda: {"kind": "menu", "gen": 9, "consumed": 9}
        self.assertFalse(app.play_scripted("1"), "право не возвращается само")

    def test_foreign_script_is_outside_the_boundary(self):
        app = self._app({"kind": "menu", "gen": 5, "consumed": 5}, script="1=r")
        self.assertIsNone(app._diagnostic_menu_exit())
        self.assertIn("вне разрешённого", app.diagnostics_note)

    def test_pending_steps_block_exit(self):
        app = self._app({"kind": "menu", "gen": 5, "consumed": 5}, pending=2)
        self.assertIsNone(app._diagnostic_menu_exit())

    def test_single_snapshot_used_for_one_send(self):
        """Один снимок на отправку: второй None не ломает вызов."""
        app = self._app({"kind": "menu", "gen": 5, "consumed": 4})
        calls = {"n": 0}

        def ready_state():
            calls["n"] += 1
            return {"kind": "menu", "gen": 5, "consumed": 4} if calls["n"] == 1 else None

        app._ready_state = ready_state
        self.assertTrue(app.play_scripted("1"))
        app.play.assert_called_once_with("1")

    def test_revocation_blocks_exit_injection(self):
        """Отзыв права действует и на выход, а не только на шаги."""
        app = self._app({"kind": "menu", "gen": 9, "consumed": 9})
        app._script_revoked = True
        self.assertIsNone(app._diagnostic_menu_exit())
        self.assertIn("отозвано", app.diagnostics_note)

    def test_revocation_close_keeps_window(self):
        app = self._app({"kind": "menu", "gen": 9, "consumed": 9})
        app._script_revoked = True
        app.persist = False
        app.config = {}
        app.hint = mock.Mock()
        app.pal = {"text": "#000"}
        app._stop_confirmed = lambda: False
        app._remove_own_state = lambda: None
        app.root = mock.Mock()
        app.root.attributes.return_value = False
        app.session.term = mock.Mock()
        app.session.poll.return_value = None
        app.close()
        app.session.terminate.assert_not_called()
        app.root.destroy.assert_not_called()

    def test_final_pause_is_advanced_once(self):
        """Сценарий закончился паузой: пустая строка, затем выход из меню."""
        app = self._app({"kind": "pause", "gen": 4, "consumed": 3})
        app._pending_gen = 3
        answers = [("pause", 4, 3), ("pause", 4, 4), ("menu", 5, 4)]

        def ready_state():
            kind, gen, consumed = answers.pop(0) if answers else ("menu", 5, 4)
            return {"kind": kind, "gen": gen, "consumed": consumed}

        app._ready_state = ready_state
        self.assertEqual(b"0\r", app._diagnostic_menu_exit())
        app.session.send.assert_called_once_with(b"\r")

    def test_final_pause_without_ack_sends_nothing_more(self):
        app = self._app({"kind": "pause", "gen": 4, "consumed": 3})
        app._pending_gen = 3
        app._ready_state = lambda: {"kind": "pause", "gen": 4, "consumed": 3}
        self.assertIsNone(app._diagnostic_menu_exit())
        app.session.send.assert_called_once_with(b"\r")

    def test_partial_fragments_edit_one_line(self):
        """Фрагменты без Enter продолжают ту же строку, а не ждут приёма."""
        app = self._app({"kind": "menu", "gen": 3, "consumed": 2})
        app._pending_gen = 2
        self.assertTrue(app.play_scripted("!ШТЫЕФДД"))
        self.assertTrue(app.play_scripted("!^H^H"), "правка той же строки")
        self.assertTrue(app.play_scripted(""), "завершение строки Enter")
        self.assertEqual(3, app._pending_gen)
        self.assertEqual(3, app.play.call_count)

    def test_driver_sends_one_step_at_a_time(self):
        app = self._app({"kind": "menu", "gen": 5, "consumed": 4})
        app._script_steps = [(0.0, "1"), (0.0, "2")]
        app._script_started = 0
        app.root = mock.Mock()
        app._script_tick()
        self.assertEqual(1, app.play.call_count)
        app._ready_state = lambda: {"kind": "menu", "gen": 6, "consumed": 5}
        app._script_tick()
        self.assertEqual(2, app.play.call_count)


class StateTransitionIntegrationTests(unittest.TestCase):
    """Реальный писатель launcher и реальный читатель окна: переходы состояний."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = os.path.join(self.temp.name, "state.json")
        env = mock.patch.dict(os.environ, {
            launcher.STATE_ENV: self.path,
            launcher.TOKEN_ENV: "tok",
        })
        env.start()
        self.addCleanup(env.stop)
        saved = (launcher._prompt_gen, launcher._consumed_gen,
                 launcher._critical_owner, launcher._state_rev)
        self.addCleanup(self._restore, saved)

    def _restore(self, saved):
        (launcher._prompt_gen, launcher._consumed_gen,
         launcher._critical_owner, launcher._state_rev) = saved

    def publish_pause(self, gen=4, consumed=3):
        launcher._prompt_gen, launcher._consumed_gen = gen, consumed
        launcher._publish(phase="ready", ready="pause")

    def publish_consumed(self, gen=4):
        launcher._consumed_gen = gen
        launcher._publish(phase="consumed")

    def publish_menu(self, gen=5, consumed=4):
        launcher._prompt_gen, launcher._consumed_gen = gen, consumed
        launcher._publish(phase="ready", ready="menu")

    def _app(self):
        app = gui_app.App.__new__(gui_app.App)
        app.state_path = self.path
        app.state_token = "tok"
        app.diagnostic = True
        app.diagnostic_script = ""
        app.diagnostics_note = ""
        app._script_pending = 0
        app._pending_gen = 3
        app._script_revoked = False
        app.session = mock.Mock()
        app.session.term = mock.Mock()
        return app

    def test_pause_exit_survives_the_real_completion_transition(self):
        app = self._app()
        self.publish_pause()
        steps = []

        def pump():
            steps.append(len(steps))
            if len(steps) == 1:
                self.publish_consumed()
            elif len(steps) == 2:
                self.publish_menu()

        app._pump_once = pump
        self.assertEqual(b"0\r", app._diagnostic_menu_exit())
        app.session.send.assert_called_once_with(b"\r")
        self.assertFalse(app._script_revoked, "нормальный переход не отзывает право")

    def test_gui_startup_then_real_cli_pause_consumed_menu(self):
        app = self._app()
        app.play = mock.Mock()
        app._write_own_state(None)
        self.assertFalse(app.play_scripted(""))
        app.play.assert_not_called()
        self.assertFalse(app._script_revoked)
        self.publish_pause()
        self.assertTrue(app.play_scripted(""))
        self.assertEqual(4, app._pending_gen)
        self.publish_consumed()
        self.assertFalse(app.play_scripted("t"))
        self.assertFalse(app._script_revoked)
        self.publish_menu()
        self.assertTrue(app.play_scripted("t"))
        self.assertEqual(5, app._pending_gen)
        self.assertEqual([mock.call(""), mock.call("t")], app.play.call_args_list)

    def test_driver_waits_through_the_completion_transition(self):
        app = self._app()
        app._script_steps = [(0.0, "2"), (0.0, "")]
        app._script_started = 0
        app.root = mock.Mock()
        app.play = mock.Mock()
        self.publish_pause()
        app._script_tick()
        self.assertEqual(1, app.play.call_count, "первая строка уходит в паузу")
        self.publish_consumed()  # приём без нового приглашения
        app._script_tick()
        self.assertEqual(1, app.play.call_count, "вторая строка ждёт приглашения")
        self.assertEqual([(0.0, "")], app._script_steps)
        self.publish_menu()
        app._script_tick()
        self.assertEqual(2, app.play.call_count)

    def test_malformed_channel_revokes(self):
        app = self._app()
        Path(self.path).write_text("{не json", encoding="utf-8")
        self.assertFalse(app.play_scripted("1"))
        self.assertTrue(app._script_revoked)

    def test_real_shutdown_publication_waits_without_revoking(self):
        app = self._app()
        launcher._write_state(None, stopped=True)
        record = json.loads(Path(self.path).read_text(encoding="utf-8"))
        self.assertIs(record["stopped"], True)
        self.assertNotIn("phase", record)
        self.assertEqual({}, app._snapshot())
        self.assertTrue(app._state_seen)
        self.assertFalse(app._script_revoked)

    def test_shutdown_completes_only_after_exit_and_processed_marker(self):
        app = self._app()
        app.session.poll.return_value = None
        launcher._write_state(None, stopped=True)
        for marker_ready in (False, True):
            app._child_report_ready = marker_ready
            self.assertEqual(gui_app.SCRIPT_WAIT, app._script_outcome())
            self.assertFalse(app._script_revoked)
        app.session.poll.return_value = 0
        app._child_report_ready = False
        self.assertEqual(gui_app.SCRIPT_WAIT, app._script_outcome())
        app._child_report_ready = True
        self.assertEqual(gui_app.SCRIPT_COMPLETE, app._script_outcome())

    def test_foreign_shutdown_publication_still_revokes(self):
        app = self._app()
        with mock.patch.dict(os.environ, {launcher.TOKEN_ENV: "foreign"}):
            launcher._write_state(None, stopped=True)
        self.assertIsNone(app._snapshot())
        self.assertTrue(app._script_revoked)

    def test_shutdown_replay_after_prompt_never_permits_input(self):
        app = self._app()
        app.play = mock.Mock()
        self.publish_menu()
        self.assertEqual("menu", app._snapshot()["kind"])
        launcher._write_state(None, stopped=True)
        # Повтор той же записи не превращается в приглашение.
        for _ in range(2):
            self.assertFalse(app.play_scripted("0"))
            self.assertIsNone(app._diagnostic_menu_exit())
        app.play.assert_not_called()
        app.session.send.assert_not_called()
        self.assertFalse(app._script_revoked)

    def test_shutdown_with_critical_owner_never_permits_input(self):
        app = self._app()
        app.play = mock.Mock()
        launcher._write_state("install", stopped=True)
        self.assertEqual({}, app._snapshot())
        self.assertFalse(app.play_scripted("0"))
        self.assertIsNone(app._diagnostic_menu_exit())
        app.play.assert_not_called()
        app.session.send.assert_not_called()
        self.assertEqual("install", launcher._critical_owner)
        self.assertFalse(app._script_revoked)


class DiagnosticCloseChainTests(unittest.TestCase):
    """Настоящая цепочка close -> terminate для неизвестного состояния."""

    def _app(self, state, alive=True):
        app = gui_app.App.__new__(gui_app.App)
        app.offset = 0
        app.diagnostic = True
        app.diagnostic_script = ""
        app.diagnostics_note = ""
        app.persist = False
        app.config = {}
        app.hint = mock.Mock()
        app.pal = {"text": "#000000"}
        app._script_pending = 0
        app._pending_gen = 0
        app._ready_state = lambda: state
        app._pump_once = lambda: None
        app._stop_confirmed = lambda: False
        app._remove_own_state = lambda: None
        app.root = mock.Mock()
        app.root.attributes.return_value = False
        app.root.geometry.return_value = "80x24"
        app.session = mock.Mock()
        app.session.term = mock.Mock()
        app.session.poll.return_value = None if alive else 0
        return app

    def test_unknown_state_keeps_session_and_window(self):
        app = self._app(None)
        app.close()
        app.session.terminate.assert_not_called()
        app.session.send.assert_not_called()
        app.root.destroy.assert_not_called()
        self.assertTrue(app.last_diagnostic_error)

    def test_finished_child_allows_normal_close(self):
        app = self._app(None, alive=False)
        app.close()
        app.root.destroy.assert_called_once()

    def test_confirmed_menu_reaches_terminate_with_command(self):
        app = self._app({"kind": "menu", "gen": 7, "consumed": 7})
        app.close()
        app.session.terminate.assert_called_once()
        self.assertEqual(b"0\r", app.session.terminate.call_args.kwargs.get("menu_exit"))


class ScriptFinishRuleTests(unittest.TestCase):
    """Детерминированное закрытие диагностики: ждать, готово или отказ.

    Проверяется чистая функция исхода и защёлка App._request_finish, поэтому
    тесты не требуют Tk. Успех возможен только по подтверждённому
    приглашению или наблюдаемому выходу CLI с обработанной отметкой.
    """

    MENU = {"kind": "menu", "gen": 3, "consumed": 2}
    PAUSE = {"kind": "pause", "gen": 4, "consumed": 4}

    def outcome(self, **kwargs):
        base = dict(steps_left=0, revoked=False, child_exited=False,
                    child_report_ready=False, state=self.MENU, pending=2)
        base.update(kwargs)
        return gui_app.script_outcome(**base)

    def test_wait_until_the_line_is_acknowledged(self):
        # Очередь принята, но приглашение то же: ввод ещё не обработан.
        self.assertEqual(gui_app.SCRIPT_WAIT,
                         self.outcome(state={"kind": "menu", "gen": 2, "consumed": 2}))
        self.assertEqual(gui_app.SCRIPT_WAIT,
                         self.outcome(state={"kind": "menu", "gen": 3, "consumed": 1}))
        self.assertEqual(gui_app.SCRIPT_WAIT, self.outcome(steps_left=1))

    def test_complete_on_newer_prompt_or_acknowledged_pause(self):
        self.assertEqual(gui_app.SCRIPT_COMPLETE, self.outcome())
        self.assertEqual(gui_app.SCRIPT_COMPLETE, self.outcome(state=self.PAUSE, pending=3))

    def test_intermediate_and_critical_states_wait(self):
        self.assertEqual(gui_app.SCRIPT_WAIT, self.outcome(state={}))
        self.assertEqual(gui_app.SCRIPT_WAIT,
                         self.outcome(state={"kind": "menu", "gen": 5, "consumed": 5,
                                             "critical": "install"}, pending=5))

    def test_revoked_is_failure_not_success(self):
        self.assertEqual(gui_app.SCRIPT_FAILED,
                         self.outcome(revoked=True, steps_left=2))

    def test_exit_needs_the_processed_marker(self):
        self.assertEqual(gui_app.SCRIPT_WAIT,
                         self.outcome(child_exited=True, child_report_ready=False))
        self.assertEqual(gui_app.SCRIPT_COMPLETE,
                         self.outcome(child_exited=True, child_report_ready=True))

    # --------------------------------------------------------- защёлка закрытия
    def _app(self, state, steps=(), revoked=False, alive=True, child_ready=False):
        app = gui_app.App.__new__(gui_app.App)
        app._script_steps = list(steps)
        app._pending_gen = 2
        app._script_revoked = revoked
        app._finish_on_script = True
        app._finish_requested = False
        app._watchdog_id = "timer-1"
        app.finish_reason = ""
        app._child_report_ready = child_ready
        app.session = mock.Mock()
        app.session.poll.return_value = None if alive else 0
        app._snapshot = lambda: state
        app.play = mock.Mock()
        app.root = mock.Mock()
        app.finished = []
        app._finish_report = lambda: app.finished.append(app.finish_reason)
        return app

    def test_finish_is_requested_once(self):
        app = self._app(self.MENU)
        self.assertTrue(app._request_finish("script"))
        self.assertFalse(app._request_finish("watchdog"))
        self.assertEqual(["script"], app.finished)
        app.root.after_cancel.assert_called_once_with("timer-1")

    def test_no_finish_before_acknowledgement(self):
        app = self._app({"kind": "menu", "gen": 2, "consumed": 2})
        app._script_check_end()
        self.assertEqual([], app.finished)
        app.root.after.assert_called_once()

    def test_revoked_ends_as_failed_without_input(self):
        app = self._app(self.MENU, steps=["0"], revoked=True)
        app._script_check_end()
        self.assertEqual(["script-failed"], app.finished)
        app.play.assert_not_called()

    def test_child_exit_waits_for_the_marker_then_finishes(self):
        app = self._app(self.MENU, alive=False, child_ready=False)
        app._script_check_end()
        self.assertEqual([], app.finished)
        app._child_report_ready = True
        app._script_check_end()
        self.assertEqual(["script"], app.finished)

    def test_tick_stops_after_finish_request(self):
        app = self._app(self.MENU)
        app._request_finish("script")
        app.root.after.reset_mock()
        app._script_tick()
        app.root.after.assert_not_called()

    def test_watchdog_after_script_reports_once_and_keeps_live_child(self):
        """Сценарий и страховка вместе: один отчёт, живого CLI не убиваем."""
        app = self._app(self.MENU)
        # close() видит недостоверное состояние живого CLI и обязан отказаться.
        app._ready_state = lambda: None
        app._snapshot = lambda: None
        app._script_revoked = True
        app.hint = mock.Mock()
        app.pal = {"text": "#000000"}
        app.config = {}
        app.persist = False
        app.diagnostic = True
        app.diagnostics_note = ""
        app._stop_confirmed = lambda: False
        app._remove_own_state = lambda: None
        app.session.term = mock.Mock()
        app._finish_report = lambda: (app.finished.append(app.finish_reason), app.close())
        self.assertTrue(app._request_finish("script"))
        self.assertFalse(app._request_finish("watchdog"))
        self.assertEqual(["script"], app.finished)
        app.session.terminate.assert_not_called()
        app.root.destroy.assert_not_called()


class ReadyStateStartupTests(unittest.TestCase):
    """Отсутствие файла состояния до первой публикации — ожидание, не отзыв.

    На загруженном раннере окно успевало спросить состояние раньше, чем CLI
    публиковал первое приглашение, и право отзывалось навсегда: сценарий
    ввода не выполнялся вовсе. Отзыв остаётся для чужого и испорченного
    канала и для пропажи файла после валидного состояния.
    """

    def _app(self, path):
        app = gui_app.App.__new__(gui_app.App)
        app.state_path = str(path)
        app.state_token = "t-1"
        app._script_revoked = False
        return app

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cs-ready-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = Path(self.tmp) / "state.json"

    def test_missing_file_before_first_publication_waits(self):
        app = self._app(self.path)
        self.assertEqual({}, app._ready_state())
        self.assertEqual({}, app._snapshot())
        self.assertFalse(app._script_revoked)

    def test_missing_file_after_a_valid_state_revokes(self):
        app = self._app(self.path)
        self.path.write_text(json.dumps({"token": "t-1", "phase": "ready",
                                         "ready": "menu", "gen": 1, "consumed": 0}),
                             encoding="utf-8")
        self.assertEqual({"kind": "menu", "gen": 1, "consumed": 0}, app._ready_state())
        self.path.unlink()
        self.assertIsNone(app._snapshot())
        self.assertTrue(app._script_revoked)

    def test_first_publication_allows_the_waiting_script_to_send(self):
        app = self._app(self.path)
        app.play = mock.Mock()
        self.assertFalse(app.play_scripted("t"))
        app.play.assert_not_called()
        self.assertFalse(app._script_revoked)
        self.path.write_text(json.dumps({"token": "t-1", "phase": "ready",
                                         "ready": "menu", "gen": 1, "consumed": 0}),
                             encoding="utf-8")
        self.assertTrue(app.play_scripted("t"))
        app.play.assert_called_once_with("t")
        self.assertEqual(1, app._pending_gen)
        self.assertFalse(app._script_revoked)

    def test_real_gui_startup_record_waits_until_the_cli_publishes(self):
        app = self._app(self.path)
        app.play = mock.Mock()
        app._write_own_state(None)
        self.assertEqual({}, app._snapshot())
        self.assertFalse(app.play_scripted("t"))
        app.play.assert_not_called()
        self.assertFalse(app._script_revoked)
        self.path.write_text(json.dumps({"token": "t-1", "phase": "ready",
                                         "ready": "menu", "gen": 1, "consumed": 0}),
                             encoding="utf-8")
        self.assertTrue(app.play_scripted("t"))
        app.play.assert_called_once_with("t")
        self.assertFalse(app._script_revoked)

    def test_gui_startup_record_reappearing_after_cli_state_revokes(self):
        app = self._app(self.path)
        self.path.write_text(json.dumps({"token": "t-1", "phase": "ready",
                                         "ready": "menu", "gen": 1, "consumed": 0}),
                             encoding="utf-8")
        self.assertEqual("menu", app._snapshot()["kind"])
        app._write_own_state(None)
        self.assertIsNone(app._snapshot())
        self.assertTrue(app._script_revoked)

    def test_startup_record_requires_the_exact_gui_owner(self):
        for field, value in (("pid", os.getpid() + 1), ("gui", False),
                             ("critical", "install"), ("token", "foreign"),
                             ("gui", None), ("phase", None), ("gen", 1)):
            with self.subTest(field=field):
                app = self._app(self.path)
                app._write_own_state(None)
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if value is None:
                    data.pop(field)
                else:
                    data[field] = value
                self.path.write_text(json.dumps(data), encoding="utf-8")
                self.assertIsNone(app._snapshot())
                self.assertTrue(app._script_revoked)

    def test_foreign_token_revokes_without_a_previous_state(self):
        app = self._app(self.path)
        self.path.write_text(json.dumps({"token": "чужой", "phase": "ready",
                                         "ready": "menu", "gen": 1, "consumed": 0}),
                             encoding="utf-8")
        self.assertIsNone(app._snapshot())
        self.assertTrue(app._script_revoked)

    def test_corrupt_file_revokes(self):
        app = self._app(self.path)
        self.path.write_text("{не json", encoding="utf-8")
        self.assertIsNone(app._snapshot())
        self.assertTrue(app._script_revoked)


class ApnHelpViewportTests(unittest.TestCase):
    """п.6 в модели экрана: справка 6.5.1 целиком, начало доступно, строки не теряются.

    Владелец видел только белорусских операторов и примечания: журнал следовал
    за хвостом, а подробная справка длиннее окна. Здесь проверяется сама модель
    (полнота и доступность всех строк при прокрутке), фактическое окно — ниже.
    """

    OPERATORS = ("МТС", "МегаФон", "Yota", "Билайн", "T2 / Tele2", "СберМобайл",
                 "Ростелеком Мобайл", "Т-Банк Мобайл", "ВТБ Мобайл",
                 "Газпромбанк Мобайл", "Беларусь — МТС BY", "Беларусь — A1",
                 "Беларусь — life:)")
    PROMPT = "Нажмите Enter, чтобы вернуться в меню..."

    def _help_text(self):
        path = os.path.join(CORE_DIR, "tests", "fixtures", "apn_help_6_5_1.txt")
        with open(path, encoding="utf-8") as fh:
            return fh.read().rstrip("\n")

    def _screen(self, rows, cols):
        screen = Screen(rows, cols)
        screen.feed(self._help_text().replace("\n", "\r\n")
                    + "\r\n\r\n" + self.PROMPT)
        return screen

    def test_scrolling_reaches_the_heading_at_every_tested_geometry(self):
        for rows, cols in ((25, 102), (13, 51), (34, 131)):
            with self.subTest(rows=rows, cols=cols):
                screen = self._screen(rows, cols)
                top = screen.plain_text(len(screen.history))
                self.assertTrue(top.startswith("Справка: APN и MMS операторов России и Беларуси"),
                                top.splitlines()[0] if top else "<пусто>")
                self.assertIn(self.PROMPT, screen.plain_text(0))

    def test_every_operator_section_is_reachable_by_scrolling(self):
        screen = self._screen(25, 102)
        seen = "\n".join(screen.plain_text(offset)
                         for offset in range(len(screen.history) + 1))
        for operator in self.OPERATORS:
            self.assertIn(operator, seen, operator)
        for detail in ("MMSC http://mmsc · прокси 192.168.192.192:8080 · размер 512000",
                       "MMSC http://mmsc:8002 · прокси 10.10.10.10:8080 · размер 307200",
                       "internet.life.com.by"):
            self.assertIn(detail, seen, detail)
        self.assertNotIn("APN кратко", seen, "подробная справка не подменяется краткой таблицей")

    def test_no_text_is_lost_between_viewport_and_history(self):
        """history+grid содержат каждый логический символ справки, включая переносы."""
        screen = self._screen(25, 102)
        rows = ["".join(cell.ch or " " for cell in row if not getattr(cell, "cont", False)).rstrip()
                for row in screen.history + screen.grid]
        flat = "".join(rows).replace(" ", "")
        for line in self._help_text().splitlines():
            if line.strip():
                self.assertIn(line.replace(" ", ""), flat, line)


class ApnHelpDocumentAnchorTests(unittest.TestCase):
    """Фактическое окно: справка открывается с заголовка, хвост остаётся доступен."""

    OPERATORS = ApnHelpViewportTests.OPERATORS
    PROMPT = ApnHelpViewportTests.PROMPT

    def setUp(self):
        self.app = _build_app("0", persist=False)
        self.addCleanup(self.app.close)

    def _help_text(self):
        return ApnHelpViewportTests._help_text(self)

    def _help_output(self):
        return self._help_text().replace("\n", "\r\n") + "\r\n\r\n" + self.PROMPT + "\r\n"

    def _feed(self, text):
        self.app._feed(text)
        self.app._render()

    def _widget_rows(self):
        """Строки виджета как их видит пользователь, без пустого хвоста."""
        return self.app._widget_body()

    def _first_row(self):
        return self._first_row_of(self.app)

    @staticmethod
    def _first_row_of(app):
        for row in app._widget_body():
            if row.strip():
                return row
        return ""

    @staticmethod
    def _heading_rows(app):
        """Независимый от проверяемой политики поиск начал заголовка в модели."""
        rows = [gui_app.App._squash(gui_app.App._row_text(row))
                for row in app.screen.history + app.screen.grid]
        needle = gui_app.App._squash(gui_app.DOC_HEADINGS[0])
        return [index for index in range(len(rows))
                if "".join(rows[index:index + 4]).startswith(needle)]

    def _visible(self):
        return "\n".join(self._widget_rows())

    def test_help_opens_at_the_heading_in_the_real_widget(self):
        self._feed(self._help_output())
        self.assertEqual(self._first_row(), "Справка: APN и MMS операторов России и Беларуси")
        self.assertGreater(self.app.offset, 0, "окно не должно стоять на хвосте справки")
        reported = self.app.measurements()
        self.assertTrue(reported["heading_visible"])
        self.assertFalse(reported["render_mismatch"])
        self.assertEqual(len(self._widget_rows()),
                         len(self.app.screen.visible_lines(self.app.offset)))

    def test_scrolling_down_reaches_the_last_section_and_prompt(self):
        self._feed(self._help_output())
        self.app._scroll_by(-self.app.offset)
        visible = self._visible()
        self.assertIn("Беларусь — life:)", visible)
        self.assertIn(self.PROMPT, visible)
        self.assertEqual(self.app.offset, 0)

    def test_every_operator_is_reachable_from_the_open_window(self):
        self._feed(self._help_output())
        seen = []
        for _ in range(self.app.offset + 1):
            seen.append(self._visible())
            self.app._scroll_by(-1)
        journal = "\n".join(seen)
        for operator in self.OPERATORS:
            self.assertIn(operator, journal, operator)

    def test_chunked_and_split_utf8_feeds_keep_the_heading_on_top(self):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        payload = self._help_output().encode("utf-8")
        for start in range(0, len(payload), 7):
            self.app._feed(decoder.decode(payload[start:start + 7]))
        self.app._render()
        self.assertEqual(self._first_row(), "Справка: APN и MMS операторов России и Беларуси")
        self.assertGreater(self.app.offset, 0)

    def test_second_call_gets_a_fresh_anchor(self):
        first = self._help_output()
        self._feed(first)
        self._feed(first)
        combined = self.app.screen.history + self.app.screen.grid
        headings = [row for row in combined
                    if gui_app.App._row_text(row).strip().startswith("Справка: APN и MMS")]
        self.assertEqual(len(headings), 2)
        self.assertEqual(self._first_row(), "Справка: APN и MMS операторов России и Беларуси")

    def test_short_output_still_follows_the_tail(self):
        self._feed("1. Установить\r\n2. Сбросить\r\n\r\nВыберите действие:")
        self.assertEqual(self.app.offset, 0)
        self.assertNotEqual(self._first_row(), "Справка: APN и MMS операторов России и Беларуси")

    def test_user_scroll_keeps_the_read_line_when_output_arrives(self):
        """Позиция чтения держится по строке: новые строки не сдвигают текст."""
        self._feed(self._help_output())
        self.app._scroll_by(4)
        before = self._visible().splitlines()[0]
        self._feed("  Проверено профилей: 69544, все подписи Apple в порядке.\r\n")
        self.app._render()
        self.assertEqual(self._visible().splitlines()[0], before)
        self.assertFalse(self.app._anchor_is_help)

    def test_wrapped_heading_in_a_narrow_window_is_still_anchored(self):
        """При 20-30 колонках заголовок переносится: якорь обязан это учитывать."""
        self.app.screen.resize(24, 24)
        self._feed(self._help_output())
        squashed = gui_app.App._squash("".join(self._widget_rows()[:3]))
        self.assertTrue(squashed.startswith(gui_app.App._squash(
            "Справка: APN и MMS операторов России и Беларуси")), squashed[:60])
        self.assertTrue(self.app._anchor_is_help)

    def test_history_eviction_keeps_the_anchor_on_the_heading(self):
        """Вытеснение истории сдвигает индексы: якорь пересчитывается по счётчику."""
        self.app.screen.history_limit = 200
        self._feed("".join(f"  Старая строка {index}\r\n" for index in range(300)))
        self.assertGreater(self.app.screen.evicted, 0, "история должна быть вытеснена")
        self._feed(self._help_output())
        self.assertTrue(self.app._anchor_is_help)
        for _ in range(3):
            self._feed("".join(f"  Строка {index}\r\n" for index in range(20)))
            self.app._render()
            self.assertEqual(self._first_row(), "Справка: APN и MMS операторов России и Беларуси")
            self.assertTrue(self.app._heading_starting_at(self.app._doc_anchor))

    def test_reopening_the_help_after_eviction_anchors_again(self):
        self.app.screen.history_limit = 200
        self._feed(self._help_output())
        self._feed("".join(f"  Строка {index}\r\n" for index in range(240)))
        self.assertGreater(self.app.screen.evicted, 0, "история должна быть вытеснена")
        self.assertIsNone(self.app._doc_anchor, "вытесненный якорь справки снимается")
        self._feed(self._help_output())
        self.assertEqual(self._first_row(), "Справка: APN и MMS операторов России и Беларуси")
        self.assertEqual(self.app._doc_anchor, self._heading_rows(self.app)[-1])

    def test_chunked_reopen_anchors_the_newest_help(self):
        """Вторая справка кусками: недописанный заголовок не берёт прежний якорь."""
        import codecs

        for size, render_every in ((1, 5), (7, 1), (64, 1)):
            with self.subTest(chunk=size):
                app = _build_app("0", persist=False)
                try:
                    app._feed(self._help_output())
                    app._render()
                    app._follow_tail()
                    payload = self._help_output().encode("utf-8")
                    decoder = codecs.getincrementaldecoder("utf-8")("replace")
                    for number, start in enumerate(range(0, len(payload), size)):
                        piece = decoder.decode(payload[start:start + size])
                        if not piece:
                            continue
                        app._feed(piece)
                        if number % render_every == 0:
                            app._render()
                    app._render()
                    starts = self._heading_rows(app)
                    self.assertEqual(len(starts), 2, f"ожидались обе справки (chunk={size})")
                    self.assertTrue(app._anchor_is_help)
                    self.assertEqual(app._doc_anchor, starts[-1],
                                     f"якорь должен стоять на новой справке (chunk={size})")
                    self.assertEqual(self._first_row_of(app),
                                     "Справка: APN и MMS операторов России и Беларуси")
                finally:
                    app.close()

    def test_old_pending_policy_is_caught_by_the_repeat_scenario(self):
        """Мутация: прежняя политика обязана выбирать старую справку в этом сценарии."""
        import codecs

        def old_policy(app, probe):
            marker = any(marker in gui_app.App._squash(probe)
                         for marker in gui_app.DOC_MARKERS)
            if not marker and not app._scan_pending:
                return
            if marker:
                app._decode_tail = ""
                app._scan_pending = True
            index = app._find_heading()
            if index < 0:
                return
            app._scan_pending = False
            app._set_anchor(index, is_help=True)

        with mock.patch.object(gui_app.App, "_sync_help_anchor", old_policy):
            self._feed(self._help_output())
            self.app._follow_tail()
            payload = self._help_output().encode("utf-8")
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            for start in range(0, len(payload), 7):
                piece = decoder.decode(payload[start:start + 7])
                if piece:
                    self._feed(piece)
        starts = self._heading_rows(self.app)
        self.assertEqual(len(starts), 2)
        self.assertNotEqual(self.app._doc_anchor, starts[-1],
                            "мутация обязана оставаться на прежней справке")

    HEADING = "Справка: APN и MMS операторов России и Беларуси"

    def test_many_whole_response_opens_anchor_the_newest_help(self):
        """Девять полных ответов подряд: окно поиска скользит, якорь обязан обновляться."""
        for number in range(1, 10):
            self._feed(self._help_output())
            self.app._render()
            starts = self._heading_rows(self.app)
            self.assertTrue(starts, f"открытие {number}: заголовок не найден")
            self.assertEqual(self.app._doc_anchor, starts[-1],
                             f"открытие {number}: якорь не на самой новой справке")
            self.assertEqual(self._first_row(), self.HEADING)
            self.app._follow_tail()

    def test_saturated_history_opens_anchor_the_newest_help(self):
        """Малый лимит истории: вытеснение не мешает выбрать новое вхождение."""
        self.app.screen.history_limit = 200
        for number in range(1, 5):
            self._feed(self._help_output())
            self.app._render()
            starts = self._heading_rows(self.app)
            self.assertTrue(starts)
            self.assertEqual(self.app._doc_anchor, starts[-1],
                             f"открытие {number}: якорь не на самой новой справке")
            self.assertEqual(self._first_row(), self.HEADING)
            self.app._follow_tail()
        self.assertGreater(self.app.screen.evicted, 0, "история должна быть вытеснена")

    def test_chunked_opens_keep_anchoring_the_newest_help(self):
        """Куски 1/7/64 байта: выбор справки не зависит от группировки вывода."""
        import codecs

        for size, render_every in ((1, 5), (7, 1), (64, 1)):
            with self.subTest(chunk=size):
                app = _build_app("0", persist=False)
                try:
                    for number in range(1, 4):
                        payload = self._help_output().encode("utf-8")
                        decoder = codecs.getincrementaldecoder("utf-8")("replace")
                        for index, start in enumerate(range(0, len(payload), size)):
                            piece = decoder.decode(payload[start:start + size])
                            if not piece:
                                continue
                            app._feed(piece)
                            if index % render_every == 0:
                                app._render()
                        app._render()
                        starts = self._heading_rows(app)
                        self.assertTrue(starts)
                        self.assertEqual(app._doc_anchor, starts[-1],
                                         f"chunk={size}, открытие {number}")
                        self.assertEqual(self._first_row_of(app), self.HEADING)
                        app._follow_tail()
                finally:
                    app.close()

    def test_count_based_policy_loses_a_help_when_the_window_slides(self):
        """Мутация: счётчик заголовков в окне не отличает замену старого новым."""
        seen = {"count": 0}

        def count_policy(app, probe):
            evicted = app.screen.evicted != app._scan_evicted
            if not (app._scan_pending or evicted
                    or any(marker in probe for marker in gui_app.DOC_MARKERS)):
                return
            starts, incomplete = app._scan_headings()
            app._scan_pending = incomplete
            app._scan_evicted = app.screen.evicted
            fresh = len(starts) > seen["count"]
            seen["count"] = len(starts)
            if not fresh or not starts:
                return
            if app._doc_anchor is not None and not app._anchor_is_help:
                return
            app._set_anchor(starts[-1], is_help=True)

        with mock.patch.object(gui_app.App, "_sync_help_anchor", count_policy):
            missed = []
            for number in range(1, 10):
                self._feed(self._help_output())
                starts = self._heading_rows(self.app)
                if self.app._doc_anchor != starts[-1]:
                    missed.append(number)
                self.app._follow_tail()
        self.assertTrue(missed, "мутация обязана терять новые справки при скольжении окна")

    def test_reading_line_survives_history_eviction(self):
        """Ручная прокрутка держится по строке и при вытеснении истории."""
        self.app.screen.history_limit = 200
        self._feed("".join(f"row {index}\r\n" for index in range(300)))
        self.assertGreater(self.app.screen.evicted, 0, "история должна быть вытеснена")
        self.app._scroll_by(20)
        before = self._first_row()
        self.assertTrue(before.startswith("row "), before)
        evicted_before = self.app.screen.evicted
        self._feed("".join(f"row {index}\r\n" for index in range(300, 310)))
        self.app._render()
        self.assertGreater(self.app.screen.evicted, evicted_before)
        self.assertEqual(self._first_row(), before, "выбранная строка ещё в истории")
        self.assertFalse(self.app._anchor_is_help)

    def test_foreign_heading_rows_do_not_hold_the_apn_anchor(self):
        """Строки другого документа не считаются удержанной справкой APN."""
        self.app.screen.history_limit = 200
        self._feed(self._help_output())
        self.assertTrue(self.app._anchor_is_help)
        self._feed("".join("Справка: другой документ\r\n" for _ in range(240)))
        self.app._render()
        if self.app._doc_anchor is None:
            self.assertFalse(self.app._anchor_is_help)
            self.assertEqual(self.app.offset, 0, "без якоря окно стоит на живом хвосте")
        else:
            self.assertTrue(self.app._heading_starting_at(self.app._doc_anchor),
                            "якорь не может стоять на чужом заголовке")

    def test_input_returns_to_the_live_view(self):
        self._feed(self._help_output())

        class _Session:
            def __init__(self):
                self.sent = []

            def send(self, data):
                self.sent.append(data)

            def cooked_input(self):
                return False

        session = _Session()
        self.app.session = session
        self.addCleanup(setattr, self.app, "session", None)
        self.app._on_key(types.SimpleNamespace(keysym="Return", char="\r", state=0))
        self.assertEqual(session.sent, [b"\r"])
        self.assertEqual(self.app.offset, 0)
        self.assertIsNone(self.app._doc_anchor)
        self.app._render()
        self.assertNotEqual(self._first_row(), "Справка: APN и MMS операторов России и Беларуси")

    def test_font_changes_keep_the_reading_position(self):
        self._feed(self._help_output())
        for size in (8, 22, 11):
            with self.subTest(font_size=size):
                self.app.set_font_size(size)
                self.assertEqual(self._first_row(), "Справка: APN и MMS операторов России и Беларуси")
                self.assertGreater(self.app.offset, 0)

    def test_long_report_without_heading_keeps_following_the_tail(self):
        """Длинный отчёт без заголовка не перехватывает окно, но и не теряется."""
        self._feed("".join(f"  Профиль {index}: подпись Apple проверена\r\n" for index in range(80))
                   + "\r\nПроверено профилей: 80, все подписи Apple в порядке.\r\n")
        self.assertEqual(self.app.offset, 0)
        seen = []
        for _ in range(len(self.app.screen.history) + 1):
            seen.append(self._visible())
            self.app._scroll_by(1)
        journal = "\n".join(seen)
        self.assertIn("Профиль 0: подпись Apple проверена", journal)
        self.assertIn("Проверено профилей: 80", journal)

    def test_heading_output_does_not_hijack_a_scrolled_reader(self):
        self._feed("".join(f"  Строка журнала {index}\r\n" for index in range(60)))
        self.app._scroll_by(10)
        before = self._visible().splitlines()[0]
        self._feed("Справка: APN и MMS операторов России и Беларуси\r\n")
        self.app._render()
        self.assertEqual(self._visible().splitlines()[0], before, "место чтения не перехвачено")
        self.assertFalse(self.app._anchor_is_help)

    def test_narrow_reflow_keeps_the_heading_and_all_sections_reachable(self):
        self._feed(self._help_output())
        self.app.screen.resize(13, 51)
        self.app._reanchor()
        self.app._render()
        self.assertEqual(self._first_row(), "Справка: APN и MMS операторов России и Беларуси")
        seen = []
        for _ in range(self.app.offset + 1):
            seen.append(self._visible())
            self.app._scroll_by(-1)
        journal = "\n".join(seen)
        for operator in self.OPERATORS:
            self.assertIn(operator, journal, operator)
        self.assertIn(self.PROMPT, journal)



class ScrollMechanismTests(unittest.TestCase):
    """Общий механизм прокрутки: события, полоса, сохранение позиции чтения."""

    ROWS = 200

    def setUp(self):
        self.app = _build_app("0", persist=False)
        self.addCleanup(self.app.close)
        self.app._feed("".join(f"row {index:03d} вывод журнала\r\n" for index in range(self.ROWS)))
        self.app._follow_tail()
        self.app._render()
        self.app.root.update()

    # ---------------------------------------------------------------- утилиты
    def _top_char_index(self):
        """Индекс первого видимого знака виджета: видимая область, а не весь буфер."""
        return self.app.text.index("@1,1")

    def _visible_top_text(self):
        index = self._top_char_index()
        return self.app.text.get(index, f"{index} lineend")

    def _model_top_text(self):
        rows = self.app.screen.visible_lines(self.app.offset)
        return rows[0][0] if rows else ""

    def _event(self, widget, y=0):
        return types.SimpleNamespace(widget=widget, y=y)

    def _detent(self):
        """Один щелчок колеса в единицах платформы: 1 на macOS, 120 на Windows/X11."""
        return 1 if self.app.windowing == "aqua" else 120

    def _thumb_event(self, sequence, trough_y):
        """Событие на указателе в координатах дорожки: так двигается настоящий курсор."""
        thumb = self.app.thumb
        self.app.root.update_idletasks()
        y = int(round(trough_y - thumb.winfo_y()))
        thumb.event_generate(sequence, x=max(1, thumb.winfo_width() // 2), y=y)
        self.app.root.update()

    def _has_touchpad(self):
        try:
            self.app.text.bind("<TouchpadScroll>")
        except Exception:
            return False
        return "<TouchpadScroll>" in self.app.text.bind()

    # --------------------------------------------------------- события колеса
    def test_mouse_wheel_scrolls_the_visible_region(self):
        self.assertEqual(self.app.offset, 0)
        self.app.text.event_generate("<MouseWheel>", delta=self._detent(), x=10, y=10)
        self.app.root.update()
        self.assertEqual(self.app.offset, 3)
        self.assertEqual(self._visible_top_text(), self._model_top_text())
        self.assertTrue(self._visible_top_text().startswith("row "), self._visible_top_text())

    def test_mouse_wheel_zero_delta_is_a_no_op(self):
        self.app.text.event_generate("<MouseWheel>", delta=self._detent(), x=10, y=10)
        self.app.root.update()
        before = self.app.offset
        self.app.text.event_generate("<MouseWheel>", delta=0, x=10, y=10)
        self.app.root.update()
        self.assertEqual(self.app.offset, before, "нулевое событие не двигает вид")

    def test_trackpad_scroll_is_handled(self):
        """Tk 9 на macOS присылает жест трекпада как <TouchpadScroll> с упакованным dxdy."""
        if not self._has_touchpad():
            self.skipTest("в этой сборке Tk нет <TouchpadScroll>")
        self.app.text.event_generate("<TouchpadScroll>", delta=40, x=10, y=10)
        self.app.root.update()
        self.assertGreater(self.app.offset, 0, "жест трекпада обязан прокручивать журнал")
        self.assertEqual(self._visible_top_text(), self._model_top_text())

    def test_trackpad_fraction_accumulates(self):
        """Мелкие точные смещения не теряются между событиями."""
        if not self._has_touchpad():
            self.skipTest("в этой сборке Tk нет <TouchpadScroll>")
        before = self.app.offset
        for _ in range(6):
            self.app.text.event_generate("<TouchpadScroll>", delta=8, x=10, y=10)
            self.app.root.update()
        self.assertGreater(self.app.offset, before, "накопление обязано дать строки")

    def test_x11_buttons_scroll_once_per_click(self):
        self.app.text.event_generate("<Button-4>", x=10, y=10)
        self.app.root.update()
        self.assertEqual(self.app.offset, 3, "классовые привязки не должны добавлять прокрутку")
        self.app.text.event_generate("<Button-5>", x=10, y=10)
        self.app.root.update()
        self.assertEqual(self.app.offset, 0)

    def test_wheel_over_the_scrollbar_scrolls_the_journal(self):
        self.app._update_scrollbar()
        self.app.root.update()
        self.app.thumb.event_generate("<MouseWheel>", delta=self._detent(), x=2, y=2)
        self.app.root.update()
        self.assertGreater(self.app.offset, 0, "колесо над полосой крутит тот же журнал")

    def test_whole_history_is_reachable_and_comes_back(self):
        for _ in range(self.ROWS):
            self.app._scroll_by(20)
        self.assertEqual(self.app.offset, len(self.app.screen.history))
        top = self._visible_top_text()
        self.assertTrue(top.startswith("row "), top)
        for _ in range(self.ROWS):
            self.app._scroll_by(-20)
        self.assertEqual(self.app.offset, 0)

    def test_visible_block_follows_the_offset_not_only_the_model(self):
        self.app._scroll_by(9)
        self.assertEqual(self._visible_top_text(), self._model_top_text())
        self.assertEqual(len(self.app._widget_body()),
                         len(self.app.screen.visible_lines(self.app.offset)))

    # ---------------------------------------------------------------- полоса
    def test_bar_geometry_matches_its_inverse(self):
        self.app.scroll_col.winfo_height = lambda: 400
        self.app.scroll_col.winfo_rooty = lambda: 100
        self.app._scroll_by(50)
        _, _, thumb_px, travel, _ = self.app._bar_metrics()
        top = self.app._bar_thumb_top()
        self.assertLessEqual(top, travel)
        self.assertEqual(self.app._bar_offset_from_thumb_top(top), self.app.offset)

    def test_bar_reaches_both_ends(self):
        """Концы дорожки считаются независимо от собственной обратной формулы."""
        self.app.scroll_col.winfo_height = lambda: 400
        height = 400
        _, _, thumb_px, travel, _ = self.app._bar_metrics()
        self.app._follow_tail()
        self.app._scroll_by(0)
        live_top = self.app._bar_thumb_top()
        self.assertAlmostEqual(live_top, height - thumb_px, places=6,
                               msg="на живом хвосте указатель стоит у нижнего края")
        self.app._scroll_by(len(self.app.screen.history))
        oldest_top = self.app._bar_thumb_top()
        self.assertAlmostEqual(oldest_top, 0.0, places=6,
                               msg="на самой старой строке указатель стоит у верхнего края")
        self.assertGreater(travel, 0)

    def test_thumb_drag_with_real_events_scrolls_the_visible_region(self):
        """Реальные нажатие/движение/отпускание указателя, а не вызов обработчика."""
        self.app._scroll_by(60)
        self.app._update_scrollbar()
        self.app.root.update()
        thumb = self.app.thumb
        self.assertTrue(thumb.winfo_ismapped(), "указатель полосы виден на длинном выводе")
        height = self.app.scroll_col.winfo_height()
        _, _, thumb_px, travel, _ = self.app._bar_metrics()
        top = self.app._bar_thumb_top()
        before_offset = self.app.offset
        before_top = self._visible_top_text()

        grab_y = top + min(4, max(1, int(thumb_px) - 2))
        self._thumb_event("<Button-1>", grab_y)
        self.assertEqual(self.app.offset, before_offset, "нажатие на указатель не двигает вид")
        self.assertIsNotNone(self.app._bar_grab, "точка захвата запомнена")

        self._thumb_event("<B1-Motion>", grab_y + travel / 4)
        mid = self.app.offset
        self.assertLess(mid, before_offset, "движение вниз уходит к новым строкам")
        self.assertNotEqual(self._visible_top_text(), before_top, "видимая область изменилась")

        self._thumb_event("<B1-Motion>", height + 40)
        self.assertEqual(self.app.offset, 0, "указатель внизу включает живой хвост")

        self._thumb_event("<B1-Motion>", -40)
        self.assertEqual(self.app.offset, len(self.app.screen.history),
                         "указатель вверху показывает самую старую строку")
        self._thumb_event("<ButtonRelease-1>", -40)
        self.assertIsNone(self.app._bar_grab)

    def test_trough_click_with_real_event_pages(self):
        self.app._scroll_by(60)
        self.app._update_scrollbar()
        self.app.root.update()
        before = self.app.offset
        page = max(1, self.app.screen.rows - 2)
        self.app.scroll_col.event_generate("<Button-1>", x=2, y=1)
        self.app.root.update()
        self.assertEqual(self.app.offset, min(len(self.app.screen.history), before + page))
        self.assertIsNone(self.app._bar_grab, "клик по дорожке не захватывает указатель")

    def test_grabbing_the_thumb_does_not_jump(self):
        self.app.scroll_col.winfo_height = lambda: 400
        self.app.scroll_col.winfo_rooty = lambda: 100
        self.app.scroll_col.winfo_pointery = lambda: 260
        self.app._scroll_by(40)
        before = self.app.offset
        self.app._on_bar_click(self._event(self.app.thumb))
        self.assertIsNotNone(self.app._bar_grab, "захват указателя запоминает точку нажатия")
        self.app.scroll_col.winfo_pointery = lambda: 261
        self.app._on_bar_drag(self._event(self.app.thumb))
        self.assertLessEqual(abs(self.app.offset - before), 2, "захват не переносит вид скачком")
        self.app._on_bar_release(self._event(self.app.thumb))
        self.assertIsNone(self.app._bar_grab)

    def test_trough_click_pages_instead_of_teleporting(self):
        self.app.scroll_col.winfo_height = lambda: 400
        self.app.scroll_col.winfo_rooty = lambda: 100
        self.app._scroll_by(60)
        before = self.app.offset
        page = max(1, self.app.screen.rows - 2)
        self.app._on_bar_click(self._event(self.app.scroll_col, y=1))
        self.assertEqual(self.app.offset, min(len(self.app.screen.history), before + page))
        self.app._on_bar_click(self._event(self.app.scroll_col, y=399))
        self.assertEqual(self.app.offset, max(0, before))
        self.assertIsNone(self.app._bar_grab)

    def test_scroll_command_positive_moves_toward_the_tail(self):
        self.app._scroll_by(30)
        self.app._scroll_cmd("scroll", 1, "units")
        self.assertLess(self.app.offset, 30, "положительная команда Tk идёт к новым строкам")
        self.app._scroll_cmd("moveto", 0.0)
        self.assertEqual(self.app.offset, len(self.app.screen.history))

    # ------------------------------------------------- автопрокрутка и чтение
    def test_tail_follows_new_output(self):
        self.app._feed("свежая строка\r\n")
        self.app._render()
        self.assertEqual(self.app.offset, 0)
        self.assertTrue(self._visible_top_text())

    def test_reading_position_survives_new_output(self):
        self.app._scroll_by(25)
        before = self._visible_top_text()
        self.app._feed("".join(f"ещё {index}\r\n" for index in range(5)))
        self.app._render()
        self.assertEqual(self._visible_top_text(), before, "новая строка не сдвигает чтение")
        self.assertGreater(self.app.offset, 0)

    def test_reflow_keeps_the_same_content_on_top(self):
        """Смена ширины пересчитывает строки: вид держится по содержимому строки."""
        self.app._scroll_by(30)
        marker = self._model_top_text()[:32]
        self.assertTrue(marker.startswith("row "), marker)
        self.app._resize_screen(self.app.screen.rows, max(20, self.app.screen.cols // 2))
        self.app._reanchor()
        self.app._render()
        self.assertTrue(self._visible_top_text().startswith(marker),
                        f"верх должен начинаться с {marker!r}, а не {self._visible_top_text()!r}")

    def test_reflow_keeps_a_long_wrapped_line(self):
        """Строка длиннее новой ширины: чтение не уезжает на её продолжение."""
        self.app._feed("".join(f"row{index:03d} " + "x" * 60 + "\r\n" for index in range(100)))
        self.app._render()
        self.app._scroll_by(20)
        marker = self._model_top_text()[:10]
        self.app._resize_screen(self.app.screen.rows, 20)
        self.app._reanchor()
        self.app._render()
        self.assertTrue(self._visible_top_text().startswith(marker),
                        f"верх должен начинаться с {marker!r}, а не {self._visible_top_text()!r}")

    def test_reflow_with_duplicate_rows_keeps_the_position(self):
        self.app._feed("".join("одинаковая строка\r\n" for _ in range(80)))
        self.app._render()
        self.app._scroll_by(30)
        before = self._model_top_text()
        expected_index = len(self.app.screen.history) - self.app.offset
        self.app._resize_screen(self.app.screen.rows, 30)
        self.app._reanchor()
        self.app._render()
        self.assertEqual(self._model_top_text(), before)
        self.assertEqual(len(self.app.screen.history) - self.app.offset, expected_index,
                         "дубликаты не должны сдвигать позицию чтения")

    def test_reflow_after_eviction_keeps_the_same_duplicate_row(self):
        """Вытеснение сдвигает номера строк: метка строки не должна уехать."""
        app = _build_app("0", persist=False)
        self.addCleanup(app.close)
        app.screen.history_limit = 120
        app._feed("".join("duplicate line\r\nid%03d\r\n" % index for index in range(100)))
        app._render()
        app.root.update()
        evicted_before = app.screen.evicted
        rows = [app._row_text(row) for row in app.screen.history]
        anchor = rows.index("id074")
        app._scroll_by(len(rows) - anchor)
        before = [text for text, _ in app.screen.visible_lines(app.offset)][:3]
        self.assertEqual(before[0], "id074", before)
        self.assertEqual(before[1], "duplicate line", before)
        app._feed("".join("new%d\r\n" % index for index in range(10)))
        app._render()
        self.assertGreater(app.screen.evicted, evicted_before, "история должна была вытесниться")
        self.assertEqual([text for text, _ in app.screen.visible_lines(app.offset)][:3], before,
                         "новый вывод не сдвигает чтение")
        app._resize_screen(app.screen.rows + 1, app.screen.cols)
        # Проверяется модель экрана, а не метрики шрифта: без этой записи
        # событие <Configure> от root.update() вернёт размер, вычисленный по
        # виджету, и перестройка пройдёт дважды — тогда сдвиг строки чтения
        # зависел бы от шрифтов раннера.
        app._last_size = (app.screen.cols, app.screen.rows)
        app._reanchor()
        app._render()
        app.root.update()
        after = [text for text, _ in app.screen.visible_lines(app.offset)][:3]
        self.assertEqual(after, before, "пересчёт строк не должен менять строку чтения")

    def test_reflow_keeps_position_on_blank_rows(self):
        """Пустая строка не имеет текста: позиция держится ближайшей пустой строкой."""
        self.app._feed("".join("текст вывода\r\n\r\n" for _ in range(80)))
        self.app._render()
        # Ширина переноса зависит от шрифта платформы: пустая строка ищется
        # прокруткой, а не фиксированным числом строк.
        for _ in range(self.app.screen.rows * 3):
            self.app._scroll_by(1)
            if self._model_top_text() == "":
                break
        self.assertEqual(self._model_top_text(), "", "верх — пустая строка")
        self.app._resize_screen(self.app.screen.rows, 12)
        self.app._reanchor()
        self.app._render()
        self.assertEqual(self._model_top_text(), "", "пустая строка осталась наверху")
        self.assertEqual(self._visible_top_text(), "", "видимая область тоже пустая")

    def test_reflow_keeps_the_first_of_two_blank_rows(self):
        """Две пустые строки подряд: остаётся та же по счёту, а не просто пустая."""
        self.app._feed("".join("row%03d " % index + "y" * 60 + "\r\n\r\n\r\n"
                               for index in range(100)))
        self.app._render()
        rows = [self.app._row_text(row) for row in self.app.screen.history]
        anchor = rows.index("row057 " + "y" * 60) + 1
        self.assertEqual(rows[anchor], "")
        self.assertEqual(rows[anchor + 1], "", "после строки идут две пустые")
        self.assertTrue(rows[anchor + 2].startswith("row058 "), rows[anchor + 2])
        self.app._scroll_by(len(self.app.screen.history) - anchor)
        self.app._resize_screen(self.app.screen.rows, 20)
        self.app._reanchor()
        self.app._render()
        visible = [text for text, _ in self.app.screen.visible_lines(self.app.offset)]
        self.assertEqual(visible[0], "", visible[:3])
        self.assertEqual(visible[1], "", f"верх должен быть первой из двух пустых: {visible[:3]}")
        self.assertTrue(visible[2].startswith("row058"), visible[:3])

    def test_reflow_that_evicts_keeps_a_retained_reading_row(self):
        """Перенос строк и обрезка истории в одной операции не теряют строку чтения."""
        self.app.screen.history_limit = 120
        self.app._feed("".join("id%03d " % index + "x" * 54 + "\r\n" for index in range(140)))
        self.app._render()
        rows = [self.app._row_text(row) for row in self.app.screen.history]
        anchor = next(index for index, text in enumerate(rows) if text.startswith("id110"))
        self.app._pin_reading(len(rows) - anchor)
        evicted_before = self.app.screen.evicted
        self.app._resize_screen(self.app.screen.rows, 20)
        self.app._reanchor()
        self.app._render()
        self.app.root.update()
        self.assertGreater(self.app.screen.evicted, evicted_before, "перенос должен вытеснить историю")
        kept = [self.app._row_text(row) for row in self.app.screen.history]
        self.assertTrue(any(text.startswith("id110") for text in kept),
                        "строка чтения не вытеснена: ожидание ниже проверяет именно смещение")
        self.assertTrue(self._model_top_text().startswith("id110"),
                        f"верх модели: {self._model_top_text()!r}")
        self.assertTrue(self._visible_top_text().startswith("id110"),
                        f"верх видимой области: {self._visible_top_text()!r}")

    def test_reflow_keeps_the_reading_row_when_parts_end_with_a_space(self):
        """Значимый пробел в конце части строки не сдвигает выбор на следующую."""
        self.app.screen.history_limit = 4000
        self.app._feed("".join("id%03d " % index + "a" * 13 + " " + "b" * 35 + "\r\n"
                               for index in range(100)))
        self.app._render()
        rows = [self.app._row_text(row) for row in self.app.screen.history]
        anchor = next(index for index, text in enumerate(rows) if text.startswith("id070"))
        self.app._pin_reading(len(rows) - anchor)
        self.app._resize_screen(self.app.screen.rows, 20)
        self.app._reanchor()
        self.app._render()
        self.app.root.update()
        self.assertEqual(self._model_top_text(), "id070 " + "a" * 13,
                         f"верх модели: {self._model_top_text()!r}")
        self.assertTrue(self._visible_top_text().startswith("id070"),
                        f"верх видимой области: {self._visible_top_text()!r}")

    def test_reflow_there_and_back_keeps_the_reading_row(self):
        """80 -> 20 -> 80: строки разошлись и сошлись, выбор остаётся тем же.

        Части, полученные при сужении, не склеиваются обратно — перенос текста
        необратим, и это ожидаемое поведение. Проверяется сама строка чтения:
        её первая часть остаётся верхней.
        """
        self.app.screen.history_limit = 4000
        self.app._feed("".join("id%03d " % index + "c" * 40 + "\r\n" for index in range(120)))
        self.app._render()
        rows = [self.app._row_text(row) for row in self.app.screen.history]
        anchor = next(index for index, text in enumerate(rows) if text.startswith("id090"))
        self.app._pin_reading(len(rows) - anchor)
        self.app._resize_screen(self.app.screen.rows, 20)
        self.app._reanchor()
        self.app._render()
        self.assertTrue(self._visible_top_text().startswith("id090"),
                        f"после сужения: {self._visible_top_text()!r}")
        narrowed = self._model_top_text()
        self.app._resize_screen(self.app.screen.rows, 80)
        self.app._reanchor()
        self.app._render()
        self.app.root.update()
        self.assertEqual(self._model_top_text(), narrowed,
                         "строка чтения остаётся первой частью прежней строки")
        self.assertTrue(self._visible_top_text().startswith("id090"),
                        f"верх видимой области: {self._visible_top_text()!r}")

    def test_resize_before_the_next_render_keeps_the_reading_row(self):
        """Вывод вытеснил строки, кадр ещё не отрисован: номер чтения не устарел."""
        self.app.screen.history_limit = 120
        self.app._feed("".join("id%03d " % index + "z" * 40 + "\r\n" for index in range(200)))
        self.app._render()
        rows = [self.app._row_text(row) for row in self.app.screen.history]
        anchor = next(index for index, text in enumerate(rows) if text.startswith("id150"))
        self.app._pin_reading(len(rows) - anchor)
        # Новый вывод без отрисовки: история вытесняется, якорь ещё не пересчитан.
        self.app._feed("".join("new%03d\r\n" % index for index in range(10)))
        self.app._resize_screen(self.app.screen.rows, 40)
        self.app._reanchor()
        self.app._render()
        self.app.root.update()
        self.assertTrue(self._visible_top_text().startswith("id150"),
                        f"верх видимой области: {self._visible_top_text()!r}")

    def test_touchpad_zoom_uses_signed_vertical_delta(self):
        """Точный жест упакован как dxdy: знак берётся из младших 16 бит."""
        if not self._has_touchpad():
            self.skipTest("в этой сборке Tk нет <TouchpadScroll>")
        def packed(dx, dy):
            return ((dx & 0xFFFF) << 16) | (dy & 0xFFFF)
        for widget in (self.app.text, self.app.thumb):
            self.app.set_font_size(11)
            widget.event_generate("<Control-TouchpadScroll>", delta=packed(0, 8), x=2, y=2)
            self.app.root.update()
            self.assertEqual(self.app.font_size, 12, f"dy>0 увеличивает кегль ({widget})")
            widget.event_generate("<Control-TouchpadScroll>", delta=packed(0, -8), x=2, y=2)
            self.app.root.update()
            self.assertEqual(self.app.font_size, 11, f"dy<0 уменьшает кегль ({widget})")
            widget.event_generate("<Control-TouchpadScroll>", delta=packed(3, 0), x=2, y=2)
            self.app.root.update()
            self.assertEqual(self.app.font_size, 11, f"горизонтальный жест не масштабирует ({widget})")

    def test_zoom_keeps_the_top_content_and_sends_nothing(self):
        class _Session:
            def __init__(self):
                self.sent = []

            def send(self, data):
                self.sent.append(data)

            def cooked_input(self):
                return False

            def resize(self, cols, rows):
                self.size = (cols, rows)

        session = _Session()
        self.app.session = session
        self.addCleanup(setattr, self.app, "session", None)
        self.app._scroll_by(12)
        marker = self._model_top_text()[:10]
        self.app.set_font_size(8)
        self.assertTrue(self.app.offset > 0, "масштаб не сбрасывает позицию чтения")
        self.assertTrue(self._visible_top_text().startswith(marker),
                        f"верх сохраняется при смене кегля: {self._visible_top_text()!r}")
        self.assertEqual(session.sent, [])

    def test_manual_reader_keeps_position_when_help_arrives(self):
        """Новая справка не перехватывает того, кто читает историю."""
        self.app._scroll_by(30)
        before = self._visible_top_text()
        help_text = ApnHelpViewportTests._help_text(ApnHelpViewportTests.__new__(ApnHelpViewportTests))
        self.app._feed(help_text.replace("\n", "\r\n") + "\r\n")
        self.app._render()
        self.assertEqual(self._visible_top_text(), before)
        self.assertFalse(self.app._anchor_is_help)

    def test_help_reopens_at_heading_after_manual_reading(self):
        help_text = ApnHelpViewportTests._help_text(ApnHelpViewportTests.__new__(ApnHelpViewportTests))
        self.app._feed(help_text.replace("\n", "\r\n") + "\r\n")
        self.app._render()
        self.assertEqual(self._visible_top_text(), "Справка: APN и MMS операторов России и Беларуси")
        self.app._scroll_by(-self.app.offset)
        self.app._feed(help_text.replace("\n", "\r\n") + "\r\n")
        self.app._render()
        self.assertEqual(self._visible_top_text(), "Справка: APN и MMS операторов России и Беларуси")

    def test_modifier_wheel_zooms_on_every_wheel_target(self):
        """Ctrl/Cmd-колесо — масштаб, а не прокрутка, над текстом, полосой и окном."""
        class _Session:
            def __init__(self):
                self.sent = []

            def send(self, data):
                self.sent.append(data)

            def cooked_input(self):
                return False

            def resize(self, cols, rows):
                self.size = (cols, rows)

        session = _Session()
        self.app.session = session
        self.addCleanup(setattr, self.app, "session", None)
        self.app._scroll_by(15)
        before_size = self.app.font_size
        for widget in (self.app.text, self.app.thumb, self.app.scroll_col):
            self.app.font_size = before_size
            marker = self._visible_top_text()[:10]
            widget.event_generate("<Control-MouseWheel>", delta=self._detent(), x=2, y=2)
            self.app.root.update()
            self.assertNotEqual(self.app.font_size, before_size,
                                f"масштаб не сработал на {widget}")
            self.assertTrue(self._visible_top_text().startswith(marker),
                            f"масштаб не должен переносить чтение ({widget})")
        self.assertEqual(session.sent, [], "масштаб не отправляет ввод дочернему CLI")

    def test_bind_wheel_survives_unsupported_touchpad_event(self):
        """Tk 8.6 не знает <TouchpadScroll>: привязка не должна ломать запуск."""
        tcl_error = self.app.tk.TclError

        class _Widget:
            def __init__(self):
                self.bound = []

            def bind(self, sequence, _handler=None):
                if sequence.endswith("TouchpadScroll>"):
                    raise tcl_error('bad event type or keysym "TouchpadScroll"')
                self.bound.append(sequence)
                return ""

        widget = _Widget()
        self.app._bind_wheel(widget)
        self.assertIn("<MouseWheel>", widget.bound)
        self.assertIn("<Button-4>", widget.bound)
        self.assertIn("<Button-5>", widget.bound)

    def test_mutation_unbound_wheel_stops_scrolling(self):
        """Мутация: без привязок колеса вид не двигается — тест ловит потерю привязки."""
        for widget in (self.app.text, self.app.scroll_col, self.app.thumb, self.app.root):
            widget.unbind("<MouseWheel>")
        self.app.text.event_generate("<MouseWheel>", delta=1, x=10, y=10)
        self.app.root.update()
        self.assertEqual(self.app.offset, 0, "без привязки вид не двигается")


class ReviewRegressionTests(unittest.TestCase):
    """Регрессии по независимому отчёту: раскладка, темы, размеры шрифтов."""

    def test_theme_switch_resets_rendered_signatures(self):
        with open(os.path.join(GUI, "app.py"), encoding="utf-8") as fh:
            source = fh.read()
        body = source.split("def _apply_theme", 1)[1].split("def ", 1)[0]
        self.assertIn("self._rendered_sig = []", body)

    def test_scrollbar_thumb_accepts_drag(self):
        with open(os.path.join(GUI, "app.py"), encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn("for widget in (self.scroll_col, self.thumb)", source)

    def test_ansi_palette_meets_normal_text_contrast(self):
        for pal, surface in ((gui_app.DARK, (0, 0, 0)), (gui_app.LIGHT, (255, 255, 255))):
            for index, value in enumerate(pal["ansi"]):
                ratio = gui_app.contrast_ratio(gui_app._hex_rgb(value), surface)
                self.assertGreaterEqual(ratio, 4.5, (index, value))

    def test_256_color_cube_is_adapted_on_white(self):
        for index in (231, 226, 255, 46, 196):
            rgb = gui_app._hex_rgb(gui_app.xterm_color(index, gui_app.LIGHT))
            fg, _bg = gui_app.adapt_pair(rgb, (255, 255, 255), "light",
                                         owns_background=False)
            self.assertGreaterEqual(gui_app.contrast_ratio(fg, (255, 255, 255)), 4.5, index)

    def test_text_is_separated_from_own_background(self):
        fg, bg = gui_app.adapt_pair((255, 255, 255), (255, 255, 0), "light")
        self.assertGreaterEqual(gui_app.contrast_ratio(fg, bg), 4.5)

    def test_dark_theme_also_enforces_contrast_on_explicit_background(self):
        fg, bg = gui_app.adapt_pair((0xEC, 0xEC, 0xEC), (0xD7, 0xDA, 0xE0), "dark")
        self.assertGreaterEqual(gui_app.contrast_ratio(fg, bg), 4.5)
        same = gui_app.adapt_pair((0, 255, 0), (0, 255, 0), "dark")
        self.assertGreaterEqual(gui_app.contrast_ratio(*same), 4.5)

    def test_dark_theme_keeps_passing_truecolor(self):
        self.assertEqual(gui_app.adapt_pair((0, 255, 0), (0, 0, 0), "dark"),
                         ((0, 255, 0), (0, 0, 0)))

    def _app_with_state(self, data):
        path = os.path.join(self.tmp.name, "state.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        obj = object.__new__(gui_app.App)
        obj.state_path = path
        obj.state_token = "t0k"
        return obj

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_dead_pid_marks_state_stale(self):
        import subprocess

        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        obj = self._app_with_state(
            {"token": "t0k", "pid": proc.pid, "critical": "install"})
        self.assertEqual(obj.critical_state(), "stale")
        self.assertTrue(gui_app.App._pid_alive(os.getpid()))

    def test_dead_pid_without_operation_is_idle(self):
        import subprocess

        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        obj = self._app_with_state({"token": "t0k", "pid": proc.pid, "critical": None})
        self.assertIsNone(obj.critical_state())

    def test_incomplete_record_is_unknown(self):
        obj = self._app_with_state({"token": "t0k"})
        self.assertEqual(obj.critical_state(), "unknown")
        obj2 = self._app_with_state({"token": "t0k", "pid": True, "critical": None})
        self.assertEqual(obj2.critical_state(), "unknown")

    def test_live_pid_keeps_operation_locked(self):
        obj = self._app_with_state(
            {"token": "t0k", "pid": os.getpid(), "critical": "install"})
        self.assertEqual(obj.critical_state(), "install")

    def test_stale_state_requires_confirmation(self):
        class Fake:
            closed = False

            def critical_state(self):
                return "stale"

            def close(self):
                Fake.closed = True

            def _hint_stale(self):
                pass

        fake = Fake()
        gui_app.App.request_close(fake)
        self.assertFalse(fake.closed)
        self.assertTrue(fake._stale_confirmed)
        gui_app.App.request_close(fake)
        self.assertTrue(fake.closed)

    def test_windows_uses_winpty_backend(self):
        """Windows работает через winpty; молчаливого отката на ConPTY нет."""
        with open(os.path.join(GUI, "app.py"), encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn("conpty.WinPty(", source)
        self.assertIn("conpty.WinPty.BACKEND", source)
        self.assertNotIn("conpty.ConPty(self.argv", source)
        module = __import__("conpty")
        if module.IS_WINDOWS:
            self.skipTest("на Windows бэкенд проверяется нативно")
        self.assertFalse(module.IS_WINDOWS)
        with self.assertRaises(module.ConPtyError):
            module.ConPty(["cmd"], {}, 80, 25)


class StandaloneCliTests(unittest.TestCase):
    """Автономный CLI обязан работать без канала состояния окна."""

    def setUp(self):
        self.saved = {k: os.environ.pop(k, None) for k in ("CS_STATE_FILE", "CS_STATE_TOKEN")}
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in self.saved]
                        and None)
        self.addCleanup(self._restore)

    def _restore(self):
        for key, value in self.saved.items():
            if value is not None:
                os.environ[key] = value

    def _run(self, core):
        import asyncio

        launcher._hook_critical(core)
        return asyncio.run(core.execute_plan("x"))

    def test_standalone_operation_runs_without_channel(self):
        calls = []

        class Core:
            async def execute_plan(self, arg):
                calls.append(arg)
                return "ok"

        self.assertEqual(self._run(Core()), "ok")
        self.assertEqual(calls, ["x"])

    def test_gui_mode_without_channel_fails_closed(self):
        os.environ["CS_GUI"] = "1"
        self.addCleanup(lambda: os.environ.pop("CS_GUI", None))

        class Core:
            async def execute_plan(self, arg):
                raise AssertionError("операция не должна запускаться")

        with self.assertRaises(launcher.StateChannelError):
            launcher._hook_critical(Core())

    def test_channel_with_unwritable_path_fails_closed(self):
        calls = []
        os.environ["CS_STATE_FILE"] = os.path.join(
            tempfile.gettempdir(), "нет-такого-каталога", "state.json")
        os.environ["CS_STATE_TOKEN"] = "t0k"

        class Core:
            async def execute_plan(self, arg):
                calls.append(arg)
                return "ok"

        with self.assertRaises(launcher.StateChannelError):
            self._run(Core())
        self.assertEqual(calls, [])


class CooperativeShutdownTests(unittest.TestCase):
    """SIGTERM дочернего CLI — мягкое завершение, а не мгновенное убийство."""

    def test_new_operation_is_blocked_after_shutdown_request(self):
        saved = os.environ.get("CS_STATE_FILE")
        self.addCleanup(lambda: os.environ.pop("CS_STATE_FILE", None))
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["CS_STATE_FILE"] = os.path.join(tmp, "state.json")
            launcher._shutdown_requested = True
            self.addCleanup(setattr, launcher, "_shutdown_requested", False)
            with self.assertRaises(launcher.StateChannelError):
                launcher._write_state("install", required=True)

    def test_input_guard_does_not_wait_after_shutdown(self):
        launcher._guard_input()
        self.addCleanup(setattr, launcher, "_shutdown_requested", False)
        launcher._shutdown_requested = True
        with self.assertRaises(EOFError):
            input("Enter?")
        launcher._shutdown_requested = False
        self.assertIsInstance(input, type(launcher._guard_input))

    @unittest.skipUnless(os.name == "posix", "PTY есть только на POSIX")
    def test_sigterm_on_cli_returns_interrupt_code(self):
        import pty
        import signal
        import subprocess

        env = dict(os.environ)
        env["PYTHONPATH"] = CORE_DIR
        config_dir = tempfile.mkdtemp(prefix="cs-term-")
        env["CS_CONFIG_DIR"] = config_dir
        self._state_path = os.path.join(config_dir, "state.json")
        env["CS_STATE_FILE"] = self._state_path
        env["CS_STATE_TOKEN"] = "t0k"
        master, slave = pty.openpty()
        try:
            proc = subprocess.Popen(
                [sys.executable, "-B", os.path.join(GUI, "launcher.py"),
                 "--bootstrap", "--cs-cli"],
                stdin=slave, stdout=slave, stderr=slave, env=env)
        except OSError as exc:
            os.close(master)
            os.close(slave)
            self.skipTest(f"PTY недоступен: {exc}")
        os.close(slave)
        try:
            time.sleep(2.5)
            if proc.poll() is not None:
                self.skipTest("CLI завершился раньше: нет зависимостей ядра")
            env_state = self._state_path
            proc.send_signal(signal.SIGTERM)
            try:
                code = proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                self.fail("процесс не завершился по SIGTERM")
        finally:
            try:
                os.close(master)
            except OSError:
                pass
        self.assertEqual(code, 130)
        with open(self._state_path, encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertTrue(data.get("stopped"))
        self.assertEqual(data.get("token"), "t0k")


class ShutdownHandshakeTests(unittest.TestCase):
    """Закрытие: мягкий сигнал, подтверждение, и только затем SIGKILL."""

    def _session(self, confirmed_after=None):
        session = object.__new__(gui_app.PtySession)
        session.term = None
        session.pending = b""
        session.master = None
        session.alive = True
        session.exit_code = None

        class Proc:
            pid = os.getpid()

            def __init__(self):
                self.calls = 0
                self.exited = False
                self.exit_at = None

            def poll(self):
                self.calls += 1
                if self.exit_at is not None and time.time() >= self.exit_at:
                    self.exited = True
                return 0 if self.exited else None

            def wait(self, timeout=None):
                self.exited = True
                return 0

        session.proc = Proc()
        session.signal_term = lambda: setattr(session, "termed", True)
        session.kill = lambda: setattr(session, "killed", True)
        session.close = lambda: setattr(session, "closed", True)
        return session

    def test_unconfirmed_shutdown_keeps_process_and_window(self):
        """Без подтверждения нельзя ни убивать процесс, ни закрывать окно."""
        session = self._session()
        self.assertFalse(session.terminate(grace=0.2, confirmed=lambda: False))
        self.assertTrue(getattr(session, "termed", False))
        self.assertFalse(getattr(session, "killed", False))
        self.assertFalse(getattr(session, "closed", False))

    def test_exit_without_confirmation_is_allowed(self):
        session = self._session()
        session.proc.exited = True
        self.assertTrue(session.terminate(grace=0.5, confirmed=lambda: False))
        self.assertFalse(getattr(session, "killed", False))

    def test_kill_only_after_acknowledged_stop(self):
        self.addCleanup(setattr, gui_app, "ACK_GRACE", gui_app.ACK_GRACE)
        gui_app.ACK_GRACE = 0.2
        session = self._session()
        result = session.terminate(grace=0.2, confirmed=lambda: True)
        self.assertTrue(result)
        self.assertTrue(getattr(session, "killed", False))

    def test_slow_cleanup_within_ack_grace_is_not_killed(self):
        session = self._session()
        session.proc.exit_at = time.time() + 0.4
        self.assertTrue(session.terminate(grace=0.2, confirmed=lambda: True))
        self.assertFalse(getattr(session, "killed", False))

    def test_conpty_stop_waits_for_confirmation(self):
        class Term:
            def __init__(self):
                self.killed = False
                self.closed = False
                self.sent = b""

            def send(self, data):
                self.sent += data

            def poll(self):
                return None

            def kill(self):
                self.killed = True

            def close(self):
                self.closed = True

        session = self._session()
        session.proc = None
        session.term = Term()
        del session.signal_term  # нужно поведение класса, а не заглушка
        self.assertFalse(session.terminate(grace=0.2, confirmed=lambda: False))
        self.assertEqual(session.term.sent, b"\x03")
        self.assertFalse(session.term.killed)
        self.assertFalse(session.term.closed)

    def test_stop_confirmation_from_state_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = object.__new__(gui_app.App)
            app.state_path = os.path.join(tmp, "state.json")
            app.state_token = "t0k"
            self.assertFalse(app._stop_confirmed())
            with open(app.state_path, "w", encoding="utf-8") as fh:
                json.dump({"token": "t0k", "critical": None, "stopped": True}, fh)
            self.assertTrue(app._stop_confirmed())
            with open(app.state_path, "w", encoding="utf-8") as fh:
                json.dump({"token": "чужой", "stopped": True}, fh)
            self.assertFalse(app._stop_confirmed())


class DedupeTests(unittest.TestCase):
    """Одинаковые файлы каталога занимают место один раз."""

    def test_duplicates_become_hardlinks(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "dedupe", os.path.join(GUI, "packaging", "dedupe.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for index in range(3):
                path = os.path.join(tmp, f"a{index}.json")
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("одинаковое содержимое")
                paths.append(path)
            unique = os.path.join(tmp, "b.json")
            with open(unique, "w", encoding="utf-8") as fh:
                fh.write("другое")
            stats = module.dedupe(tmp)
            self.assertEqual(stats["linked"], 2)
            inodes = {os.stat(path).st_ino for path in paths}
            self.assertEqual(len(inodes), 1)
            self.assertNotEqual(os.stat(unique).st_ino, inodes.pop())
            with open(paths[0], encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "одинаковое содержимое")
            again = module.dedupe(tmp)
            self.assertEqual(again["linked"], 0)

    def test_failed_link_keeps_original_file(self):
        """Сбой ссылки не должен удалять файл: подмена атомарная."""
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "dedupe", os.path.join(GUI, "packaging", "dedupe.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for index in range(2):
                path = os.path.join(tmp, f"d{index}.json")
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("совпадает")
                paths.append(path)
            real_link = module.os.link

            def failing_link(src, dst, *args, **kwargs):
                raise OSError("ссылки запрещены")

            module.os.link = failing_link
            try:
                stats = module.dedupe(tmp)
            finally:
                module.os.link = real_link
            self.assertEqual(stats["linked"], 0)
            self.assertEqual(stats["failed"], 1)
            for path in paths:
                with open(path, encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), "совпадает")

    def test_unreadable_file_is_reported_as_failure(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "dedupe", os.path.join(GUI, "packaging", "dedupe.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            good = os.path.join(tmp, "good.json")
            bad = os.path.join(tmp, "bad.json")
            for path in (good, bad):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("x")
            real_stat = module.os.stat

            def failing_stat(path, *args, **kwargs):
                if str(path).endswith("bad.json"):
                    raise OSError("нет доступа")
                return real_stat(path, *args, **kwargs)

            module.os.stat = failing_stat
            try:
                stats = module.dedupe(tmp)
            finally:
                module.os.stat = real_stat
            self.assertEqual(stats["unreadable"], 1)
            self.assertGreaterEqual(stats["failed"], 1)

    def test_walk_error_is_reported(self):
        """Запрет на чтение каталога не должен выглядеть как успешный обход."""
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "dedupe", os.path.join(GUI, "packaging", "dedupe.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            real_scandir = module.os.scandir

            def failing_scandir(*args, **kwargs):
                raise PermissionError("обход запрещён")

            module.os.scandir = failing_scandir
            try:
                stats = module.dedupe(tmp)
            finally:
                module.os.scandir = real_scandir
            self.assertEqual(stats["walk_errors"], 1)
            self.assertGreaterEqual(stats["failed"], 1)

    def test_missing_root_raises(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "dedupe", os.path.join(GUI, "packaging", "dedupe.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                module.dedupe(os.path.join(tmp, "нет-такого"))

    @unittest.skipUnless(os.name != "nt", "права файла на Windows задают ACL")
    def test_different_permissions_are_not_merged(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "dedupe", os.path.join(GUI, "packaging", "dedupe.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            first = os.path.join(tmp, "x.bin")
            second = os.path.join(tmp, "y.bin")
            for path, mode in ((first, 0o644), (second, 0o755)):
                with open(path, "wb") as fh:
                    fh.write(b"same bytes")
                os.chmod(path, mode)
            stats = module.dedupe(tmp)
            self.assertEqual(stats["linked"], 0)
            self.assertNotEqual(os.stat(first).st_ino, os.stat(second).st_ino)


class TkThemeTests(unittest.TestCase):
    """Реальная перекраска ANSI-текста после смены темы (окно Tk, без mainloop)."""

    def setUp(self):
        self.app = _build_app("0")
        self.addCleanup(self.app.close)

    def _colors(self):
        result = set()
        for tag in self.app.text.tag_names():
            if tag.startswith("s") and self.app.text.tag_ranges(tag):
                result.add((self.app.text.tag_cget(tag, "foreground"),
                            self.app.text.tag_cget(tag, "background")))
        return result

    def test_dim_text_keeps_contrast_on_white(self):
        self.app.theme_name = "light"
        self.app.pal = gui_app.LIGHT
        tag = self.app._tag_for({"fg": ("truecolor", 255, 255, 255),
                                 "bg": ("truecolor", 255, 255, 0), "dim": True})
        fg = gui_app._hex_rgb(self.app.text.tag_cget(tag, "foreground"))
        bg = gui_app._hex_rgb(self.app.text.tag_cget(tag, "background"))
        self.assertGreaterEqual(gui_app.contrast_ratio(fg, bg), 4.5)

    def test_thumb_drag_uses_trough_coordinates(self):
        self.app.scroll_col.winfo_height = lambda: 100
        self.app.scroll_col.winfo_rooty = lambda: 300
        self.app.scroll_col.winfo_pointery = lambda: 350
        total = len(self.app.screen.history) + self.app.screen.rows
        _, _, _, travel, _ = self.app._bar_metrics()
        expected = max(0, min(len(self.app.screen.history),
                              int(round(len(self.app.screen.history) - 0.5 * total))))
        self.assertEqual(self.app._bar_offset_from_thumb_top(0.5 * travel), expected)

    def test_hover_uses_current_palette_after_switch(self):
        self.app.theme_name = "light"
        self.app.pal = gui_app.LIGHT
        self.app._apply_theme()
        self.app._hover_enter()
        self.assertEqual(self.app.link.cget("foreground"), gui_app.LIGHT["text"])
        self.app._hover_leave()
        self.assertEqual(self.app.link.cget("foreground"), gui_app.LIGHT["accent"])

    def test_logo_uses_2x_asset_at_same_size(self):
        for theme in ("dark", "light"):
            self.assertTrue(gui_app.logo_path(theme).endswith("-2x.png"))
            image = gui_app.load_logo(tkinter, theme)
            self.assertEqual(image.width(), gui_app.LOGO_SIZE)
            self.assertEqual(image.height(), gui_app.LOGO_SIZE)

    def test_logo_uses_full_2x_asset_on_hidpi(self):
        for theme in ("dark", "light"):
            image = gui_app.load_logo(tkinter, theme, scale=2)
            self.assertEqual(image.width(), 2 * gui_app.LOGO_SIZE)
            self.assertEqual(image.height(), 2 * gui_app.LOGO_SIZE)

    def test_native_logo_uses_nsimage_on_macos(self):
        logo = gui_app.native_logo(tkinter, "dark")
        if sys.platform != "darwin":
            self.assertIsNone(logo)
            return
        self.assertIsNotNone(logo, "NSImage не создался: нет поддержки nsimage")
        self.assertEqual(gui_app.image_width(tkinter, logo), gui_app.LOGO_SIZE)
        gui_app._tk_call(tkinter, "image", "delete", str(logo))

    def test_native_logo_skipped_off_macos(self):
        with mock.patch.object(gui_app.sys, "platform", "win32"):
            self.assertIsNone(gui_app.native_logo(tkinter, "dark"))

    def test_logo_image_prefers_native_on_macos(self):
        image = gui_app.logo_image(tkinter, "light")
        if sys.platform == "darwin" and gui_app.native_logo(tkinter, "light"):
            self.assertIsInstance(image, str)
        else:
            self.assertEqual(image.width(), gui_app.LOGO_SIZE)
        self.assertEqual(gui_app.image_width(tkinter, image), gui_app.LOGO_SIZE)
        gui_app._tk_call(tkinter, "image", "delete", str(image))

    def test_backing_scale_requires_explicit_override(self):
        self.assertEqual(gui_app.backing_scale(tkinter), 1)
        with mock.patch.dict(os.environ, {"CS_LOGO_SCALE": "2"}):
            self.assertEqual(gui_app.backing_scale(tkinter), 2)
        with mock.patch.dict(os.environ, {"CS_LOGO_SCALE": "garbage"}):
            self.assertEqual(gui_app.backing_scale(tkinter), 1)

    def test_logo_is_scaled_not_cropped(self):
        """128-пиксельный исходник уменьшается целиком: угол не теряется."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "src.png")
            source = tkinter.PhotoImage(width=128, height=128)
            source.put("#00ff00", to=(0, 0, 8, 8))
            source.put("#ff0000", to=(120, 120, 128, 128))
            source.write(path, format="png")
            image = gui_app.fit_photo(tkinter, path, 64)
            self.assertEqual((image.width(), image.height()), (64, 64))
            corner = image.get(63, 63)
            self.assertGreater(corner[0], 200)
            self.assertLess(corner[1], 60)

    def test_theme_snapshot_reports_both_themes(self):
        for theme in ("dark", "light"):
            self.app.theme_name = theme
            self.app.pal = gui_app.DARK if theme == "dark" else gui_app.LIGHT
            self.app._apply_theme()
            snapshot = gui_app.theme_snapshot(self.app)
            self.assertEqual(snapshot["theme"], theme)
            self.assertGreaterEqual(snapshot["contrast"]["text"], 4.5)
            self.assertGreaterEqual(snapshot["contrast"]["ansi_min"], 4.5)
            self.assertTrue(snapshot["logo"].endswith("-2x.png"))
            self.assertEqual(snapshot["widgets"]["title_fg"],
                             snapshot["palette"]["text"])

    def test_ansi_colors_follow_theme_switch(self):
        self.app.theme_name = "dark"
        self.app.pal = gui_app.DARK
        self.app._apply_theme()
        self.app.screen.feed("\x1b[32mзелёный\x1b[0m обычный\n")
        self.app._render()
        dark = self._colors()
        self.assertIn(("#98c379", "#000000"), dark)
        self.app.theme_name = "light"
        self.app.pal = gui_app.LIGHT
        self.app._apply_theme()
        light = self._colors()
        self.assertIn(("#1a7f37", "#ffffff"), light)
        self.assertNotIn(("#98c379", "#000000"), light)


class CloseBlockingTests(unittest.TestCase):
    """Окно не закрывается, пока CLI не подтвердил остановку."""

    def _app(self, stopped):
        class Session:
            def terminate(self, confirmed=None, menu_exit=False):
                return stopped

            def poll(self):
                return None

        class Hint:
            text = ""

            def configure(self, **kwargs):
                Hint.text = kwargs.get("text", "")

        class Root:
            destroyed = False
            scheduled = None

            def after(self, delay, callback=None):
                Root.scheduled = callback

            def attributes(self, name, *args):
                return False

            def geometry(self):
                return "900x600+0+0"

            def destroy(self):
                Root.destroyed = True

        app = object.__new__(gui_app.App)
        app.session = Session()
        app.hint = Hint()
        app.root = Root()
        app.pal = gui_app.DARK
        app.config = {}
        app._stop_confirmed = lambda: False
        return app

    def test_close_is_blocked_without_confirmation(self):
        app = self._app(stopped=False)
        app.close()
        self.assertFalse(app.root.destroyed)
        self.assertIn("завершается", app.hint.text)
        self.assertEqual(getattr(app.root.scheduled, "__name__", ""), "_poll_close")

    def test_close_proceeds_after_confirmation(self):
        app = self._app(stopped=True)
        app._remove_own_state = lambda: None
        app.close()
        self.assertTrue(app.root.destroyed)


@unittest.skipUnless(os.name == "nt", "ConPTY есть только на Windows")
class ConPtyNativeTests(unittest.TestCase):
    """Настоящая псевдоконсоль: запуск, вывод, размер, мягкая остановка."""

    def test_runs_child_and_reports_output(self):
        term = gui_app.PtySession(
            [sys.executable, "-c", "print('conpty-ok')"], dict(os.environ), 80, 25)
        self.addCleanup(term.close)
        deadline = time.time() + 30
        data = b""
        while time.time() < deadline and b"conpty-ok" not in data:
            data += term.read()
            time.sleep(0.05)
        threads = [(thread.name, thread.ident, thread.is_alive())
                   for thread in threading.enumerate()]
        self.assertIn(b"conpty-ok", data,
                      f"pid={term.pid} poll={term.poll()} "
                      f"reader_started={getattr(term, 'reader_started', None)} "
                      f"read_calls={getattr(term, 'read_calls', None)} "
                      f"bytes={getattr(term, 'bytes_read', None)} "
                      f"error={getattr(term, 'reader_error', '')} "
                      f"diagnostics={getattr(term, 'diagnostics', [])} "
                      f"threads={threads}")
        # Код возврата проверяется до закрытия сессии: закрытие освобождает
        # терминал, и опрашивать после него уже нечего.
        deadline = time.time() + 30
        status = None
        while time.time() < deadline:
            status = term.poll()
            if status is not None:
                break
            time.sleep(0.05)
        self.assertEqual(0, status,
                         f"диагностика={term.diagnostics}")
        self.assertTrue(term.terminate(grace=10.0, confirmed=lambda: True))


@unittest.skipUnless(os.name == "nt", "бэкенд псевдоконсоли проверяется на Windows")
class WinPtyBackendTests(unittest.TestCase):
    """Договор бэкенда: чтение не блокирует окно, сбой опроса не равен успеху."""

    def test_shipping_backend_is_winpty(self):
        session = gui_app.PtySession(
            [sys.executable, "-c", "print('backend')"], dict(os.environ), 80, 25)
        self.addCleanup(session.close)
        self.assertEqual("winpty", session.backend)

    def test_read_returns_promptly_while_child_stays_alive(self):
        session = gui_app.PtySession(
            [sys.executable, "-u", "-c", "import time; time.sleep(60)"],
            dict(os.environ), 80, 25)
        self.addCleanup(session.close)
        started = time.time()
        data = session.read()
        elapsed = time.time() - started
        self.assertEqual(b"", data)
        self.assertLess(elapsed, 0.5, "чтение терминала заблокировало вызывающий поток")
        self.assertIsNone(session.poll(), "живой процесс не должен выглядеть завершённым")

    def test_poll_error_is_not_reported_as_success(self):
        import conpty

        class Broken:
            exitstatus = None

            def isalive(self):
                raise OSError("канал недоступен")

            def close(self):
                pass

        term = conpty.WinPty.__new__(conpty.WinPty)
        term.diagnostics = []
        term.transport_error = ""
        term._closed = False
        term._exit_status = None
        term._state_lock = threading.Lock()
        term._os_handle = 0
        term._stop = threading.Event()
        term.pid = 0
        term._proc = Broken()
        term._stop = threading.Event()
        term._stop.set()
        term._chunks = queue.Queue()
        self.addCleanup(term.close)
        self.assertIsNone(term.poll(), "сбой опроса не должен выглядеть кодом 0")

    def test_exit_code_is_the_real_one(self):
        """Код возврата берётся у процесса, а не выводится из конца потока."""
        for expected in (0, 7, 259):
            with self.subTest(code=expected):
                session = gui_app.PtySession(
                    [sys.executable, "-c", f"raise SystemExit({expected})"],
                    dict(os.environ), 80, 25)
                self.addCleanup(session.close)
                deadline = time.time() + 30
                status = None
                while time.time() < deadline:
                    status = session.poll()
                    if status is not None:
                        break
                    time.sleep(0.05)
                self.assertEqual(expected, status,
                                 f"диагностика={session.diagnostics}")

    def test_live_child_is_not_reported_as_exited(self):
        session = gui_app.PtySession(
            [sys.executable, "-u", "-c",
             "import sys, time; print('waiting', flush=True); time.sleep(60)"],
            dict(os.environ), 80, 25)
        self.addCleanup(session.close)
        deadline = time.time() + 30
        data = b""
        while time.time() < deadline and b"waiting" not in data:
            data += session.read()
            time.sleep(0.05)
        self.assertIn(b"waiting", data,
                      f"диагностика={session.diagnostics}")
        self.assertIsNone(session.poll(), "живой процесс не должен выглядеть завершённым")

    def test_inspection_failure_is_reported_not_hidden(self):
        """Негодный дескриптор даёт диагностику, а не тихое «жив»."""
        import conpty

        term = conpty.WinPty.__new__(conpty.WinPty)
        term.diagnostics = []
        term.transport_error = ""
        term._exit_status = None
        term._state_lock = threading.Lock()
        term._os_handle = 0xDEAD
        term._closed = False
        term._stop = threading.Event()

        class Dead:
            exitstatus = None

            def close(self):
                pass

        term._proc = Dead()
        self.addCleanup(term.close)
        self.assertIsNone(term.poll())
        self.assertTrue(term.transport_error, "сбой опроса не должен исчезнуть")

    def test_cyrillic_split_across_writes_survives(self):
        session = gui_app.PtySession(
            [sys.executable, "-u", "-c",
             "import sys; sys.stdin.reconfigure(encoding='utf-8');"
             " print('echo:' + sys.stdin.read(2), flush=True)"],
            dict(os.environ), 80, 25)
        self.addCleanup(session.close)
        payload = "пп".encode("utf-8") + b"\r"
        session.send(payload[:1])
        time.sleep(0.2)
        session.send(payload[1:])
        deadline = time.time() + 30
        data = b""
        while time.time() < deadline and b"echo:" not in data:
            data += session.read()
            time.sleep(0.05)
        self.assertIn("echo:пп".encode("utf-8"), data,
                      f"диагностика={getattr(session.term, 'diagnostics', [])}")


@unittest.skipUnless(os.name == "nt", "поток ConPTY проверяется на Windows")
class ConPtyStreamTests(unittest.TestCase):
    """Поток псевдоконсоли: маркер доходит до конца, ввод возвращается."""

    def test_marker_arrives_and_input_round_trips(self):
        payload = "print('marker-1', flush=True); import sys;"
        term = gui_app.PtySession(
            [sys.executable, "-u", "-c",
             payload + " sys.stdout.write('ready');sys.stdout.flush();"
                       "line=sys.stdin.readline();print('got:'+line.strip(), flush=True)"],
            dict(os.environ), 80, 25)
        self.addCleanup(term.close)
        deadline = time.time() + 30
        data = b""
        while time.time() < deadline and b"ready" not in data:
            data += term.read()
            time.sleep(0.05)
        self.assertIn(b"marker-1", data, term.diagnostics)
        self.assertIn(b"ready", data, term.diagnostics)
        term.send(b"ping\r")
        while time.time() < deadline and b"got:ping" not in data:
            data += term.read()
            time.sleep(0.05)
        self.assertIn(b"got:ping", data,
                      f"read_calls={term.read_calls} bytes={term.bytes_read} "
                      f"error={term.reader_error} {term.diagnostics}")


class ConPtyLifecycleTests(unittest.TestCase):
    """Порядок остановки ConPTY на подставном Win32: работает и на macOS."""

    class FakeK32:
        def __init__(self):
            self.events = []
            self.alive = True
            self.resize_result = 0

        def GetExitCodeProcess(self, handle, out):
            value = 259 if self.alive else 0
            ctypes.cast(out, ctypes.POINTER(ctypes.c_ulong))[0] = value
            return 1

        def TerminateProcess(self, handle, code):
            self.events.append("terminate")
            self.alive = False
            return 1

        def WaitForSingleObject(self, handle, timeout):
            return 0

        def ClosePseudoConsole(self, hpc):
            self.events.append("close-console")

        def CloseHandle(self, handle):
            self.events.append(f"close-handle-{handle}")
            return 1

        def ResizePseudoConsole(self, hpc, size):
            self.events.append("resize")
            return self.resize_result

    def _term(self):
        module = __import__("conpty")
        term = object.__new__(module.ConPty)
        term._k32 = self.FakeK32()
        term._check_platform = lambda: None
        term._COORD = lambda cols, rows: (cols, rows)
        term._closed = False
        term._shutdown_started = False
        term._released = False
        term._lock = threading.Lock()
        term._teardown = threading.Lock()
        term._outbox = queue.Queue()
        term._queue = queue.Queue()
        term._hpc = 123
        term._in_write = 1
        term._out_read = 2
        term._hprocess = 3
        term._reader = None
        term._writer = None
        term._exit_code = None
        term.cols = 80
        term.rows = 25
        return module, term

    class FakeThread:
        """Поток ввода-вывода, который выходит по команде теста.

        die_on_join=True моделирует поток, который завершается после
        CancelIoEx; иначе он живёт до явного alive=False.
        """

        def __init__(self, die_on_join=False):
            self.alive = True
            self.die_on_join = die_on_join

        def is_alive(self):
            return self.alive

        def join(self, timeout=None):
            time.sleep(0.01 if not timeout else min(timeout, 0.01))
            if self.die_on_join:
                self.alive = False

    class StubbornK32:
        """Процесс не снимается: TerminateProcess и ожидание не срабатывают."""

        def __init__(self, base):
            self.base = base
            self.events = base.events

        def TerminateProcess(self, handle, code):
            self.events.append("terminate-failed")
            return 0

        def WaitForSingleObject(self, handle, timeout):
            return 258  # WAIT_TIMEOUT

        def CancelIoEx(self, handle, overlapped):
            self.events.append(f"cancel-{handle}")
            return 1

        def __getattr__(self, name):
            return getattr(self.base, name)

    def test_failed_kill_stops_reader_before_console_close(self):
        """Процесс пережил TerminateProcess, но читатель вышел: труба до консоли."""
        module, term = self._term()
        term._reader = self.FakeThread(die_on_join=True)
        term._k32 = self.StubbornK32(term._k32)
        with mock.patch.object(module, "REAP_TIMEOUT", 0.5):
            term.close()
        names = term._k32.events
        self.assertIn("terminate-failed", names)
        self.assertIn("cancel-2", names)
        self.assertLess(names.index("cancel-2"), names.index("close-handle-2"))
        self.assertLess(names.index("close-handle-2"), names.index("close-console"))
        self.assertEqual(names.count("close-handle-2"), 1)

    def test_failed_kill_keeps_pipe_while_reader_alive(self):
        """Живой читатель: дескриптор трубы и консоль не закрываются."""
        module, term = self._term()
        reader = self.FakeThread()
        term._reader = reader
        term._k32 = self.StubbornK32(term._k32)
        with mock.patch.object(module, "REAP_TIMEOUT", 0.3):
            term.close()
        names = term._k32.events
        self.assertIn("cancel-2", names)
        self.assertNotIn("close-handle-2", names)
        self.assertNotIn("close-console", names)
        self.assertEqual(term._hpc, 123)
        self.assertFalse(term._released)
        self.assertTrue(reader.alive)

    def test_kill_reports_result(self):
        module, term = self._term()
        self.assertTrue(term.kill())

        class DeafK32(type(term._k32)):
            def TerminateProcess(self, handle, code):
                return 0

            def WaitForSingleObject(self, handle, timeout):
                return 258

        term._k32 = DeafK32()
        self.assertFalse(term.kill())

    def test_reaper_and_retry_close_console_once(self):
        """Дочистка и повторный close() не закрывают псевдоконсоль дважды."""
        module, term = self._term()
        term._closed = True
        term._shutdown_started = True
        base = term._k32
        entered, unblock = threading.Event(), threading.Event()
        console_calls = []

        class SlowK32(type(base)):
            def __init__(self):
                super().__init__()
                self.events = base.events

            def ClosePseudoConsole(self, hpc):
                console_calls.append(hpc)
                entered.set()
                unblock.wait(5)
                base.ClosePseudoConsole(hpc)

            def __getattr__(self, name):
                return getattr(base, name)

        term._k32 = SlowK32()
        with mock.patch.object(module, "REAP_TIMEOUT", 5.0):
            first = threading.Thread(target=term.close, daemon=True)
            first.start()
            self.assertTrue(entered.wait(5), "первый close не дошёл до консоли")
            second = threading.Thread(target=term.close, daemon=True)
            second.start()
            time.sleep(0.1)
            # Второй вызов ждёт на замке теардауна, а не входит в консоль.
            self.assertEqual(console_calls, [123])
            unblock.set()
            first.join(5)
            second.join(5)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(console_calls, [123])
        self.assertTrue(term._released)

    def test_interrupted_join_schedules_cleanup_and_recovers(self):
        """Прерывание на ожидании потоков не оставляет дескрипторы без владельца."""
        module, term = self._term()
        with mock.patch.object(module, "REAP_TIMEOUT", 0.5):
            with mock.patch.object(term, "_join", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    term.close()
            self.assertTrue(term._shutdown_started)
            self.assertFalse(term._released)
            term.close()
        self.assertTrue(term._released)
        for handle in (1, 2, 3):
            self.assertEqual(term._k32.events.count(f"close-handle-{handle}"), 1)
        self.assertEqual(term._k32.events.count("close-console"), 1)

    def test_interrupted_console_close_keeps_hpc_recoverable(self):
        """Сбой до ClosePseudoConsole оставляет консоль учтённой и снимается позже."""
        module, term = self._term()
        with mock.patch.object(module, "REAP_TIMEOUT", 0.5):
            with mock.patch.object(term, "kill", side_effect=RuntimeError("нет процесса")):
                with self.assertRaises(RuntimeError):
                    term.close()
            self.assertEqual(term._hpc, 123)
            self.assertTrue(term._shutdown_started)
            term.close()
        self.assertEqual(term._k32.events.count("close-console"), 1)
        self.assertEqual(term._hpc, 0)
        for handle in (1, 2, 3):
            self.assertEqual(term._k32.events.count(f"close-handle-{handle}"), 1)

    def test_concurrent_close_during_initial_shutdown(self):
        """Второй close() во время первичного не закрывает дескрипторы повторно."""
        module, term = self._term()
        entered, unblock = threading.Event(), threading.Event()
        base = term._k32
        outer = self

        class SlowK32(type(base)):
            def __init__(self):
                super().__init__()
                self.events = base.events

            def CloseHandle(self, handle):
                if handle == 2:
                    entered.set()
                    unblock.wait(5)
                return base.CloseHandle(handle)

            def __getattr__(self, name):
                return getattr(base, name)

        term._k32 = SlowK32()
        term._reader = None  # ветка «читателя нет»: труба закрывается раньше консоли
        first = threading.Thread(target=term.close, daemon=True)
        first.start()
        outer.assertTrue(entered.wait(5), "первичный close не дошёл до CloseHandle(2)")
        term.close()
        unblock.set()
        first.join(5)
        self.assertFalse(first.is_alive())
        self.assertEqual(term._k32.events.count("close-handle-2"), 1)
        self.assertEqual(term._k32.events.count("close-console"), 1)
        self.assertEqual(term._k32.events.count("close-handle-3"), 1)
        self.assertEqual(term._k32.events.count("close-handle-1"), 1)
        self.assertTrue(term._released)

    def test_late_thread_exit_releases_handles_on_repeat_close(self):
        module, term = self._term()
        reader, writer = self.FakeThread(), self.FakeThread()
        term._reader, term._writer = reader, writer
        with mock.patch.object(module, "REAP_TIMEOUT", 0.3):
            term.close()
            # Живой ввод-вывод: дескрипторы труб не закрываются, процесс и
            # псевдоконсоль снимаются сразу.
            self.assertNotIn("close-handle-1", term._k32.events)
            self.assertNotIn("close-handle-2", term._k32.events)
            self.assertEqual(term._k32.events.count("close-handle-3"), 1)
            self.assertEqual(term._k32.events.count("close-console"), 1)
            self.assertFalse(term._released)

            reader.alive = writer.alive = False
            term.close()
        self.assertEqual(term._k32.events.count("close-handle-1"), 1)
        self.assertEqual(term._k32.events.count("close-handle-2"), 1)
        self.assertTrue(term._released)
        term.close()
        self.assertEqual(term._k32.events.count("close-handle-1"), 1)

    def test_unconfirmed_terminate_keeps_console_open(self):
        _, term = self._term()
        self.assertFalse(term.terminate(grace=0.1, confirmed=lambda: False))
        self.assertNotIn("close-console", term._k32.events)
        self.assertNotIn("terminate", term._k32.events)
        self.assertEqual(term._hpc, 123)

    def test_confirmed_terminate_kills_then_closes(self):
        module, term = self._term()
        saved = module.ACK_GRACE
        module.ACK_GRACE = 0.1
        self.addCleanup(setattr, module, "ACK_GRACE", saved)
        self.assertTrue(term.terminate(grace=0.1, confirmed=lambda: True))
        events = term._k32.events
        self.assertIn("terminate", events)
        self.assertIn("close-console", events)
        self.assertLess(events.index("terminate"), events.index("close-console"))
        self.assertEqual(term._hpc, 0)
        self.assertEqual(term._hprocess, 0)

    def test_close_is_idempotent(self):
        _, term = self._term()
        term.close()
        first = list(term._k32.events)
        term.close()
        self.assertEqual(term._k32.events, first)

    def test_resize_reports_failure(self):
        _, term = self._term()
        self.assertTrue(term.resize(100, 30))
        term._k32.resize_result = -1
        self.assertFalse(term.resize(100, 30))
        self.assertEqual(term.cols, 100)

    def test_resize_clamps_to_signed_short(self):
        _, term = self._term()
        term.resize(0, 99999)
        self.assertEqual((term.cols, term.rows), (1, 32767))


class _FakeStartup(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_ulong)]


class _FakeStartupEx(ctypes.Structure):
    _fields_ = [("StartupInfo", _FakeStartup), ("lpAttributeList", ctypes.c_void_p)]


class _FakeProcessInfo(ctypes.Structure):
    _fields_ = [
        ("hProcess", ctypes.c_void_p),
        ("hThread", ctypes.c_void_p),
        ("dwProcessId", ctypes.c_ulong),
        ("dwThreadId", ctypes.c_ulong),
    ]


class ConPtyStartupFailureTests(unittest.TestCase):
    """Сбой запуска потока после CreateProcess не оставляет процесс без владельца."""

    class FakeK32:
        def __init__(self):
            self.events = []
            self.next_pipe = 10
            self.alive = True

        def SetHandleInformation(self, handle, mask, flags):
            return 1

        def CreatePipe(self, read_out, write_out, *_rest):
            read_out._obj.value = self.next_pipe
            write_out._obj.value = self.next_pipe + 1
            self.events.append(("pipe", self.next_pipe, self.next_pipe + 1))
            self.next_pipe += 2
            return 1

        def CreatePseudoConsole(self, size, in_read, out_write, flags, hpc_out):
            hpc_out._obj.value = 99
            self.events.append(("pseudoconsole", 99))
            return 0

        def InitializeProcThreadAttributeList(self, buffer, count, flags, size_out):
            if buffer is None:
                size_out._obj.value = 64
            return 1

        def UpdateProcThreadAttribute(self, *_args):
            return 1

        def DeleteProcThreadAttributeList(self, buffer):
            self.events.append(("delete-attributes",))

        def CreateProcessW(self, app, command, pa, ta, inherit, flags, env, cwd,
                           startup, info_out):
            info = info_out._obj
            info.hProcess = 200
            info.hThread = 201
            info.dwProcessId = 4242
            self.events.append(("create-process", 200))
            return 1

        def GetExitCodeProcess(self, handle, code_out):
            code_out._obj.value = 259 if self.alive else 0
            return 1

        def TerminateProcess(self, handle, code):
            self.events.append(("terminate", handle))
            self.alive = False
            return 1

        def WaitForSingleObject(self, handle, timeout):
            return 0

        def ClosePseudoConsole(self, hpc):
            self.events.append(("close-pseudoconsole", hpc))

        def CloseHandle(self, handle):
            self.events.append(("close-handle", handle))
            return 1

        def ResizePseudoConsole(self, hpc, size):
            return 0

    Startup = _FakeStartup
    StartupEx = _FakeStartupEx
    ProcessInfo = _FakeProcessInfo

    def _module_and_term(self):
        module = __import__("conpty")
        term = object.__new__(module.ConPty)
        term._k32 = self.FakeK32()
        term._check_platform = lambda: None
        term._COORD = lambda cols, rows: (cols, rows)
        term._SIEX = self.StartupEx
        term._PI = self.ProcessInfo
        term.argv = ["child"]
        term.env = {}
        term.cols = 80
        term.rows = 25
        term.pid = None
        term._hpc = 0
        term._hprocess = 0
        term._in_write = 0
        term._out_read = 0
        term._queue = queue.Queue()
        term._outbox = queue.Queue()
        term._reader = None
        term._writer = None
        term._closed = False
        term._shutdown_started = False
        term._released = False
        term._lock = threading.Lock()
        term._teardown = threading.Lock()
        term._exit_code = None
        return module, term

    def _run_with_failing_thread(self, fail_at=None, construct_at=None):
        module, term = self._module_and_term()
        outer = self

        class FakeThread:
            created = 0

            def __init__(self, target=None, daemon=None):
                self.target = target
                self.daemon = daemon
                FakeThread.created += 1
                self.number = FakeThread.created
                if construct_at is not None and self.number == construct_at:
                    raise RuntimeError("поток не создан")

            def start(self):
                if fail_at is not None and self.number == fail_at:
                    raise RuntimeError("поток не запустился")

            def is_alive(self):
                return False

        saved = module.threading.Thread
        module.threading.Thread = FakeThread
        try:
            with outer.assertRaises(RuntimeError):
                term._start()
        finally:
            module.threading.Thread = saved
        return term

    def _assert_ownerless_resources_released(self, term):
        events = term._k32.events
        self.assertIn(("terminate", 200), events)
        self.assertEqual(
            collections.Counter(event[1] for event in events
                                if event[0] == "close-pseudoconsole"),
            collections.Counter({99: 1}), events)
        closed = collections.Counter(event[1] for event in events
                                     if event[0] == "close-handle")
        self.assertEqual(closed, collections.Counter(
            {10: 1, 11: 1, 12: 1, 13: 1, 200: 1, 201: 1}), events)
        self.assertEqual(term._hpc, 0)
        self.assertEqual(term._hprocess, 0)

    def test_first_thread_start_failure_releases_resources(self):
        self._assert_ownerless_resources_released(
            self._run_with_failing_thread(fail_at=1))

    def test_second_thread_start_failure_releases_resources(self):
        self._assert_ownerless_resources_released(
            self._run_with_failing_thread(fail_at=2))

    def test_reader_construction_failure_releases_resources(self):
        self._assert_ownerless_resources_released(
            self._run_with_failing_thread(construct_at=1))

    def test_writer_construction_failure_releases_resources(self):
        self._assert_ownerless_resources_released(
            self._run_with_failing_thread(construct_at=2))


@unittest.skipUnless(sys.platform.startswith("linux"),
                     "источники темы Linux проверяются на Linux")
class SystemThemeDetectionTests(unittest.TestCase):
    """Определение оформления ОС: разбор ответов платформ и порядок источников."""

    def test_apple_style_values(self):
        self.assertEqual(gui_app._theme_from_apple_style("Dark"), "dark")
        self.assertEqual(gui_app._theme_from_apple_style("dark"), "dark")
        self.assertEqual(gui_app._theme_from_apple_style(None), "light")

    def test_color_scheme_values(self):
        self.assertEqual(gui_app._theme_from_color_scheme("'prefer-dark'"), "dark")
        self.assertEqual(gui_app._theme_from_color_scheme("'prefer-light'"), "light")
        self.assertIsNone(gui_app._theme_from_color_scheme("'default'"))

    def test_theme_name_values(self):
        self.assertEqual(gui_app._theme_from_theme_name("Adwaita-dark"), "dark")
        self.assertEqual(gui_app._theme_from_theme_name("Breeze"), "light")
        self.assertIsNone(gui_app._theme_from_theme_name(""))

    def test_colorfgbg_values(self):
        self.assertEqual(gui_app._theme_from_colorfgbg("15;0"), "dark")
        self.assertEqual(gui_app._theme_from_colorfgbg("0;15"), "light")
        self.assertIsNone(gui_app._theme_from_colorfgbg(""))

    def test_macos_uses_tk_when_available(self):
        theme, source = gui_app.detect_system_theme(platform="darwin", tk_call=lambda _c: "1")
        self.assertEqual(("dark", "macos:tk-isdark"), (theme, source))

    def test_macos_falls_back_to_native_api(self):
        def broken(_command):
            raise RuntimeError("invalid command name")
        with mock.patch.object(gui_app, "_mac_theme_native", return_value="dark") as native:
            theme, source = gui_app.detect_system_theme(platform="darwin", tk_call=broken)
        self.assertEqual(("dark", "macos:NSUserDefaults"), (theme, source))
        self.assertTrue(native.called)

    def test_macos_unknown_is_reported(self):
        with mock.patch.object(gui_app, "_mac_theme_native", return_value=None), \
             mock.patch.object(gui_app, "_mac_theme_defaults", return_value=None):
            theme, source = gui_app.detect_system_theme(platform="darwin")
        self.assertIsNone(theme)
        self.assertEqual("macos:unknown", source)

    def test_linux_prefers_gtk_theme_env(self):
        with mock.patch.dict(os.environ, {"GTK_THEME": "Adwaita-dark"}, clear=False):
            theme, source = gui_app.detect_system_theme(platform="linux")
        self.assertEqual(("dark", "linux:env-GTK_THEME"), (theme, source))

    def test_linux_reads_gsettings_color_scheme(self):
        result = types.SimpleNamespace(returncode=0, stdout="'prefer-dark'\n", stderr="")
        clear_env = {k: v for k, v in os.environ.items() if k != "GTK_THEME"}
        with mock.patch.dict(os.environ, clear_env, clear=True), \
             mock.patch.object(gui_app, "_run_quiet", return_value=result):
            theme, source = gui_app.detect_system_theme(platform="linux")
        self.assertEqual(("dark", "linux:gsettings-color-scheme"), (theme, source))

    def test_linux_falls_back_to_kde(self):
        calls = []

        def fake_run(command, timeout=2.0):
            calls.append(command[0])
            if command[0].startswith("kreadconfig"):
                return types.SimpleNamespace(returncode=0, stdout="BreezeDark\n", stderr="")
            return types.SimpleNamespace(returncode=1, stdout="", stderr="")

        clear_env = {k: v for k, v in os.environ.items()
                     if k not in ("GTK_THEME", "COLORFGBG")}
        with mock.patch.dict(os.environ, clear_env, clear=True), \
             mock.patch.object(gui_app, "_run_quiet", side_effect=fake_run):
            theme, source = gui_app.detect_system_theme(platform="linux")
        self.assertEqual("dark", theme)
        self.assertIn("kreadconfig", source)
        self.assertTrue(any(name.startswith("kreadconfig") for name in calls))

    def test_linux_unknown_without_signals(self):
        clear_env = {k: v for k, v in os.environ.items()
                     if k not in ("GTK_THEME", "COLORFGBG")}
        with mock.patch.dict(os.environ, clear_env, clear=True), \
             mock.patch.object(gui_app, "_run_quiet",
                               return_value=types.SimpleNamespace(returncode=1, stdout="", stderr="")):
            theme, source = gui_app.detect_system_theme(platform="linux")
        self.assertIsNone(theme)
        self.assertEqual("linux:unknown", source)

    def test_kde_desktop_wins_over_installed_gnome(self):
        """На KDE нельзя брать тему из настроек GNOME, даже если они есть."""
        calls = []

        def fake_run(command, timeout=2.0):
            calls.append(" ".join(command))
            if command[0].startswith("kreadconfig"):
                return types.SimpleNamespace(returncode=0, stdout="BreezeDark\n", stderr="")
            if command[-1] == "color-scheme":
                return types.SimpleNamespace(returncode=0, stdout="'default'\n", stderr="")
            return types.SimpleNamespace(returncode=0, stdout="'Adwaita'\n", stderr="")

        env = {k: v for k, v in os.environ.items()
               if k not in ("GTK_THEME", "COLORFGBG", "DESKTOP_SESSION")}
        env["XDG_CURRENT_DESKTOP"] = "KDE"
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(gui_app, "_run_quiet", side_effect=fake_run):
            theme, source = gui_app.detect_system_theme(platform="linux")
        self.assertEqual("dark", theme)
        self.assertTrue(source.startswith("linux:kreadconfig"), source)
        self.assertFalse(any("gsettings" in call for call in calls),
                         "на KDE gsettings не должен опрашиваться первым")

    def test_gnome_desktop_prefers_gsettings(self):
        calls = []

        def fake_run(command, timeout=2.0):
            calls.append(" ".join(command))
            if command[-1] == "color-scheme":
                return types.SimpleNamespace(returncode=0, stdout="'prefer-dark'\n", stderr="")
            return types.SimpleNamespace(returncode=1, stdout="", stderr="")

        env = {k: v for k, v in os.environ.items()
               if k not in ("GTK_THEME", "COLORFGBG", "DESKTOP_SESSION")}
        env["XDG_CURRENT_DESKTOP"] = "ubuntu:GNOME"
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(gui_app, "_run_quiet", side_effect=fake_run):
            theme, source = gui_app.detect_system_theme(platform="linux")
        self.assertEqual(("dark", "linux:gsettings-color-scheme"), (theme, source))
        self.assertFalse(any(call.startswith("kreadconfig") for call in calls))

    def test_windows_registry_value(self):
        with mock.patch.object(gui_app, "_windows_theme", return_value="dark"):
            self.assertEqual(("dark", "windows:registry"),
                             gui_app.detect_system_theme(platform="win32"))
        with mock.patch.object(gui_app, "_windows_theme", return_value=None):
            self.assertEqual((None, "windows:unknown"),
                             gui_app.detect_system_theme(platform="win32"))


class SystemThemeAppTests(unittest.TestCase):
    """Приложение: системная тема по умолчанию, живое переключение, память выбора."""

    def setUp(self):
        self.app = _build_app("0")
        self.addCleanup(self.app.close)

    def test_window_follows_system_theme_changes(self):
        with mock.patch.object(gui_app, "detect_system_theme",
                               return_value=("dark", "test:forced")):
            self.app._watch_system_theme(once=True)
        self.assertEqual("dark", self.app.theme_name)
        self.assertEqual(gui_app.DARK["console"], self.app.text.cget("background"))

        with mock.patch.object(gui_app, "detect_system_theme",
                               return_value=("light", "test:forced")):
            self.app._watch_system_theme(once=True)
        self.assertEqual("light", self.app.theme_name, "окно не переключилось без перезапуска")
        self.assertEqual(gui_app.LIGHT["console"], self.app.text.cget("background"))

    def test_no_manual_theme_switch_remains(self):
        """Ручного переключения нет: ни метода, ни горячей клавиши, ни подсказки."""
        self.assertFalse(hasattr(gui_app.App, "cycle_theme"))
        self.assertFalse(hasattr(gui_app.App, "toggle_theme"))
        self.assertFalse(hasattr(gui_app.App, "theme_mode"))
        self.assertEqual("", self.app.root.bind("<Command-t>"))
        self.assertNotIn("⌘T", gui_app.HINT_TEXT)

    def test_saved_theme_override_is_ignored(self):
        """Сохранённый ручной выбор прежних версий не перекрывает систему."""
        cfg = Path(tempfile.mkdtemp(prefix="cs-override-"))
        self.addCleanup(shutil.rmtree, cfg, True)
        path = cfg / "gui.json"
        path.write_text(json.dumps({"theme": "light", "geometry": "960x640"}), encoding="utf-8")
        with mock.patch.object(gui_app, "CONFIG_PATH", str(path)), \
             mock.patch.object(gui_app, "detect_system_theme",
                               return_value=("dark", "test:forced")):
            app = gui_app.App("0")
            try:
                self.assertEqual("dark", app.theme_name)
                self.assertNotIn("theme", app.config)
            finally:
                app.close()
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("theme", saved, "переопределение темы должно удаляться из настроек")

    def test_watcher_keeps_polling_after_failure(self):
        """Сбой одного опроса не останавливает слежение за темой ОС."""
        scheduled = []
        fake_root = types.SimpleNamespace(after=lambda delay, callback=None: scheduled.append(delay))
        app = types.SimpleNamespace(root=fake_root)
        app.set_theme = mock.Mock(side_effect=RuntimeError("boom"))
        app._watch_system_theme = gui_app.App._watch_system_theme.__get__(app)
        with mock.patch("builtins.print"):
            gui_app.App._watch_system_theme(app)
        app.set_theme.assert_called_once_with()
        self.assertEqual([3000], scheduled, "следующий опрос не запланирован")

    def test_watcher_retries_redraw_after_failure(self):
        """Реальные set_theme и наблюдатель: сбой перерисовки откатывается и повторяется."""
        scheduled = []
        fake_root = types.SimpleNamespace(after=lambda delay, callback=None: scheduled.append(delay))
        app = types.SimpleNamespace(
            theme_name="light", pal=gui_app.LIGHT,
            root=fake_root, _theme_watch_error=False,
        )
        redraws = []

        def apply_theme():
            if not redraws:
                redraws.append("boom")
                raise RuntimeError("boom")
            redraws.append(app.theme_name)

        app._apply_theme = apply_theme
        app.detect_theme = lambda: ("dark", "test:forced")
        app.system_theme_name = "dark"
        app.system_theme = gui_app.App.system_theme.__get__(app)
        app.set_theme = gui_app.App.set_theme.__get__(app)
        app._watch_system_theme = gui_app.App._watch_system_theme.__get__(app)

        with mock.patch("builtins.print"):
            app._watch_system_theme()
        self.assertEqual("light", app.theme_name, "сбой не откатил состояние темы")
        self.assertIs(gui_app.LIGHT, app.pal)
        self.assertEqual(["boom"], redraws)

        with mock.patch("builtins.print"):
            app._watch_system_theme()
        self.assertEqual("dark", app.theme_name, "повторный опрос не докрасил окно")
        self.assertIs(gui_app.DARK, app.pal)
        self.assertEqual(["boom", "dark"], redraws)
        self.assertEqual([3000, 3000], scheduled, "слежение прервалось после сбоя")
        self.assertTrue(app._theme_watch_error, "сбой не отмечен в диагностике")

    def test_unknown_system_theme_defaults_to_light(self):
        with mock.patch.object(gui_app, "detect_system_theme",
                               return_value=(None, "linux:unknown")):
            self.app.set_theme("auto")
        self.assertEqual("light", self.app.theme_name)
        self.assertIn("default-light", self.app.system_theme_source)

    def test_theme_resolver_removed(self):
        """Режимов больше нет: только системная тема и метод её применения."""
        self.assertFalse(hasattr(gui_app, "resolve_theme_mode"))
        self.assertFalse(hasattr(gui_app, "THEME_MODES"))
        signature = inspect.signature(gui_app.App.set_theme)
        self.assertEqual(["self", "initial"], list(signature.parameters))


class ThemeReportProcessTests(unittest.TestCase):
    """`--theme-report` в отдельном процессе: фактическое поведение сборки."""

    def run_report(self, workdir: Path, *extra: str):
        env = dict(os.environ, CS_CONFIG_DIR=str(workdir))
        env.pop("PYTHONPATH", None)
        return subprocess.run(
            [sys.executable, "-B", str(Path(GUI) / "app.py"), "--theme-report", *extra],
            capture_output=True, text=True, env=env, timeout=120,
        )

    def make_dir(self) -> Path:
        workdir = Path(tempfile.mkdtemp(prefix="cs-theme-"))
        self.addCleanup(shutil.rmtree, workdir, True)
        return workdir

    def test_report_keeps_saved_settings(self):
        """Диагностика не меняет файл настроек приложения."""
        workdir = self.make_dir()
        saved = workdir / "gui.json"
        saved.write_text('{"geometry": "960x640"}', encoding="utf-8")
        before = saved.read_bytes()
        proc = self.run_report(workdir)
        self.assertEqual(0, proc.returncode, proc.stderr[-400:])
        self.assertEqual(before, saved.read_bytes(), "report_themes перезаписал настройки")

    def test_report_theme_is_system_theme(self):
        proc = self.run_report(self.make_dir())
        self.assertEqual(0, proc.returncode, proc.stderr[-400:])
        line = next(ln for ln in proc.stdout.splitlines() if ln.startswith("THEMES "))
        data = json.loads(line[len("THEMES "):])
        self.assertIn(data["theme"], ("dark", "light"))
        self.assertEqual(data["system"]["theme"] or "light", data["theme"])
        self.assertTrue(data["follows_system"])
        self.assertNotIn("auto_theme", data, "режимов auto больше нет")


class RenderIntegrityTests(unittest.TestCase):
    """Журнал окна совпадает с экраном: переводы строк не теряются."""

    MENU = [
        "CarrierSelector v.6.5.2",
        "1. Привязать пакет: выбрать одну SIM или обе",
        "2. Обе SIM одновременно: отдельный пакет для каждой",
        "3. Вернуть профиль, встроенный в iOS (удалить привязку пакета)",
        "4. Текущие профили всех SIM (без записи)",
        "5. Проверить встроенные профили (без записи)",
        "6. Справка: APN и MMS операторов России и Беларуси",
        "7. Старый способ возврата: поставить сохранённый исходный пакет",
        "0. Выход",
    ]

    def setUp(self):
        self.app = _build_app("0")
        self.addCleanup(self.app.close)
        self.app.screen.resize(12, 80)
        self.app.root.update_idletasks()

    def feed(self, text: str):
        self.app.screen.feed(text)
        self.app._render()

    def widget_rows(self):
        """Все строки виджета: обрезка скрыла бы накопленные лишние строки."""
        return self.app._widget_body()

    def screen_rows(self):
        return [line for line, _ in self.app.screen.visible_lines(self.app.offset)]

    def test_repeated_menu_keeps_prompt_on_its_own_line(self):
        """После «Неизвестный пункт» меню печатается заново без склейки строк."""
        self.feed("\r\n".join(self.MENU) + "\r\n")
        self.feed("Выберите действие: t\r\n")
        self.feed("Неизвестный пункт.\r\n\r\n")
        self.feed("Нажмите Enter, чтобы вернуться в меню...\r\n")
        self.feed("\r\n" + "\r\n".join(self.MENU) + "\r\n")
        self.feed("Выберите действие: ")
        rows = self.widget_rows()
        self.assertEqual(self.screen_rows(), rows, "журнал разошёлся с экраном")
        self.assertIn("0. Выход", rows)
        self.assertIn("Выберите действие:", rows)
        for row in rows:
            both = "0. Выход" in row and "Выберите действие:" in row
            self.assertFalse(both, "перевод строки между меню и приглашением потерян")

    def test_replayed_session_keeps_every_line_break(self):
        """Реальный вывод ядра (меню, справка, повторное меню) без склейки строк."""
        fixture = Path(__file__).with_name("fixtures") / "gui-menu-session.bin"
        data = fixture.read_bytes()
        self.app.screen.resize(23, 100)
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        for i in range(0, len(data), 3):
            self.feed(decoder.decode(data[i:i + 3]))
        rows = self.widget_rows()
        self.assertEqual(23, len(rows))
        self.assertEqual(self.screen_rows(), rows, "журнал разошёлся с экраном")
        for row in rows:
            self.assertFalse("0. Выход" in row and "Выберите действие:" in row,
                             "перевод строки между меню и приглашением потерян")

    def corrupt_widget(self, mutate):
        """Портит виджет при включённом редактировании: иначе Tk молча игнорирует."""
        self.app.text.configure(state="normal")
        mutate()
        self.app.text.configure(state="disabled")

    def test_render_heals_widget_desync(self):
        """Повреждённый виджет лечится даже при неизменившемся экране."""
        self.feed("\r\n".join(self.MENU) + "\r\nВыберите действие: ")
        self.corrupt_widget(lambda: self.app.text.delete("5.0", "6.0"))
        self.assertNotEqual(self.screen_rows(), self.app._widget_body())
        self.app._render()
        self.assertEqual(self.screen_rows(), self.app._widget_body())

    def test_zero_rows_helpers_agree(self):
        """Пустой журнал: сверка, запись и разбор строк дают одно и то же."""
        app = gui_app.App.__new__(gui_app.App)
        app.text = types.SimpleNamespace(get=lambda *args: "")
        self.assertEqual([], app._widget_body())
        self.assertTrue(app._widget_matches([]))
        self.assertEqual("", gui_app.App._canonical_body([]))
        app.text = types.SimpleNamespace(get=lambda *args: "\n")
        self.assertEqual([""], app._widget_body())
        self.assertTrue(app._widget_matches([""]))

    def test_failed_write_invalidates_signatures(self):
        """Сбой записи не оставляет подписи, иначе неполная отрисовка не повторится."""
        self.feed("\r\n".join(self.MENU) + "\r\nВыберите действие: ")
        app = self.app
        original = app._write_changes

        def boom(*_args):
            raise RuntimeError("сбой отрисовки")

        app._write_changes = boom
        self.addCleanup(setattr, app, "_write_changes", original)
        app.screen.dirty = True
        with self.assertRaises(RuntimeError):
            app._render()
        self.assertEqual([], app._rendered_sig)
        self.assertEqual("disabled", str(app.text.cget("state")))

    def test_extra_widget_rows_are_detected(self):
        """Лишние строки в виджете не скрываются обрезкой при сверке."""
        self.feed("\r\n".join(self.MENU) + "\r\nВыберите действие: ")
        self.corrupt_widget(lambda: self.app.text.insert("end-1c", "лишняя строка\n"))
        self.assertFalse(self.app._widget_matches(self.screen_rows()),
                         "лишняя строка виджета не замечена")
        self.app._render()
        self.assertTrue(self.app._widget_matches(self.screen_rows()))
        self.assertEqual(self.screen_rows(), self.app._widget_body())

    def test_row_write_does_not_swallow_newline(self):
        """Перезапись средней строки не склеивает её с соседями."""
        self.feed("первая\r\n0. Выход\r\nтретья\r\nВыберите действие: ")
        index = self.screen_rows().index("0. Выход")
        self.assertNotEqual("", self.screen_rows()[index + 1], "после строки нет соседа")
        self.app.text.configure(state="normal")
        self.app._row_line(index, "0. Выход", [])
        rows = self.app._widget_body()
        self.app.text.configure(state="disabled")
        self.assertEqual(len(rows), len(self.screen_rows()), "изменилось число строк виджета")
        self.assertEqual("0. Выход", rows[index])
        self.assertEqual(self.screen_rows()[index + 1], rows[index + 1],
                         "строка после изменённой потерялась")
        self.assertTrue(self.app._widget_matches(self.screen_rows()),
                        "текст виджета разошёлся с экраном")


class FontSettingTests(unittest.TestCase):
    """Кегль шрифта: значение по умолчанию, границы, сохранение в gui.json."""

    def test_default_is_smaller_than_previous_size(self):
        """11 pt вместо 12: строки и знакоместа ниже примерно на 10 %."""
        self.assertEqual(11, gui_app.FONT_DEFAULT)
        self.assertLess(gui_app.FONT_DEFAULT, 12)
        self.assertGreaterEqual(gui_app.FONT_DEFAULT, 10)
        self.assertGreaterEqual(gui_app.FONT_MIN, 8)
        self.assertLessEqual(gui_app.FONT_MAX, 32)

    def test_clamp_font_accepts_only_integers_in_range(self):
        self.assertEqual(13, gui_app.clamp_font("13"))
        self.assertEqual(13, gui_app.clamp_font(13))
        self.assertEqual(gui_app.FONT_DEFAULT, gui_app.clamp_font(None))
        self.assertEqual(gui_app.FONT_DEFAULT, gui_app.clamp_font(""))
        self.assertEqual(gui_app.FONT_DEFAULT, gui_app.clamp_font("крупно"))
        self.assertEqual(gui_app.FONT_DEFAULT, gui_app.clamp_font(11.5))
        self.assertEqual(gui_app.FONT_MAX, gui_app.clamp_font(999))
        self.assertEqual(gui_app.FONT_MIN, gui_app.clamp_font(1))
        self.assertEqual(gui_app.FONT_MIN, gui_app.clamp_font(-14))

    def test_close_saves_font_size_and_removes_theme(self):
        """Выбранный размер уходит в gui.json, ручной выбор темы — нет."""
        class Root:
            def attributes(self, name, *args):
                return False

            def geometry(self):
                return "900x600+0+0"

            def destroy(self):
                pass

        app = object.__new__(gui_app.App)
        app.session = None
        app._remove_own_state = lambda: None
        app.root = Root()
        app.config = {"theme": "light", "geometry": "960x640"}
        app.font_size = 14
        app.persist = True
        with mock.patch.object(gui_app, "save_config") as save:
            app.close()
        saved = save.call_args[0][0]
        self.assertEqual(14, saved["font_size"])
        self.assertNotIn("theme", saved)

    def test_zoom_hint_names_platform_keys(self):
        hint = gui_app.hint_text()
        self.assertIn("шрифт", hint)
        self.assertIn(gui_app.HINT_TEXT, hint)
        self.assertNotIn("⌘T", hint)


class RightEdgeUnicodeTests(unittest.TestCase):
    """Правый край: комбинирующий знак и широкий символ не теряются."""

    @staticmethod
    def row_width(row):
        return sum(console.Screen._char_width(ch) for ch in "".join(c.ch for c in row))

    def test_combining_mark_survives_the_delayed_wrap(self):
        term = console.Screen(2, 3)
        term.feed("abc\u0301")
        self.assertEqual("abc\u0301", "".join(cell.ch for cell in term.grid[0]))
        self.assertTrue(term.wrap_pending, "перенос всё ещё отложен")

    def test_combining_mark_keeps_its_base_style(self):
        term = console.Screen(2, 3)
        term.style = {"fg": "red"}
        term.feed("abc")
        term.feed("\u0301")
        self.assertEqual({"fg": "red"}, term.grid[0][2].style)

    def test_wide_glyph_moves_to_the_next_row(self):
        term = console.Screen(2, 4)
        term.feed("abc\u754c")
        rows = ["".join(cell.ch for cell in term.grid[row]) for row in range(2)]
        self.assertEqual("abc ", rows[0], "четвёртая колонка — заполнение, не половина глифа")
        self.assertTrue(rows[1].startswith("\u754c"))
        for index in (0, 1):
            self.assertLessEqual(self.row_width(term.grid[index]), 4)

    def test_wide_glyph_at_edge_keeps_the_cursor_after_it(self):
        term = console.Screen(2, 4)
        term.feed("abc\u754cX")
        self.assertEqual(3, term.cx, "курсор стоит за широким символом и X")
        self.assertEqual("X", term.grid[1][2].ch)


class ScreenReflowTests(unittest.TestCase):
    """Смена ширины (зум шрифта) пересчитывает переносы, не теряя текст."""

    def test_narrower_width_keeps_all_characters(self):
        term = console.Screen(6, 20)
        term.feed("abcdefghij" * 3 + "\r\n")
        before = term.plain_text()
        term.resize(6, 10)
        after = term.plain_text()
        self.assertEqual(before.replace("\n", ""), after.replace("\n", ""))
        self.assertEqual(10, term.cols)
        self.assertTrue(all(len(line) <= 10 for line, _ in term.visible_lines()))

    def test_cursor_follows_text_after_resize(self):
        term = console.Screen(6, 20)
        term.feed("abc")
        self.assertEqual(3, term.cx)
        term.resize(6, 10)
        self.assertEqual(3, term.cx)
        term.resize(6, 40)
        self.assertEqual(3, term.cx)

    def test_cursor_wraps_with_the_line(self):
        term = console.Screen(6, 10)
        term.feed("abcdefghij" + "klm")
        self.assertEqual((1, 3), (term.cy, term.cx))
        term.resize(6, 5)
        rows = [line for line, _ in term.visible_lines()]
        self.assertEqual("abcde", rows[0])
        self.assertEqual("fghij", rows[1])
        self.assertEqual("klm", rows[2])
        self.assertEqual((2, 3), (term.cy, term.cx))

    def test_styles_survive_reflow(self):
        term = console.Screen(6, 20)
        term.feed("\x1b[31mERROR\x1b[0m fail\r\n")
        term.resize(6, 8)
        _, spans = term.visible_lines()[0]
        self.assertTrue(any(style for _start, _end, style in spans), "стиль потерян")

    def test_resize_then_typing_appends_instead_of_overwriting(self):
        """После сужения следующий символ дописывается, а не затирает текст."""
        term = console.Screen(4, 40)
        term.feed("a" * 20)
        term.resize(4, 20)
        term.feed("X")
        rows = [line for line, _ in term.visible_lines()]
        self.assertEqual("a" * 20, rows[0], "символ в конце строки затёрт")
        self.assertEqual("X", rows[1])
        self.assertEqual(20, sum(row.count("a") for row in rows))

    def test_resize_with_full_rows_keeps_every_character(self):
        term = console.Screen(4, 40)
        term.feed("a" * 40)
        term.resize(4, 20)
        term.feed("X")
        rows = [line for line, _ in term.visible_lines()]
        self.assertEqual(40, sum(row.count("a") for row in rows), "символ потерян")
        self.assertEqual("X", rows[2])

    def test_prompt_trailing_space_survives_resize(self):
        """Пробел перед курсором — значимый текст, а не заполнение строки."""
        term = console.Screen(4, 20)
        term.feed("prompt: ")
        term.resize(4, 15)
        self.assertEqual(8, term.cx)
        term.feed("X")
        self.assertEqual("prompt: X", term.visible_lines()[0][0])

    def test_cursor_in_scrolled_history_does_not_corrupt_text(self):
        """Курсор, уехавший в историю, не затирает готовую строку."""
        term = console.Screen(3, 20, history_limit=2)
        for index in range(5):
            term.feed(f"{index}" * 15 + "\r\n")
        term.cy = max(0, term.cy - 2)
        term.resize(3, 10)
        before = [line for line, _ in term.visible_lines()]
        term.feed("X")
        after = [line for line, _ in term.visible_lines()]
        lost = "".join(before).replace(" ", "") == "".join(after).replace(" ", "").replace("X", "")
        self.assertTrue(lost, f"текст изменён: {before} -> {after}")

    def test_height_shrink_keeps_cursor_on_its_row(self):
        """Уменьшение высоты сдвигает строки: курсор остаётся на своей строке."""
        term = console.Screen(3, 20)
        term.feed("first\r\nsecond\r\nthird")
        term.cy, term.cx = 1, 0
        term.resize(2, 20)
        term.feed("X")
        rows = [line for line, _ in term.visible_lines()]
        self.assertEqual(["Xecond", "third"], rows[:2])

    def test_repeated_zoom_keeps_prompt_and_appends(self):
        """Серия сужений и расширений не сдвигает курсор и не теряет пробел."""
        term = console.Screen(4, 20)
        term.feed("prompt: ")
        for cols in (14, 9, 18, 24, 12, 20):
            term.resize(4, cols)
        term.feed("Y")
        rows = [line for line, _ in term.visible_lines()]
        self.assertTrue(rows[0].startswith("prompt: Y"), rows[:2])

    def test_wide_character_survives_narrowing(self):
        """Широкий символ не разрывается при сужении и остаётся в тексте."""
        term = console.Screen(3, 8)
        term.feed("abcd界ef")
        term.resize(3, 6)
        text = "".join(line for line, _ in term.visible_lines())
        self.assertIn("界", text)
        term.feed("X")
        after = "".join(line for line, _ in term.visible_lines())
        self.assertEqual(text.count("界"), after.count("界"), after)

    def test_capped_history_shrink_keeps_cursor_row(self):
        """Обрезка истории при уменьшении высоты не сдвигает курсор на чужую строку."""
        term = console.Screen(3, 20, history_limit=2)
        term.feed("A\r\nB\r\nC\r\nD\r\nE")
        term.move_to(1, 0)
        term.resize(2, 20)
        term.feed("X")
        rows = [line for line, _ in term.visible_lines()]
        self.assertEqual(["X", "E"], rows)

    def test_pending_wrap_keeps_trailing_space_on_cursor_row(self):
        """Пробел под курсором значим и при отложенном переносе."""
        term = console.Screen(4, 20)
        term.feed("a" * 19 + " ")
        self.assertTrue(term.wrap_pending)
        term.resize(4, 30)
        term.feed("X")
        row = term.visible_lines()[0][0].rstrip()
        self.assertEqual("a" * 19 + " X", row)

    def test_cursor_before_wide_char_follows_glyph(self):
        """Курсор перед широким символом переходит к его новой позиции."""
        term = console.Screen(4, 40)
        term.feed("a" * 19 + "界Z")
        term.move_to(0, 19)
        term.resize(4, 20)
        self.assertEqual((1, 0), (term.cy, term.cx))
        term.feed("X")
        rows = [line for line, _ in term.visible_lines()]
        self.assertEqual("a" * 19, rows[0].rstrip())
        self.assertTrue(rows[1].startswith("X"), rows[:2])
        self.assertIn("Z", rows[1])

    def test_height_growth_keeps_cursor_on_its_row(self):
        """Увеличение высоты дописывает строки снизу и не уводит курсор."""
        term = console.Screen(3, 20)
        term.feed("first\r\nsecond")
        term.resize(5, 20)
        term.feed("X")
        rows = [line for line, _ in term.visible_lines()]
        self.assertTrue(rows[1].startswith("secondX"), rows[:3])

    def test_resize_without_width_change_keeps_hard_line_breaks(self):
        """Перерисовка той же ширины не смещает курсор через жёсткий перевод строки."""
        term = console.Screen(3, 20)
        term.feed("first\r\nsecond\r\nthird\r")
        term.resize(3, 20)
        term.feed("X")
        rows = [line for line, _ in term.visible_lines()]
        self.assertTrue(rows[2].startswith("X"), rows)

    def test_cursor_at_line_start_survives_width_change(self):
        """Курсор в начале пустой строки остаётся в её начале, а не в конце соседней."""
        term = console.Screen(3, 20)
        term.feed("01234567890123456789\r\nsecond\r\n\r")
        term.resize(3, 10)
        term.feed("X")
        rows = [line for line, _ in term.visible_lines()]
        self.assertEqual("X", rows[-1], rows)

    def test_erase_line_modes_keep_cursor_placement(self):
        """Стёртая часть строки не влияет на позицию курсора при смене ширины."""
        term = console.Screen(3, 20)
        term.feed("abcdefghij\r\nnext")
        term.move_to(0, 2)
        term.erase_line(0)
        term.move_to(1, 0)
        term.resize(3, 25)
        term.feed("X")
        rows = [line for line, _ in term.visible_lines()]
        self.assertTrue(rows[1].startswith("Xext"), rows[:2])

    def test_reflow_keeps_rows_separate_when_scrolled(self):
        """Перенос с прокруткой не склеивает строки и не уводит курсор."""
        term = console.Screen(3, 20)
        term.feed("A\r\nprompt: \r\nZ\r\n")
        term.resize(3, 15)
        term.feed("Q")
        rows = [line.rstrip() for line, _ in term.visible_lines()]
        # Хвостовой пробел вне строки курсора незначим и не влияет на перенос.
        self.assertEqual(["prompt:", "Z", "Q"], rows)

    def test_widening_removes_pending_wrap(self):
        """После расширения отложенный перенос снимается: текст продолжается следом."""
        term = console.Screen(3, 10)
        term.feed("0123456789")
        self.assertTrue(term.wrap_pending)
        term.resize(3, 20)
        self.assertFalse(term.wrap_pending)
        term.feed("Q")
        rows = [line for line, _ in term.visible_lines()]
        self.assertEqual("0123456789Q", rows[0], rows)

    def test_wider_width_keeps_rows_apart(self):
        """Перенос — граница строки: обратное расширение не склеивает текст.

        Так же ведёт себя терминал без reflow (xterm): текст сохраняется,
        но ранее перенесённая строка остаётся отдельной.
        """
        term = console.Screen(6, 10)
        term.feed("abcdefghij" + "klm\r\nВторая\r\n")
        term.resize(6, 40)
        rows = [line for line, _ in term.visible_lines()]
        self.assertEqual(["abcdefghij", "klm", "Вторая"], rows[:3])


class FontZoomAppTests(unittest.TestCase):
    """Зум на живом окне: шрифт, геометрия, курсор и сверка виджета."""

    def setUp(self):
        self.app = _build_app("0", persist=False)
        self.addCleanup(self.app.close)
        self.app.root.update_idletasks()
        self.app.screen.resize(12, 60)
        self.app._render()

    def size_of(self, font):
        return int(str(font.cget("size")))

    def test_default_font_is_one_point_smaller(self):
        self.assertEqual(gui_app.FONT_DEFAULT, self.app.font_size)
        self.assertEqual(gui_app.FONT_DEFAULT, self.size_of(self.app.f_mono))
        self.assertEqual(gui_app.FONT_DEFAULT, self.size_of(self.app.f_mono_bold))

    def test_zoom_steps_and_bounds(self):
        app = self.app
        app.set_font_size(app.font_size + 1)
        self.assertEqual(gui_app.FONT_DEFAULT + 1, self.size_of(app.f_mono))
        self.assertEqual(gui_app.FONT_DEFAULT + 1, self.size_of(app.f_mono_bold))
        app.set_font_size(999)
        self.assertEqual(gui_app.FONT_MAX, app.font_size)
        app.set_font_size(0)
        self.assertEqual(gui_app.FONT_MIN, app.font_size)
        app.set_font_size(gui_app.FONT_DEFAULT)
        self.assertEqual(gui_app.FONT_DEFAULT, self.size_of(app.f_mono))

    def test_geometry_recalculated_for_every_size(self):
        app = self.app
        widths = {}
        for size in (gui_app.FONT_MIN, gui_app.FONT_DEFAULT, gui_app.FONT_MAX):
            app.set_font_size(size)
            app.root.update_idletasks()
            app._sync_size()
            widths[size] = (app.screen.cols, app.screen.rows)
            self.assertEqual(app._last_size, (app.screen.cols, app.screen.rows))
            self.assertGreater(app.screen.cols, 0)
        self.assertGreater(widths[gui_app.FONT_MIN][0], widths[gui_app.FONT_DEFAULT][0])
        self.assertGreater(widths[gui_app.FONT_DEFAULT][0], widths[gui_app.FONT_MAX][0])
        self.assertGreater(widths[gui_app.FONT_MIN][1], widths[gui_app.FONT_MAX][1])

    def test_menu_stays_intact_at_every_size(self):
        app = self.app
        menu = ("CarrierSelector v.6.5.2\r\n1. Привязать пакет: выбрать одну SIM или обе\r\n"
                "0. Выход\r\nВыберите действие: ")
        app.screen.feed(menu)
        app._render()
        for size in (gui_app.FONT_MIN, gui_app.FONT_DEFAULT, gui_app.FONT_MAX):
            app.set_font_size(size)
            app.root.update_idletasks()
            app._sync_size()
            app._render()
            fresh = [line for line, _ in app.screen.visible_lines(app.offset)]
            self.assertTrue(app._widget_matches(fresh), f"виджет разошёлся при {size} pt")
            journal = app._journal_text()
            self.assertEqual(1, journal.count("0. Выход"))
            self.assertEqual(1, journal.count("Выберите действие:"))
            self.assertNotIn("ВыходВыберите", journal)

    def test_zoom_shortcut_dispatches_on_live_window(self):
        """Нажатие стандартного сочетания действительно меняет кегль."""
        app = self.app
        app.root.update()
        app.text.focus_force()
        app.root.update()
        app.text.event_generate("<Control-equal>")
        app.root.update()
        self.assertEqual(gui_app.FONT_DEFAULT + 1, app.font_size)
        self.assertEqual(gui_app.FONT_DEFAULT + 1, int(str(app.f_mono.cget("size"))))
        app.text.event_generate("<Control-minus>")
        app.root.update()
        self.assertEqual(gui_app.FONT_DEFAULT, app.font_size)
        app.set_font_size(gui_app.FONT_MAX)
        app.text.event_generate("<Control-0>")
        app.root.update()
        self.assertEqual(gui_app.FONT_DEFAULT, app.font_size)

    def test_saved_size_is_restored_on_next_start(self):
        """Сохранённый размер читается при следующем запуске."""
        workdir = Path(tempfile.mkdtemp(prefix="cs-font-"))
        self.addCleanup(shutil.rmtree, workdir, True)
        path = workdir / "gui.json"
        path.write_text('{"font_size": 15, "geometry": "960x640+0+0"}', encoding="utf-8")
        with mock.patch.object(gui_app, "CONFIG_PATH", str(path)):
            config = gui_app.load_config()
        self.assertEqual(15, gui_app.clamp_font(config.get("font_size")))
        path.write_text('{"font_size": "нет"}', encoding="utf-8")
        with mock.patch.object(gui_app, "CONFIG_PATH", str(path)):
            config = gui_app.load_config()
        self.assertEqual(gui_app.FONT_DEFAULT, gui_app.clamp_font(config.get("font_size")))

    def test_zoom_keys_are_bound_on_text_and_window(self):
        for widget in (self.app.text, self.app.root):
            for sequence in ("<Control-equal>", "<Control-minus>", "<Control-plus>",
                             "<Command-equal>", "<Command-minus>", "<Control-0>"):
                self.assertTrue(widget.bind(sequence), f"нет привязки {sequence}")


class MenuRepeatProcessTests(unittest.TestCase):
    """Сценарий владельца целиком: реальный ввод, PTY и отрисовка окна."""

    def test_unknown_choice_keeps_prompt_on_its_own_line(self):
        workdir = Path(tempfile.mkdtemp(prefix="cs-menu-"))
        self.addCleanup(shutil.rmtree, workdir, True)
        env = dict(os.environ, CS_CONFIG_DIR=str(workdir))
        env.pop("PYTHONPATH", None)
        # Окно закрывается по факту сценария (--finish-on-script), а --after
        # остаётся только верхней границей: иначе на загруженном раннере шаги
        # 1/2/3 с не успевают к сроку и проверка падает не по существу.
        proc = subprocess.run(
            [sys.executable, "-B", str(Path(GUI) / "app.py"), "--after", "12",
             "--finish-on-script", "--measure", "--script", "1=t,2=,3=-1"],
            capture_output=True, text=True, env=env, timeout=180,
        )
        self.assertEqual(0, proc.returncode, proc.stderr[-600:])
        self.assertIn("MEASURE ", proc.stdout, proc.stderr[-600:])
        line = next(ln for ln in proc.stdout.splitlines() if ln.startswith("MEASURE "))
        data = json.loads(line[len("MEASURE "):])
        self.assertIs(False, data["render_mismatch"], "виджет разошёлся с экраном")
        self.assertTrue(data["widget_rows"] > 0, "журнал пуст: сценарий не выполнился")
        tail = data["tail"]
        self.assertTrue(tail and all(isinstance(item, str) for item in tail),
                        "хвост журнала пуст: проверка склейки ничего не доказывает")
        marks = data["marks"]
        self.assertGreaterEqual(marks["prompts"], 2, "приглашение не повторялось")
        self.assertGreaterEqual(marks["unknown"], 2, "оба ввода не дошли до ядра")
        self.assertGreaterEqual(marks["menu"], 2, "меню не напечаталось повторно")
        # Счётчики поведения сами по себе не доказывают, что сценарий дошёл до
        # конца: при отзыве права или страховочном таймере они выглядят так же.
        self.assertEqual(0, data["steps_left"], "очередь сценария не пуста")
        self.assertIs(False, data["script_revoked"], "право на ввод отозвано")
        self.assertEqual("script", data["finish_reason"], "окно закрыл не сценарий")
        for row in data["tail"]:
            self.assertFalse("0. Выход" in row and "Выберите действие:" in row,
                             "перевод строки между меню и приглашением потерян")


class Utf8EraseInputTests(unittest.TestCase):
    """Кириллица стирается посимвольно, латиница доходит до ядра без примесей.

    Без IUTF8 канонический tty удаляет Backspace один байт, а не символ:
    половина UTF-8-последовательности остаётся в буфере, экран при этом
    выглядит правильно, и строгое подтверждение (`INSTALL`, `RESET`, `RETRY`,
    `FOREIGN`) отклоняло верный ввод.
    """

    def setUp(self):
        if os.name != "posix":
            self.skipTest("pty и termios есть только в POSIX")

    # ------------------------------------------------------------- вспомогательное
    def _sessions(self, argv):
        env = dict(os.environ, LC_ALL="en_US.UTF-8", LANG="en_US.UTF-8",
                   CS_CONFIG_DIR=tempfile.mkdtemp(prefix="cs-input-"))
        self.addCleanup(shutil.rmtree, env["CS_CONFIG_DIR"], True)
        session = gui_app.PtySession(argv, env, 80, 24)
        screen = Screen(24, 80)
        self.addCleanup(self._stop, session)

        def pump(duration):
            end = time.time() + duration
            while time.time() < end:
                data = session.read()
                if data:
                    screen.feed(data.decode("utf-8", "replace"))
                time.sleep(0.01)

        return session, screen, pump

    @staticmethod
    def _stop(session):
        proc = getattr(session, "proc", None)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        master = getattr(session, "master", None)
        if master is not None:
            try:
                os.close(master)
            except OSError:
                pass

    @staticmethod
    def _type(pump, session, text, pause=0.05):
        for ch in text:
            session.send(ch.encode())
            pump(pause)

    @staticmethod
    def _erase(pump, session, count):
        for _ in range(count):
            session.send(b"\x7f")
            pump(0.05)

    # ------------------------------------------------------------------- проверки
    def test_slave_erase_flag_is_set(self):
        import pty
        import termios

        flag = getattr(termios, "IUTF8", 0o40000)
        master, slave = pty.openpty()
        try:
            self.assertIs(True, gui_app.PtySession._utf8_erase(slave))
            self.assertTrue(termios.tcgetattr(slave)[0] & flag)
        finally:
            os.close(master)
            os.close(slave)

    def test_cyrillic_erased_then_all_words_arrive_clean(self):
        words = ["INSTALL", "RESET", "RETRY", "FOREIGN"]
        code = (
            "words = [input('P: ') for _ in range(%d)]; "
            "print('GOT=' + repr(words))" % len(words)
        )
        session, screen, pump = self._sessions([sys.executable, "-c", code])
        pump(0.8)
        for word in words:
            self._type(pump, session, "ШТЫЕФДД")
            self._erase(pump, session, 7)
            self._type(pump, session, word)
            session.send(b"\r")
            pump(0.4)
        pump(0.5)
        text = screen.plain_text(0)
        self.assertIn(repr(words).replace('"', "'"), text.replace('"', "'"), text)
        self.assertIn("P: INSTALL", text)

    def test_without_utf8_erase_input_arrives_broken(self):
        """Контроль: без настроенного slave тот же ввод искажается."""
        import pty

        code = "v = input('P: '); print('GOT=' + repr(v))"
        env = dict(os.environ, LC_ALL="en_US.UTF-8", LANG="en_US.UTF-8")
        master, slave = pty.openpty()
        # Контроль имеет смысл только с выключенным IUTF8: иначе он проверял бы
        # настройки терминала запуска, а не отсутствие нашей подготовки.
        import termios

        flag = gui_app.PtySession._iutf8_flag()
        attrs = termios.tcgetattr(slave)
        attrs[0] &= ~flag
        termios.tcsetattr(slave, termios.TCSANOW, attrs)
        self.assertFalse(termios.tcgetattr(slave)[0] & flag)
        proc = subprocess.Popen([sys.executable, "-c", code], stdin=slave,
                                stdout=slave, stderr=slave, close_fds=True, env=env)
        os.close(slave)
        self.addCleanup(os.close, master)
        self.addCleanup(proc.kill)
        screen = Screen(24, 80)
        out = b""

        def pump(duration):
            nonlocal out
            end = time.time() + duration
            while time.time() < end:
                r, _, _ = select.select([master], [], [], 0.02)
                if r:
                    try:
                        chunk = os.read(master, 4096)
                    except OSError:
                        return
                    if not chunk:
                        return
                    out += chunk
                    screen.feed(chunk.decode("utf-8", "replace"))
        pump(0.8)
        for ch in "ШТЫЕФДД":
            os.write(master, ch.encode())
            pump(0.05)
        for _ in range(7):
            os.write(master, b"\x7f")
            pump(0.05)
        for ch in "INSTALL":
            os.write(master, ch.encode())
            pump(0.05)
        os.write(master, b"\r")
        pump(1.0)
        proc.wait(timeout=10)
        text = out.decode("utf-8", "replace")
        # Ребёнок обязан ответить: отсутствие строки GOT означало бы сбой
        # запуска, а не подтверждённую порчу ввода.
        self.assertIn("GOT=", text, text)
        self.assertNotIn("GOT='INSTALL'", text, text)

    def test_paste_then_erase(self):
        session, screen, pump = self._sessions(
            [sys.executable, "-c", "v = input('P: '); print('GOT=' + repr(v))"])
        pump(0.8)
        session.send("ПРИВЕТ".encode())
        pump(0.1)
        self._erase(pump, session, 6)
        self._type(pump, session, "INSTALL")
        session.send(b"\r")
        pump(0.8)
        text = screen.plain_text(0)
        self.assertIn("P: INSTALL", text)
        self.assertIn("GOT='INSTALL'", text)

    def test_split_utf8_and_empty_backspace(self):
        session, screen, pump = self._sessions(
            [sys.executable, "-c", "v = input('P: '); print('GOT=' + repr(v))"])
        pump(0.8)
        payload = "Ш".encode()
        session.send(payload[:1])
        pump(0.1)
        session.send(payload[1:])
        pump(0.1)
        self._erase(pump, session, 1)
        self._erase(pump, session, 3)
        self._type(pump, session, "INSTALL")
        session.send(b"\r")
        pump(0.8)
        text = screen.plain_text(0)
        self.assertIn("GOT='INSTALL'", text)

    def test_repeated_corrections_leave_no_residue(self):
        code = "v = input('P: '); print('GOT=' + repr(v))"
        session, screen, pump = self._sessions([sys.executable, "-c", code])
        pump(0.8)
        for _ in range(3):
            self._type(pump, session, "ЖЖЖ")
            self._erase(pump, session, 3)
        self._type(pump, session, "IN")
        self._erase(pump, session, 2)
        self._type(pump, session, "INSTALL")
        session.send(b"\r")
        pump(0.8)
        text = screen.plain_text(0)
        self.assertIn("GOT='INSTALL'", text)

    def test_iutf8_flag_is_platform_specific(self):
        import termios

        table = gui_app.PtySession.IUTF8_BY_PLATFORM
        self.assertEqual({"darwin": 0x4000, "linux": 0o40000}, table)
        flag = gui_app.PtySession._iutf8_flag()
        self.assertTrue(flag)
        self.assertEqual(getattr(termios, "IUTF8", flag), flag)
        if sys.platform.startswith("linux"):
            self.assertEqual(0o40000, flag)
        elif sys.platform.startswith("darwin"):
            self.assertEqual(0x4000, flag)

    def test_iutf8_fallback_without_termios_attribute(self):
        """Без termios.IUTF8 код берётся из таблицы ОС, а не одно число для всех."""
        import termios

        real = getattr(termios, "IUTF8", None)
        try:
            if hasattr(termios, "IUTF8"):
                del termios.IUTF8
            for platform, expected in (("darwin", 0x4000), ("linux", 0o40000)):
                with mock.patch.object(sys, "platform", platform):
                    self.assertEqual(expected, gui_app.PtySession._iutf8_flag())
            with mock.patch.object(sys, "platform", "win32"):
                self.assertEqual(0, gui_app.PtySession._iutf8_flag())
        finally:
            if real is not None:
                termios.IUTF8 = real

    def test_utf8_erase_preserves_other_flags(self):
        import pty
        import termios

        master, slave = pty.openpty()
        try:
            before = termios.tcgetattr(slave)
            self.assertTrue(gui_app.PtySession._utf8_erase(slave))
            after = termios.tcgetattr(slave)
            flag = gui_app.PtySession._iutf8_flag()
            for index in (1, 2, 3, 4, 5):
                self.assertEqual(before[index], after[index], f"поле {index} изменилось")
            self.assertEqual(before[0] | flag, after[0] & ~0 | flag)
            self.assertEqual(before[0] & ~flag, after[0] & ~flag)
            self.assertEqual(before[6], after[6])
        finally:
            os.close(master)
            os.close(slave)

    def test_disabling_iutf8_breaks_the_same_input(self):
        """Мутация: без нашей настройки тот же ввод доходит испорченным."""
        code = "v = input('P: '); print('GOT=' + repr(v))"

        def without_iutf8(fd):
            """Прежнее поведение: флага нет, но CLI запускается."""
            import termios

            flag = gui_app.PtySession._iutf8_flag()
            attrs = termios.tcgetattr(fd)
            attrs[0] &= ~flag
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            return True

        # Мутация снимает флаг явно: свежий PTY не должен давать ложный фон.
        with mock.patch.object(gui_app.PtySession, "_utf8_erase",
                               staticmethod(without_iutf8)):
            session, screen, pump = self._sessions([sys.executable, "-c", code])
            pump(0.8)
            self._type(pump, session, "ШТЫЕФДД")
            self._erase(pump, session, 7)
            self._type(pump, session, "INSTALL")
            session.send(b"\r")
            pump(0.8)
            text = screen.plain_text(0)
        # Мутация доказана только если ребёнок ответил другим значением:
        # молчание означало бы сбой запуска, а не порчу строки.
        self.assertIn("GOT=", text, text)
        self.assertNotIn("GOT='INSTALL'", text, text)

    def test_exact_comparison_rejects_wrong_words(self):
        """Точное сравнение не ослаблено: регистр, префикс и омоглиф отклоняются."""
        code = (
            "out = []\n"
            "for _ in range(5):\n"
            "    out.append(input('P: ') == 'INSTALL')\n"
            "print('GOT=' + repr(out))"
        )
        session, screen, pump = self._sessions([sys.executable, "-c", code])
        pump(0.8)
        for word in ["install", "INSTAL", "ІNSTALL", "INSTALL!", "INSTALL"]:
            self._type(pump, session, word)
            session.send(b"\r")
            pump(0.3)
        pump(0.5)
        text = screen.plain_text(0)
        self.assertIn("GOT=[False, False, False, False, True]", text, text)


@unittest.skipUnless(os.name == "posix", "IUTF8 и PTY есть только в POSIX")
class PumpResilienceTests(unittest.TestCase):
    """Сбой отрисовки не останавливает обмен с CLI и лечится следующим кадром."""

    def _app(self, render):
        app = gui_app.App.__new__(gui_app.App)
        calls = []

        class Root:
            @staticmethod
            def winfo_exists():
                return 1

            @staticmethod
            def after(delay, callback):
                calls.append(delay)

        fed = []

        class Screen:
            dirty = True
            evicted = 0

            @staticmethod
            def feed(text):
                fed.append(text)

        chunks = [b"hello\n", b""]

        class Session:
            exit_code = None

            @staticmethod
            def flush():
                return None

            @staticmethod
            def read():
                return chunks.pop(0) if chunks else b""

            @staticmethod
            def poll():
                return None

        app.session = Session()
        app.screen = Screen()
        app.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        app.root = Root()
        app._child_done = False
        app._rendered = []
        app._rendered_sig = []
        gui_app.App._reset_document_state(app)
        app._render = render
        app._fed = fed
        app._scheduled = calls
        return app

    def test_render_failure_still_reschedules_and_drains(self):
        state = {"fail": True}

        def render():
            if state["fail"]:
                raise RuntimeError("отрисовка упала")

        app = self._app(render)
        gui_app.App._pump(app)
        self.assertEqual([16], app._scheduled)  # кадр не остановил цикл
        self.assertEqual(1, app._pump_failures)
        self.assertTrue(app.screen.dirty)  # кадр остаётся перерисовываемым
        state["fail"] = False
        gui_app.App._pump(app)
        self.assertEqual(0, app._pump_failures)
        self.assertIn("hello", "".join(app._fed))

    def test_dead_window_stops_the_loop(self):
        app = self._app(lambda: None)
        app.root.winfo_exists = lambda: 0
        gui_app.App._pump(app)
        self.assertEqual([], app._scheduled)


class InputSetupFailureTests(unittest.TestCase):
    """Отказ подготовки терминала виден в журнале, а CLI не запускается."""

    @unittest.skipUnless(os.name == "posix", "сбой UTF-8 в PTY проверяется на POSIX")
    def test_window_reports_failed_terminal_setup(self):
        try:
            import tkinter
        except ImportError as exc:  # pragma: no cover - без Tk нечего проверять
            self.skipTest(f"Tk недоступен: {exc}")
        with mock.patch.object(gui_app.PtySession, "_utf8_erase",
                               staticmethod(lambda fd: False)):
            app = _build_app("0")
            self.addCleanup(app.close)
            deadline = time.time() + 3
            while app.session is None and time.time() < deadline:
                app.root.update()
                time.sleep(0.02)
            journal = app._journal_text()
        self.assertIsNone(app.session)
        self.assertIn("CLI не запущен", journal, journal[-300:])


@unittest.skipUnless(os.name == "posix", "pty есть только в POSIX")
class PtySetupTests(unittest.TestCase):
    """Сбой подготовки терминала не запускает CLI и не оставляет дескрипторов."""

    def _spawn(self, erase):
        import pty

        opened, closed, popen = [], [], []
        real_openpty = pty.openpty

        def fake_openpty():
            pair = real_openpty()
            opened.extend(pair)
            return pair

        def fake_popen(*args, **kwargs):
            popen.append(args)
            raise AssertionError("Popen не должен вызываться")

        real_close = os.close

        def counting_close(fd):
            closed.append(fd)
            real_close(fd)

        session = gui_app.PtySession.__new__(gui_app.PtySession)
        session.argv, session.env, session.proc = ["true"], {}, None
        error = None
        with mock.patch.object(pty, "openpty", fake_openpty), \
                mock.patch.object(gui_app.PtySession, "_utf8_erase", staticmethod(erase)), \
                mock.patch.object(subprocess, "Popen", fake_popen), \
                mock.patch.object(os, "close", counting_close):
            try:
                session._spawn(80, 24)
            except BaseException as exc:  # ожидаемый отказ подготовки
                error = exc
            finally:
                for fd in opened:
                    try:
                        os.fstat(fd)
                    except OSError:
                        continue
                    real_close(fd)
        return opened, closed, popen, error

    def test_failed_utf8_setup_refuses_to_launch(self):
        opened, closed, popen, error = self._spawn(lambda fd: False)
        self.assertIsInstance(error, gui_app.InputSetupError)
        self.assertEqual([], popen)
        self.assertEqual(2, len(opened))
        self.assertEqual([1, 1], [closed.count(fd) for fd in opened])

    def test_setup_exception_does_not_leak_descriptors(self):
        def boom(fd):
            raise RuntimeError("tcsetattr упал")

        opened, closed, popen, error = self._spawn(boom)
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual([], popen)
        self.assertEqual([1, 1], [closed.count(fd) for fd in opened])

    def test_successful_setup_keeps_only_master(self):
        import pty

        opened = []
        closed = []
        real_openpty, real_close = pty.openpty, os.close

        def fake_openpty():
            pair = real_openpty()
            opened.extend(pair)
            return pair

        def counting_close(fd):
            closed.append(fd)
            real_close(fd)

        proc = types.SimpleNamespace(pid=os.getpid(), poll=lambda: 0, kill=lambda: None,
                                     wait=lambda timeout=0: 0)
        session = gui_app.PtySession.__new__(gui_app.PtySession)
        session.argv, session.env, session.proc = ["true"], {}, None
        with mock.patch.object(pty, "openpty", fake_openpty), \
                mock.patch.object(gui_app.PtySession, "_utf8_erase", staticmethod(lambda fd: True)), \
                mock.patch.object(subprocess, "Popen", lambda *a, **k: proc), \
                mock.patch.object(os, "close", counting_close):
            try:
                session._spawn(80, 24)
            finally:
                for fd in opened:
                    try:
                        os.fstat(fd)
                    except OSError:
                        continue
                    real_close(fd)
        master, slave = opened
        self.assertEqual(1, closed.count(slave))
        self.assertEqual(0, closed.count(master))
        self.assertEqual(master, session.master)
        self.assertTrue(session.alive)


class NavigationKeyTests(unittest.TestCase):
    """Стрелки и Delete не портят строку, которую читает канонический ввод."""

    def setUp(self):
        self.app = _build_app("0")
        self.addCleanup(self.app.close)

    def _stub(self, cooked):
        sent = []

        class Stub:
            master = None
            term = None
            proc = None

            def cooked_input(self):
                return cooked

            def send(self, data):
                sent.append(data)

            def terminate(self, grace=0.0, confirmed=None, menu_exit=False):
                return True

            def kill(self):
                return None

            def close(self):
                return None

        self.app.session = Stub()
        return sent

    @staticmethod
    def _key(keysym, char=""):
        return types.SimpleNamespace(keysym=keysym, state=0, char=char)

    def test_navigation_is_not_forwarded_in_cooked_mode(self):
        sent = self._stub(True)
        for keysym in ("Left", "Right", "Home", "End", "Delete", "Up", "Down"):
            self.app._on_key(self._key(keysym))
        self.assertEqual([], sent)

    def test_navigation_is_forwarded_for_raw_reader(self):
        sent = self._stub(False)
        self.app._on_key(self._key("Left"))
        self.app._on_key(self._key("Delete"))
        self.assertEqual([b"\x1b[D", b"\x1b[3~"], sent)

    def test_typing_and_backspace_unchanged(self):
        sent = self._stub(True)
        self.app._on_key(self._key("a", "a"))
        self.app._on_key(self._key("BackSpace"))
        self.app._on_key(self._key("Return"))
        self.assertEqual([b"a", b"\x7f", b"\r"], sent)

    @unittest.skipUnless(os.name == "posix", "pty есть только в POSIX")
    def test_cooked_input_detects_canonical_pty(self):
        import pty

        master, slave = pty.openpty()
        try:
            session = gui_app.PtySession.__new__(gui_app.PtySession)
            session.master = master
            session.term = None
            self.assertIs(True, session.cooked_input())
        finally:
            os.close(master)
            os.close(slave)


class InlineInputTests(unittest.TestCase):
    """Ввод идёт в журнал после приглашения: отдельного поля в окне нет."""

    def setUp(self):
        self.app = _build_app("0")
        self.addCleanup(self.app.close)

    def test_source_has_no_entry_widget(self):
        source = (Path(GUI) / "app.py").read_text(encoding="utf-8")
        self.assertNotIn("tk.Entry", source)
        self.assertNotIn("self.entry", source)

    def test_keys_are_forwarded_to_child(self):
        app = gui_app.App.__new__(gui_app.App)
        sent = []
        app.session = types.SimpleNamespace(send=sent.append)
        app.offset = 2
        event = types.SimpleNamespace(keysym="1", char="1", state=0)
        self.assertEqual("break", gui_app.App._on_key(app, event))
        self.assertEqual([b"1"], sent)
        self.assertEqual(0, app.offset)
        gui_app.App._on_key(app, types.SimpleNamespace(keysym="BackSpace", char="\x08", state=0))
        self.assertEqual([b"1", b"\x7f"], sent)
        gui_app.App._on_key(app, types.SimpleNamespace(keysym="Return", char="\r", state=0))
        self.assertEqual([b"1", b"\x7f", b"\r"], sent)

    def test_play_types_characters_then_enter(self):
        app = gui_app.App.__new__(gui_app.App)
        sent = []
        app.session = types.SimpleNamespace(send=sent.append)
        app.offset = 3
        gui_app.App.play(app, "10")
        self.assertEqual([b"1", b"0", b"\r"], sent)
        self.assertEqual(0, app.offset)

    def test_script_tokens_expand_to_bytes(self):
        self.assertEqual([b"\x7f", b"\r", b"^", "Ш".encode("utf-8")],
                         gui_app.script_bytes("^H^M^^Ш"))
        self.assertEqual([b"1"], gui_app.script_bytes("1"))

    def test_play_sends_backspaces_without_enter(self):
        app = gui_app.App.__new__(gui_app.App)
        sent = []
        app.session = types.SimpleNamespace(send=sent.append)
        app.offset = 4
        gui_app.App.play(app, "!a^H^H")
        self.assertEqual([b"a", b"\x7f", b"\x7f"], sent)
        self.assertEqual(0, app.offset)

    def test_play_encodes_the_owner_cyrillic_sequence(self):
        app = gui_app.App.__new__(gui_app.App)
        sent = []
        app.session = types.SimpleNamespace(send=sent.append)
        gui_app.App.play(app, "!ШТЫЕФДД")
        self.assertEqual([ch.encode("utf-8") for ch in "ШТЫЕФДД"], sent)
        self.assertEqual(7, len(sent))

    def test_play_interrupts_on_control_c(self):
        app = gui_app.App.__new__(gui_app.App)
        app.session = types.SimpleNamespace(send=lambda *_: None)
        app.offset = 5
        calls = []
        app.session.interrupt = lambda: calls.append("interrupt")
        gui_app.App.play(app, "^C")
        self.assertEqual(["interrupt"], calls)

    def test_caret_sits_after_prompt(self):
        app = self.app
        app.text.configure(state="normal")
        app.text.insert("1.0", ("." * 40 + "\n") * 10)
        app.text.configure(state="disabled")
        app.offset = 0
        app.screen.cy, app.screen.cx = 4, 17
        app.screen.cursor_visible = True
        app._place_caret()
        self.assertEqual("5.17", app.text.index("insert"))
        self.assertGreaterEqual(int(app.text.cget("insertwidth")), 1)
        app.screen.cursor_visible = False
        app.text.mark_set("insert", "1.0")
        app._place_caret()
        self.assertEqual("1.0", app.text.index("insert"), "скрытый курсор CLI не перехватывается")

    def test_caret_restores_focus_only_for_active_window(self):
        """Новое приглашение возвращает фокус журналу, но не ворует его."""
        app = self.app
        calls = []
        with mock.patch.object(app.text, "focus_get", return_value=app.text), \
             mock.patch.object(app.root, "focus_displayof", return_value=None), \
             mock.patch.object(app.text, "focus_set", side_effect=lambda: calls.append("set")):
            app._restore_focus()
        self.assertEqual([], calls, "фокус уже в журнале")
        with mock.patch.object(app.text, "focus_get", return_value=None), \
             mock.patch.object(app.root, "focus_displayof", return_value=None), \
             mock.patch.object(app.text, "focus_set", side_effect=lambda: calls.append("set")):
            app._restore_focus()
        self.assertEqual([], calls, "неактивное окно фокус не забирает")
        with mock.patch.object(app.text, "focus_get", return_value=None), \
             mock.patch.object(app.root, "focus_displayof", return_value=".somewidget"), \
             mock.patch.object(app.text, "focus_set", side_effect=lambda: calls.append("set")):
            app._restore_focus()
        self.assertEqual(["set"], calls, "активное окно возвращает фокус журналу")

    def test_caret_index_follows_combining_and_wide_cells(self):
        """Столбец терминала → индекс Text: широкие и объединяемые символы."""
        app = self.app
        screen = app.screen
        screen.cx, screen.cy = 1, 2
        screen.cursor_visible = True
        screen.grid[screen.cy] = [Cell("e\u0301"), Cell("a")]
        app.offset = 0
        app.text.configure(state="normal")
        app.text.insert("1.0", ("." * 40 + "\n") * 10)
        app.text.configure(state="disabled")
        app._place_caret()
        self.assertEqual("3.2", app.text.index("insert"),
                         "акцент объединён с e и не занимает столбец")

        wide_row = [Cell("漢"), Cell(" ")]
        wide_row[1].cont = True
        wide_row.append(Cell("b"))
        screen.grid[screen.cy] = wide_row
        screen.cx = 3
        app._place_caret()
        self.assertEqual("3.2", app.text.index("insert"),
                         "продолжение широкого символа не считается отдельным символом")

    def test_focus_is_requested_for_console(self):
        """Фокус запрашивается у журнала при сборке окна, а не у поля ввода."""
        source = (Path(GUI) / "app.py").read_text(encoding="utf-8")
        build = source.split("def _build", 1)[1].split("def _start_when_ready", 1)[0]
        self.assertIn("self.text.focus_set()", build)
        self.assertNotIn("entry.focus_set", build)
        self.assertEqual(str(self.app.text.cget("takefocus")), "1")

    def test_theme_snapshot_covers_all_widgets(self):
        app = self.app
        for theme in ("dark", "light"):
            app.theme_name = theme
            app.pal = gui_app.DARK if theme == "dark" else gui_app.LIGHT
            app._apply_theme()
            # update_idletasks() здесь не нужен: цвета читаются из cget сразу,
            # а в Tk 9.0.4 на macOS обновление событий после уничтожения
            # предыдущего корня падает в showRootWindow (проверено faulthandler).
            snapshot = gui_app.theme_snapshot(app)
            self.assertEqual(app.pal["console"], snapshot["widgets"]["text_bg"])
            self.assertEqual(theme, snapshot["theme"])
            for key in ("text", "dim", "hint"):
                self.assertGreaterEqual(snapshot["contrast"][key], 4.5, (theme, key))
            self.assertGreaterEqual(snapshot["contrast"]["scroll_thumb"], 3.0, theme)
            self.assertEqual(snapshot["widgets"]["footer_bg"], app.pal["console"])
            self.assertEqual(snapshot["widgets"]["scroll_thumb_bg"], app.pal["dim"])


class ThemeReportPalettesTests(unittest.TestCase):
    """Отчёт палитр: принудительная тема не откатывается слежением за системой.

    На X11 Tk присылает <<ThemeChanged>> уже на первом update_idletasks, поэтому
    без паузы вторая палитра в `--theme-report` не появлялась.
    """

    def setUp(self):
        self.app = _build_app("0", persist=False)
        self.addCleanup(self.app.close)

    def test_forced_dark_palette_survives_idle_processing(self):
        app = self.app
        app._theme_watch_paused = True
        app.theme_name = "dark"
        app.pal = gui_app.DARK
        app._apply_theme()
        app.root.update_idletasks()
        snapshot = gui_app.theme_snapshot(app)
        self.assertEqual("dark", snapshot["theme"])
        self.assertEqual(gui_app.DARK["console"], app.text.cget("background"))


class LinkCursorPortabilityTests(unittest.TestCase):
    """Курсор ссылки задан переносимым именем: `pointinghand` есть только в macOS.

    Окно строится целиком: с macOS-именем конструктор падает на X11, поэтому
    тест обязан падать именно на сборке настоящего App, а не на строке исходника.
    """

    def setUp(self):
        self.app = _build_app("0", persist=False)
        self.addCleanup(self.app.close)
        self.app.root.update_idletasks()

    def test_link_cursor_is_portable(self):
        self.assertEqual("hand2", self.app.link.cget("cursor"))

    def test_hover_changes_colour_not_cursor(self):
        link = self.app.link
        resting = link.cget("fg")
        self.app._hover_enter()
        self.assertEqual(self.app.pal["text"], link.cget("fg"))
        self.assertEqual("hand2", link.cget("cursor"))
        self.app._hover_leave()
        self.assertEqual(resting, link.cget("fg"))
        self.assertEqual("hand2", link.cget("cursor"))


if __name__ == "__main__":
    unittest.main()
