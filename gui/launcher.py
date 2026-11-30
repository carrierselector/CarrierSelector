"""Точка входа CarrierSelector: графическое окно и режим классического CLI.

Один и тот же файл используется и как GUI, и как дочерний CLI-процесс:

    python launcher.py            # окно
    python launcher.py --cs-cli   # классическое меню (запускается окном в PTY)
    python launcher.py --cli      # то же самое, если запускают из терминала

Состояние критической операции ядро не сообщает текстом в консоль: дочерний
процесс пишет его в файл (CS_STATE_FILE), который читает окно. Функции ядра
не изменяются — оборачиваются только две корутины записи на iPhone.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, ".."))
STATE_ENV = "CS_STATE_FILE"
TOKEN_ENV = "CS_STATE_TOKEN"

CRITICAL_OPS = {
    "execute_plan": "install",
    "execute_reset": "reset",
}


class StateChannelError(RuntimeError):
    """Канал состояния недоступен: операцию с iPhone начинать нельзя."""


# После запроса на закрытие новая операция с iPhone уже не начинается:
# окно успевает получить подтверждение, а не убивает процесс в момент записи.
_shutdown_requested = False


def _request_shutdown(signum, frame):  # noqa: ARG001 - нужен обработчик сигнала
    global _shutdown_requested
    _shutdown_requested = True
    raise KeyboardInterrupt


_state_rev = 0
_prompt_gen = 0
_consumed_gen = 0
_critical_owner: str | None = None
MENU_PROMPT = "Выберите действие:"
PAUSE_PROMPT = "Нажмите Enter, чтобы вернуться в меню..."


def _prompt_kind(prompt: str) -> str | None:
    """Вид приглашения строго по двум известным. Остальные — неизвестны.

    Неизвестное приглашение публикуется без ready: окно не получает права
    ни на выход, ни на следующий шаг сценария.
    """
    text = " ".join((prompt or "").split())
    if text == MENU_PROMPT:
        return "menu"
    if text == PAUSE_PROMPT:
        return "pause"
    return None


def _write_state(name: str | None, *, required: bool = False,
                 stopped: bool = False) -> None:
    """Публикует состояние операции и делает name её владельцем."""
    global _critical_owner
    _critical_owner = name
    _publish(required=required, stopped=stopped)


def _publish(*, required: bool = False, stopped: bool = False,
             ready=..., phase: str | None = None) -> None:
    """Пишет состояние операции. required=True — при неудаче запрещает операцию.

    stopped=True — подтверждение окну: меню завершилось, новых операций не будет.
    ready — приглашение, на котором CLI ждёт ввод. Каждая запись увеличивает
    счётчик rev, поэтому окно может отличить новое ожидание от прежнего.
    """
    if required and _shutdown_requested:
        raise StateChannelError("окно запросило закрытие: новая операция запрещена")
    path = os.environ.get(STATE_ENV)
    if not path:
        if required:
            raise StateChannelError("канал состояния не задан")
        return
    global _state_rev
    _state_rev += 1
    payload = {"critical": _critical_owner, "pid": os.getpid(),
               "token": os.environ.get(TOKEN_ENV, ""), "rev": _state_rev,
               "gen": _prompt_gen, "consumed": _consumed_gen}
    if stopped:
        payload["stopped"] = True
    if phase:
        payload["phase"] = phase
    if ready is not ...:
        if ready:
            payload["ready"] = ready
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        if required:
            raise StateChannelError(f"не удалось сообщить состояние: {exc}") from exc


def _guard_input() -> None:
    """После запроса на закрытие ожидание Enter не должно держать процесс живым."""
    import builtins

    original = builtins.input

    def guarded(prompt=""):
        global _prompt_gen, _consumed_gen
        if _shutdown_requested:
            raise EOFError
        # Поколение приглашения и отметка о приёме строки: окно отличает
        # новое ожидание от прежнего и видит, что именно эта строка принята.
        _prompt_gen += 1
        gen = _prompt_gen
        try:
            _publish(ready=_prompt_kind(prompt), phase="ready")
        except StateChannelError:
            pass
        try:
            return original(prompt)
        finally:
            _consumed_gen = gen
            try:
                _publish(phase="consumed")
            except StateChannelError:
                pass

    builtins.input = guarded


def _hook_critical(core) -> None:
    """Оборачивает корутины записи, не меняя код ядра.

    Автономный CLI (терминал, `--cs-cli` без окна) канала не имеет и должен
    работать как обычное ядро; обёртки ставятся только при заданном канале,
    но тогда публикация состояния обязательна.
    """
    import functools

    if not os.environ.get(STATE_ENV):
        if os.environ.get("CS_GUI"):
            # Окно явно пометило процесс своим, но канал не настроен: работать нельзя.
            raise StateChannelError("канал состояния не задан для GUI-режима")
        return

    for func_name, label in CRITICAL_OPS.items():
        original = getattr(core, func_name, None)
        if original is None:
            continue

        @functools.wraps(original)
        async def wrapper(*args, __label=label, __original=original, **kwargs):
            # Запись состояния обязательна: без неё окно не узнает об операции.
            _write_state(__label, required=True)
            try:
                return await __original(*args, **kwargs)
            finally:
                _write_state(None)

        setattr(core, func_name, wrapper)


def run_cli(argv: list[str]) -> int:
    if not getattr(sys, "frozen", False):
        root = REPO if os.path.isdir(REPO) else HERE
        if root not in sys.path:
            sys.path.insert(0, root)
    import carrier_app as core

    _guard_input()
    if threading.current_thread() is threading.main_thread():
        # Мягкое завершение вместо мгновенного SIGKILL: ядро успевает показать
        # «операция прервана» и сохранить свои отметки о незавершённой записи.
        if os.name == "posix":
            signal.signal(signal.SIGTERM, _request_shutdown)
        else:
            # В ConPTY окно присылает Ctrl+C: это тоже запрос на закрытие,
            # иначе ожидание Enter удержало бы процесс после прерывания.
            signal.signal(signal.SIGINT, _request_shutdown)
    _hook_critical(core)
    # Журналы пишутся рядом с программой (на macOS — рядом с CarrierSelector.app,
    # но не внутрь подписанного бандла); это решает сам `carrier_app.log_dir`
    # и сам переходит в системный каталог, если каталог программы недоступен.
    try:
        return core.run_menu()
    except KeyboardInterrupt:
        print("\nОперация прервана пользователем.", file=sys.stderr)
        return 130
    finally:
        # Подтверждение окну: меню больше не примет ни одной операции.
        try:
            _write_state(None, stopped=True)
        except StateChannelError:
            pass


def bootstrap() -> int:
    """Настройка управляющего терминала без preexec_fn.

    Запускается первым процессом в PTY: создаёт новую сессию, назначает
    управляющий терминал и переходит в обычный режим CLI.
    """
    if os.name == "nt":
        return run_cli([])
    import fcntl
    import termios

    try:
        os.setsid()
    except OSError as exc:
        print(f"CarrierSelector: не удалось создать сессию: {exc}", file=sys.stderr)
        return 3
    try:
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    except OSError as exc:
        print(f"CarrierSelector: нет управляющего терминала: {exc}", file=sys.stderr)
        return 3
    argv = [sys.executable if getattr(sys, "frozen", False) else sys.executable]
    args = argv + (["--cs-cli"] if getattr(sys, "frozen", False)
                   else [os.path.abspath(__file__), "--cs-cli"])
    try:
        os.execv(argv[0], args)
    except OSError as exc:
        print(f"CarrierSelector: не удалось запустить CLI: {exc}", file=sys.stderr)
        return 3
    return 0


def _utf8_pipes() -> None:
    """Перенаправленный вывод — в UTF-8: кодировка локали не содержит кириллицу."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def main(argv=None) -> int:
    _utf8_pipes()
    args = list(sys.argv[1:] if argv is None else argv)
    if "--bootstrap" in args:
        return bootstrap()
    if "--cs-cli" in args or "--cli" in args:
        rest = [a for a in args if a not in ("--cs-cli", "--cli")]
        sys.argv = [sys.argv[0], *rest]
        return run_cli(rest)

    from app import main as gui_main

    return gui_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
