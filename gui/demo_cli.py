"""Демонстрационное консольное ядро для прототипа окна CarrierSelector.

Повторяет внешний вид настоящего меню (Rich), но не обращается к iPhone.
Запускается как дочерний процесс внутри PTY прототипа окна.
"""

from __future__ import annotations

import os
import shutil
import sys
import time

from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn
from rich.prompt import Prompt
from rich.table import Table
from rich.text import Text

console = Console(highlight=False, soft_wrap=True)

ACCENT = "bright_blue"
OK = "green"
WARN = "yellow"
BAD = "red"


def banner() -> None:
    console.print()
    if os.environ.get("CS_GUI"):
        console.print(Text("  Демонстрационный режим · запись на iPhone отключена", style="dim"))
    else:
        console.print(
            Text("  Консоль CarrierSelector — демонстрационный режим", style=f"bold {ACCENT}")
        )
        console.print(
            Text("  Запись на iPhone отключена. Проверяется только работа интерфейса.", style="dim")
        )
    console.print()


def menu() -> None:
    table = Table(show_header=False, box=None, padding=(0, 1))
    table.add_column(justify="right", style=ACCENT, width=3)
    table.add_column(style="bold white")
    table.add_column(style="dim")
    rows = [
        ("1", "Обзор подключения", "обнаружение iPhone и чтение профиля"),
        ("2", "Подбор совместимых профилей", "каталог, модем, плата"),
        ("3", "Показать прогресс операции", "демонстрация шкалы и отмены"),
        ("4", "Проверка подписи пакета", "криптографическая проверка"),
        ("5", "Поток вывода", "проверка нагрузки на интерфейс"),
        ("9", "Выход", "закрыть демонстрацию"),
    ]
    for num, title, hint in rows:
        table.add_row(num, title, hint)
    console.print(table)
    console.print()


def show_progress() -> None:
    total = 40
    with Progress(
        TextColumn("[bold blue]{task.description}"),
        BarColumn(complete_style="blue", finished_style="green"),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TimeElapsedColumn(),
        console=console,
        transient=False,
    ) as progress:
        task = progress.add_task("Установка Vodafone_tr 73.0", total=total)
        for step in range(total):
            time.sleep(0.06)
            progress.update(task, advance=1)
    console.print(Text("  Готово: профиль установлен (демонстрация).", style=OK))
    console.print()


def overview() -> None:
    console.print(Text("  Поиск iPhone…", style="dim"))
    time.sleep(0.6)
    console.print(
        Text("  iPhone 15 Pro · iOS 27.2.1 (24B156) · USB", style="bold white")
    )
    console.print(
        Text("  Профиль: Vodafone_tr 73.0", style="white"), Text("   [OK]", style=OK),
    )
    console.print()


def catalogue() -> None:
    console.print(Text("  Чтение каталога профилей…", style="dim"))
    time.sleep(0.4)
    console.print(Text("  Найдено 683 совместимых пакета для D83", style="white"))
    console.print()


def flood() -> None:
    for i in range(120):
        console.print(
            Text.assemble(
                ("  строка ", "dim"),
                (f"{i:03d}", "bold blue"),
                ("  CarrierSelector вывод под нагрузкой ", "white"),
                ("✓", "green"),
            )
        )


def signature() -> None:
    console.print(Text("  Проверка подписи Apple…", style="dim"))
    time.sleep(0.5)
    console.print(Text("  Подпись действительна", style=OK))
    console.print()


ACTIONS = {
    "1": overview,
    "2": catalogue,
    "3": show_progress,
    "4": signature,
    "5": flood,
}


def main() -> int:
    if os.environ.get("CS_RSS"):
        import resource

        console.print(
            Text(
                f"child rss {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1048576:.1f} MB",
                style="dim",
            )
        )
    size = shutil.get_terminal_size(fallback=(100, 30))
    if os.environ.get("CS_DEBUG"):
        console.print(
            Text(
                f"terminal {size.columns}x{size.lines} · python {sys.version.split()[0]} · pty {os.isatty(0)}",
                style="dim",
            )
        )
    banner()
    menu()
    while True:
        try:
            choice = Prompt.ask(
                Text("  Выберите пункт", style=f"bold {ACCENT}"),
                default="0",
                console=console,
                show_default=False,
            )
        except (EOFError, KeyboardInterrupt):
            console.print()
            console.print(Text("  Выход.", style="dim"))
            return 0
        choice = choice.strip()
        if choice in ("9", "q", "exit", "выход"):
            console.print(Text("  Выход.", style="dim"))
            return 0
        action = ACTIONS.get(choice)
        console.print()
        if action is None:
            console.print(Text(f"  Неизвестный пункт: {choice}", style=WARN))
            console.print()
            continue
        try:
            action()
        except KeyboardInterrupt:
            console.print()
            console.print(Text("  Операция отменена (Ctrl+C).", style=WARN))
            console.print()
        menu()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
