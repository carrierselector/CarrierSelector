#!/usr/bin/env python3
"""Приёмочная проверка готового ZIP-дистрибутива CarrierSelector.

Работает только с распакованным пользовательским архивом, не с исходниками.
Ничего не пишет в телефон, не требует сети и не устанавливает пакеты.

  python accept_zip.py CarrierSelector-v6.5.2-macOS-Apple-Silicon.zip
  python accept_zip.py <архив> --expect full --manifest catalog-manifest.json --json report.json

Приложение обязано нести полный каталог операторских пакетов (69 544 файла,
57 версий): вариантов сборки без каталога нет, неполный каталог — отказ.
Код возврата: 0 — все обязательные проверки прошли, 1 — есть ошибки.
Каждая проверка печатает PASS/FAIL/SKIP и причину.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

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
FULL_CATALOG_FILES = 69544
FULL_CATALOG_ROOTS = 57
FULL_CATALOG_BUNDLES = 11239

results: list[dict[str, object]] = []


def check(name: str, ok: bool | None, detail: str) -> None:
    status = "SKIP" if ok is None else ("PASS" if ok else "FAIL")
    results.append({"check": name, "status": status, "detail": detail})
    print(f"{status:4} {name}: {detail}", flush=True)


def tail(proc: subprocess.CompletedProcess, limit: int = 800) -> str:
    """Хвост потоков процесса: причина отказа должна быть видна в отчёте.

    Потоки печатаются раздельно: склеенный вывод обрезал трассировку ровно
    там, где начиналась причина.
    """
    def text_of(stream) -> str:
        if isinstance(stream, bytes):
            stream = stream.decode("utf-8", "replace")
        return (stream or "").strip()

    parts = []
    for name, stream in (("stdout", proc.stdout), ("stderr", proc.stderr)):
        value = text_of(stream)
        if value:
            parts.append(f"{name}: {value[-limit:]}".replace("\n", " | "))
    return "; ".join(parts) if parts else "вывод пуст"


def aggregate(rows: list[dict]) -> int:
    """Код возврата приёмки: любой FAIL обязательной проверки — отказ."""
    return 1 if any(row["status"] == "FAIL" for row in rows) else 0


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Запуск с таймаутом; текстовый режим всегда декодирует UTF-8.

    Локаль Windows не содержит кириллицы: вывод программы, читаемый как
    cp1252, превращался в мусор и проверки меню ложно падали.
    """
    if kwargs.get("text") or kwargs.get("universal_newlines"):
        kwargs.setdefault("encoding", "utf-8")
        kwargs.setdefault("errors", "replace")
    return subprocess.run(cmd, capture_output=True, timeout=kwargs.pop("timeout", 300), **kwargs)


def extract(archive: Path, dest: Path) -> None:
    system = platform.system()
    if system == "Darwin":
        run(["ditto", "-x", "-k", str(archive), str(dest)])
    elif system == "Windows":
        # Expand-Archive на 70 000 файлов не укладывается в таймаут, поэтому
        # распаковка идёт стандартной библиотекой; права из ZIP выставляются
        # вручную — на Windows значим только бит запуска.
        with zipfile.ZipFile(archive) as bundle:
            for info in bundle.infolist():
                target = bundle.extract(info, dest)
                mode = (info.external_attr >> 16) & 0o777
                if info.is_dir():
                    continue
                if mode & 0o111:
                    os.chmod(target, 0o755)
    else:
        run(["unzip", "-q", str(archive), "-d", str(dest)])


def find_app(root: Path) -> Path | None:
    apps = sorted(p for p in root.rglob("*.app") if p.is_dir() and p.parent != root / "__MACOSX")
    return apps[0] if apps else None


def find_binary(root: Path) -> Path | None:
    app = find_app(root)
    if app:
        candidate = app / "Contents" / "MacOS" / "CarrierSelector"
        return candidate if candidate.is_file() else None
    for name in ("CarrierSelector-cli.exe", "CarrierSelector.exe", "CarrierSelector", "CarrierSelector-cli"):
        for path in root.rglob(name):
            if path.is_file() and "__MACOSX" not in path.parts:
                return path
    return None


def verify_sums(root: Path) -> None:
    """Контрольные суммы должны покрывать весь состав поставки.

    Манифест, в котором перечислена только часть файлов, проходит любую
    построчную сверку, поэтому набор записей сравнивается с фактическим
    составом каталога: пропуск, лишняя запись, дубль, абсолютный путь или
    выход за пределы каталога — отказ.
    """
    sums = next((p for p in root.rglob("SHA256.txt")
                 if "__MACOSX" not in p.parts and not p.name.startswith("._")), None)
    if sums is None:
        # SHA256.txt — часть обязательного состава пользовательского архива.
        check("контрольные суммы", False, "в архиве нет SHA256.txt")
        return
    base = sums.parent
    problems: list[str] = []
    listed: dict[str, str] = {}
    for line in sums.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, _, name = line.partition("  ")
        if not name:
            problems.append(f"строка без имени: {line[:40]}")
            continue
        if name.startswith(("/", "\\")) or ".." in Path(name).parts:
            problems.append(f"путь вне каталога: {name}")
            continue
        if name in listed:
            problems.append(f"дубль записи: {name}")
            continue
        listed[name] = digest

    present: set[str] = set()
    root_resolved = base.resolve()
    for path in base.rglob("*"):
        relative = path.relative_to(base).as_posix()
        parts = Path(relative).parts
        # Исключения выровнены с генератором: он отбрасывает SHA256.txt по
        # имени, а не только корневой файл.
        if "__MACOSX" in parts or path.name.startswith("._") or path.name == "SHA256.txt":
            continue
        if path.is_symlink():
            if not path.exists():
                problems.append(f"битая ссылка: {relative}")
                continue
            # Ссылка вне каталога поставки подменяет файл чужим содержимым:
            # хеш совпадёт, а в архиве окажется не то, что проверяли.
            try:
                path.resolve().relative_to(root_resolved)
            except (ValueError, OSError):
                problems.append(f"ссылка вне каталога: {relative}")
                continue
        if path.is_file():
            present.add(relative)

    absent = sorted(present - set(listed))
    missing = sorted(set(listed) - present)
    if absent:
        problems.append(f"нет в списке файлов: {len(absent)} ({absent[:2]})")
    if missing:
        problems.append(f"нет в каталоге: {len(missing)} ({missing[:2]})")

    bad = []
    for name, digest in listed.items():
        target = base / name
        if not target.is_file():
            continue
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            bad.append(name)
    check("контрольные суммы", not problems and not bad,
          f"файлов в каталоге {len(present)}, проверено {len(listed)}, "
          f"расхождений {len(bad)}" + (f"; {problems[:2]}" if problems else ""))


def release_entry(root: Path, binary: Path) -> str:
    """Элемент поставки, внутри которого лежит исполняемый файл.

    Для macOS это `CarrierSelector.app`, для Linux — сам бинарник, для Windows —
    папка onedir `CarrierSelector` с двумя exe. Имя берётся из пути, а не из
    выбранного бинарника: `find_binary` вправе предпочесть `-cli.exe`.
    """
    root = root.resolve()
    try:
        relative = binary.resolve().relative_to(root)
    except (ValueError, OSError):
        return binary.name
    if len(relative.parts) < 2:
        return binary.name
    return relative.parts[1]


def layout_problems(root: Path, app_entry: str, binary: Path | None = None) -> list[str]:
    """Пользовательский архив: одна папка, внутри приложение, README.txt, SHA256.txt.

    Проверяется точный состав, а не только отсутствие старых документов:
    лишний файл или каталог в поставку не входит.
    """
    problems = []
    tops = [p for p in root.iterdir() if p.name not in ("__MACOSX", ".DS_Store")]
    if len(tops) != 1:
        return [f"в корне архива элементов {len(tops)}, ожидался один каталог"]
    wrapper = tops[0]
    if not wrapper.is_dir():
        return [f"в корне архива файл {wrapper.name}, ожидался каталог"]
    children = sorted(p.name for p in wrapper.iterdir()
                      if p.name not in ("__MACOSX", ".DS_Store"))
    expected = sorted([app_entry, "README.txt", "SHA256.txt"])
    if children != expected:
        extra = [name for name in children if name not in expected]
        missing = [name for name in expected if name not in children]
        problems.append(f"состав {children}, ожидался {expected}")
        if extra:
            problems.append(f"лишние элементы: {extra}")
        if missing:
            problems.append(f"нет обязательных: {missing}")
    readmes = [p for p in root.rglob("README.txt") if "__MACOSX" not in p.parts]
    if len(readmes) > 1:
        problems.append(f"README.txt найден {len(readmes)} раз")
    sums = wrapper / "SHA256.txt"
    if sums.is_file() and not sums.read_text(encoding="utf-8").strip():
        problems.append("SHA256.txt пуст")
    if binary is not None:
        try:
            binary.resolve().relative_to((wrapper / app_entry).resolve())
        except (ValueError, OSError):
            problems.append(f"исполняемый файл {binary.name} вне {app_entry}")
    return problems


def check_release_layout(root: Path, app_entry: str, binary: Path | None = None) -> None:
    problems = layout_problems(root, app_entry, binary)
    check("состав архива", not problems, "приложение, README.txt, SHA256.txt" if not problems
          else "; ".join(problems)[:200])


def licenses_report(root: Path) -> None:
    """Правовые тексты сторонних компонентов обязаны быть в поставке.

    Проверяется присутствие и целостность файла: он не пустой, разделов
    столько же, сколько заявлено в шапке, и он называет нативные компоненты,
    которые действительно лежат в приложении (Pillow, psutil, qh3). Полный
    перечень сверяет `packaging/notices.py` при сборке. Инвентарь сборки
    (`BUILD-INVENTORY.txt`) обязателен: по нему видно чистый Python из PYZ, а без
    него уведомления могли бы остаться полными при утраченном компоненте.
    """
    files = [p for p in root.rglob("THIRD_PARTY_NOTICES.txt") if "__MACOSX" not in p.parts]
    if not files:
        check("уведомления сторонних компонентов", False,
              "в приложении нет THIRD_PARTY_NOTICES.txt")
        return
    text = files[0].read_text(encoding="utf-8", errors="replace")
    sections = text.count("=" * 78) // 2
    declared = re.search(r"Компонентов с уведомлением: (\d+)", text)
    problems = []
    if len(text) < 5000:
        problems.append(f"файл короткий: {len(text)} символов")
    if sections < 5:
        problems.append(f"разделов {sections}")
    if not declared:
        problems.append("нет строки с числом компонентов")
    elif int(declared.group(1)) != sections:
        problems.append(f"заявлено {declared.group(1)}, разделов {sections}")
    lowered = text.casefold()
    absent = [name for name in ("pillow", "psutil", "qh3") if name not in lowered]
    if absent:
        problems.append(f"нет уведомлений: {absent}")
    inventories = [p for p in root.rglob("BUILD-INVENTORY.txt") if "__MACOSX" not in p.parts]
    if not inventories:
        problems.append("нет BUILD-INVENTORY.txt: полноту уведомлений не проверить")
    else:
        lines = inventories[0].read_text(encoding="utf-8", errors="replace").splitlines()
        if not lines or not lines[0].startswith("# CarrierSelector BUILD-INVENTORY"):
            problems.append("BUILD-INVENTORY.txt без ожидаемого заголовка")
        rows = [line.split(" ") for line in lines[1:] if line.strip()]
        if any(len(parts) != 4 or parts[0] != "module" for parts in rows):
            problems.append("BUILD-INVENTORY.txt не разобран")
        dists = {parts[2] for parts in rows if len(parts) == 4 and parts[2] not in ("", "-")}
        if not dists:
            problems.append("в BUILD-INVENTORY.txt нет сторонних дистрибутивов")
        elif declared and len(dists) != int(declared.group(1)):
            problems.append(f"в инвентаре {len(dists)} дистрибутивов, "
                            f"в уведомлениях заявлено {declared.group(1)}")
    check("уведомления сторонних компонентов", not problems,
          f"{sections} компонентов, {len(text)} символов" if not problems
          else "; ".join(problems)[:200])


def catalog_report(root: Path, manifest: Path | None, expect: str) -> None:
    catalogs = [p for p in root.rglob("embedded_catalog") if "__MACOSX" not in p.parts]
    if not catalogs:
        # Каталог обязателен в каждом пользовательском приложении: отсутствие —
        # отказ, а не пропуск проверки.
        check("каталог профилей", False, "в дистрибутиве нет embedded_catalog")
        return
    tree = catalogs[0]
    files = [p for p in tree.rglob("*") if p.is_file()]
    roots = [p for p in tree.iterdir() if p.is_dir()]
    bundles = [p for p in tree.rglob("*.bundle") if p.is_dir()]
    detail = (f"{len(files)} файлов, {len(roots)} версий, {len(bundles)} бандлов "
              f"(ожидалось {FULL_CATALOG_FILES}/{FULL_CATALOG_ROOTS}/{FULL_CATALOG_BUNDLES})")
    ok = (len(files) == FULL_CATALOG_FILES and len(roots) == FULL_CATALOG_ROOTS
          and len(bundles) == FULL_CATALOG_BUNDLES)
    check("каталог профилей", ok, detail)
    if manifest:
        verify_manifest(tree, manifest, expect, len(files))


def verify_manifest(tree: Path, manifest: Path, expect: str = "auto", catalog_files: int = 0) -> None:
    """Каждый файл каталога в архиве должен совпасть с манифестом.

    Манифест описывает полный каталог, и он же задаёт обязательный состав:
    каждый файл манифеста должен присутствовать в архиве и совпасть по хэшу.
    """
    data = json.loads(manifest.read_text(encoding="utf-8"))
    files = data.get("files", data)
    present = {
        path.relative_to(tree).as_posix(): path
        for path in tree.rglob("*")
        if path.is_file()
    }
    bad = []
    for name, path in present.items():
        meta = files.get(name)
        if meta is None:
            continue
        digest = meta["sha256"] if isinstance(meta, dict) else meta
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            bad.append(name)
    unknown = [name for name in present if name not in files]
    required = tuple(files)
    absent = [name for name in required if name not in present]
    unlisted = [name for name in required if name not in files]
    problems = []
    if bad:
        problems.append(f"расхождений {len(bad)}")
    if unknown:
        problems.append(f"нет в манифесте {len(unknown)}")
    if absent:
        problems.append(f"отсутствует {len(absent)} (обязательных {len(required)})")
    if unlisted:
        problems.append(f"обязательных без записи в манифесте {len(unlisted)}")
    check("сверка с манифестом", not problems,
          f"в каталоге {catalog_files} файлов, " + (", ".join(problems) if problems else "все совпали"))


def run_cli(binary: Path, workdir: Path) -> None:
    """Меню классического CLI печатается целиком и отвечает на ввод.

    Справка (пункт 6) не обращается к телефону, поэтому код возврата здесь
    стабилен. Пункт 4 без подключённого iPhone — штатная ошибка устройства:
    ядро возвращает её как результат последней операции (код 2), и это не
    повод считать транспорт ввода сломанным.
    """
    env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor", PYTHONUNBUFFERED="1",
               PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    env.pop("PYTHONPATH", None)
    env["CS_CONFIG_DIR"] = str(workdir / "cfg")
    try:
        proc = run([str(binary), "--cs-cli"], input=b"6\n0\n", env=env, cwd=str(workdir))
    except Exception as exc:  # noqa: BLE001 - отчёт должен пережить любой сбой запуска
        check("классический CLI и меню", False, f"запуск не удался: {exc}")
        return
    text = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    missing = [line for line in MENU if line not in text]
    trace = "Traceback" in text
    helped = "Путь на iPhone:" in text
    ok = proc.returncode == 0 and not missing and not trace and helped
    detail = (f"код {proc.returncode}, нет строк меню: {len(missing)}, "
              f"справка APN: {helped}, traceback: {trace}; вывод: {tail(proc)}")
    if missing:
        detail += f"; пример: {missing[0][:60]}"
    check("классический CLI и меню", ok, detail)

    try:
        proc4 = run([str(binary), "--cs-cli"], input=b"4\n\n0\n", env=env, cwd=str(workdir))
    except Exception as exc:  # noqa: BLE001
        check("интерактивный ввод (пункт 4)", False, f"запуск не удался: {exc}")
        return
    text4 = (proc4.stdout + proc4.stderr).decode("utf-8", "replace")
    answered = any(word in text4.lower() for word in ("iphone", "не найден", "не подключ", "sim", "линия"))
    trace4 = "Traceback" in text4
    check("интерактивный ввод (пункт 4)",
          answered and not trace4 and proc4.returncode in (0, 2),
          f"код {proc4.returncode}, ответ на ввод: {answered}, traceback: {trace4}; "
          f"вывод: {tail(proc4)}")


def script_completion_problems(payload) -> list[str]:
    """Чем отчёт диагностического сценария не доказывает его завершение.

    Пустой список — сценарий дошёл до конца: очередь шагов пуста, право не
    отозвано, окно закрыто по подтверждённому сценарию. Проверка отдельная,
    чтобы один и тот же набор полей требовали все сценарные проверки, а не
    только счётчики поведения.
    """
    if not isinstance(payload, dict):
        return ["нет отчёта замеров"]
    problems = []
    steps_left = payload.get("steps_left")
    if steps_left != 0:
        problems.append(f"шагов осталось {steps_left!r}")
    if payload.get("script_revoked") is not False:
        problems.append(f"право отозвано: {payload.get('script_revoked')!r}")
    if payload.get("finish_reason") != "script":
        problems.append(f"закрытие {payload.get('finish_reason')!r}")
    return problems


def run_terminal_input(binary: Path, workdir: Path) -> None:
    """Кириллица, стёртая Backspace, и латинская команда в окне приложения.

    Канонический tty без IUTF8 удаляет байт, а не символ: кириллица в UTF-8
    занимает два байта, поэтому шесть нажатий Backspace оставляют один байт,
    и строка приходит в CLI испорченной при верном изображении на экране.
    Проверка идёт через настоящее окно: PTY создаёт само приложение, и
    настраивает его тот же код, что и при ручной работе владельца.
    """
    env = dict(os.environ, CS_CONFIG_DIR=str(workdir / "cfg-pty"), PYTHONUTF8="1")
    env.pop("PYTHONIOENCODING", None)  # в реальном окне строка тоже не строгая
    # «ШТЫЕФДД» — семь символов в русской раскладке; владелец стирает их все.
    script = "1=!ШТЫЕФДД,3=!" + "^H" * 7 + ",5=0"
    # Запас по времени: шаги сценария идут с задержкой на подтверждение
    # состояния CLI, а раннер macOS Intel заметно медленнее ARM.
    cmd = _gui_prefix() + [str(binary), "--after", "20", "--finish-on-script",
                           "--measure", "--script", script]
    try:
        proc = run(cmd, env=env, cwd=str(workdir), timeout=180)
    except Exception as exc:  # noqa: BLE001
        check("ввод кириллицы в окне", False, f"запуск не удался: {exc}")
        return
    text = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    line = next((ln for ln in text.splitlines() if ln.startswith("MEASURE ")), "")
    try:
        payload = json.loads(line[len("MEASURE "):])
    except Exception:  # noqa: BLE001
        check("ввод кириллицы в окне", False,
              f"нет замеров (код {proc.returncode}): {text.strip()[-160:]}")
        return
    # Счётчики обязаны быть в отчёте явно: отсутствующее поле нельзя читать
    # как ноль, иначе противоречивый отчёт прошёл бы как успешный.
    marks = payload.get("marks") if isinstance(payload, dict) else None

    def counter(name: str) -> int | None:
        value = marks.get(name) if isinstance(marks, dict) else None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    prompts = counter("prompts")
    unknown = counter("unknown")
    done = counter("child_done")
    trace = counter("traceback")
    absent = [name for name, value in (("prompts", prompts), ("unknown", unknown),
                                       ("child_done", done), ("traceback", trace))
              if value is None]
    if absent:
        check("ввод кириллицы в окне", False,
              f"в отчёте нет счётчиков: {absent}; marks={marks!r}"[:200])
        return
    # Успех: единственное приглашение, ни одного неизвестного пункта, CLI
    # завершился с кодом 0 и не разбирал испорченную строку. Очередь сценария
    # должна быть пуста, право не отозвано, а окно закрыто по факту сценария:
    # иначе «нет ввода» и «ввод не дошёл» выглядели бы одинаково.
    completion = script_completion_problems(payload)
    ok = (proc.returncode == 0 and payload.get("render_mismatch") is False
          and prompts == 1 and unknown == 0 and done >= 1 and trace == 0
          and not completion)
    check("ввод кириллицы в окне", ok,
          f"код {proc.returncode}, приглашений {prompts}, неизвестных {unknown}, "
          f"CLI завершён {done}, traceback {trace}, "
          f"завершение {completion or 'подтверждено'}, "
          f"примечание {payload.get('note')!r}")


def run_theme_report(binary: Path, workdir: Path) -> None:
    env = dict(os.environ, CS_CONFIG_DIR=str(workdir / "cfg-theme"),
               PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    if platform.system() == "Linux" and shutil.which("xvfb-run"):
        cmd = ["xvfb-run", "-a", str(binary), "--theme-report"]
    else:
        cmd = [str(binary), "--theme-report"]
    try:
        proc = run(cmd, env=env, cwd=str(workdir), timeout=180)
    except Exception as exc:  # noqa: BLE001
        check("обе темы", False, f"запуск не удался: {exc}")
        return
    text = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    if proc.returncode != 0 or "THEMES " not in text:
        # Приёмка идёт на собранном приложении с окном: без отчёта это отказ.
        check("обе темы", False, f"нет отчёта (код {proc.returncode}): {text.strip()[-160:]}")
        return
    line = next((ln for ln in text.splitlines() if ln.startswith("THEMES ")), "")
    try:
        payload = json.loads(line[len("THEMES "):])
    except Exception as exc:  # noqa: BLE001 - формат отчёта мог измениться
        check("обе темы", False, f"не разобран отчёт: {exc}")
        return
    reports = payload.get("themes", payload) if isinstance(payload, dict) else payload
    system = payload.get("system", {}) if isinstance(payload, dict) else {}
    themes = {item["theme"] for item in reports}
    contrast = min(min(item["contrast"][key] for key in ("text", "dim", "ansi_min", "hint")) for item in reports)
    thumb = min(item["contrast"].get("scroll_thumb", 0) for item in reports)
    logo = all(str(item["logo"]).endswith(".png") for item in reports)
    retina = all(str(item["logo"]).endswith("-2x.png") for item in reports) if platform.system() == "Darwin" else None
    theme = payload.get("theme") if isinstance(payload, dict) else None
    expected = system.get("theme") or "light"
    follows = payload.get("follows_system") is True and theme == expected
    ok = (themes == {"dark", "light"} and contrast >= 4.5 and thumb >= 3.0 and logo
          and retina is not False and bool(system.get("source")) and follows
          and "auto_theme" not in (payload or {}))
    check("обе темы", ok, f"темы {sorted(themes)}, минимальный контраст {contrast}, "
                          f"полоса прокрутки {thumb}, система {system.get('theme')} "
                          f"({system.get('source')}), тема окна: {theme} "
                          f"({payload.get('follows_system')}), значок 2x: "
                          f"{'да' if retina else ('не проверяется' if retina is None else 'нет')}")


def run_dark_theme(binary: Path, workdir: Path) -> None:
    # Тёмная тема проверяется на собранном приложении: `-AppleInterfaceStyle Dark`
    # в аргументах процесса попадает в NSUserDefaults и не меняет настройки системы.
    cfg = workdir / "cfg-dark"
    cfg.mkdir(parents=True, exist_ok=True)
    # Файл настроек как у владельца после прежних версий: ручной выбор «light».
    (cfg / "gui.json").write_text('{"theme": "light"}', encoding="utf-8")
    env = dict(os.environ, CS_CONFIG_DIR=str(cfg),
               PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    override = ["-AppleInterfaceStyle", "Dark"]
    try:
        proc = run([str(binary)] + override + ["--theme-report"], env=env, cwd=str(workdir), timeout=180)
    except Exception as exc:  # noqa: BLE001
        check("тёмная системная тема", False, f"отчёт не запустился: {exc}")
        return
    text = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    line = next((ln for ln in text.splitlines() if ln.startswith("THEMES ")), "")
    try:
        payload = json.loads(line[len("THEMES "):])
        reports = payload["themes"]
    except Exception:  # noqa: BLE001
        check("тёмная системная тема", False, f"нет отчёта (код {proc.returncode}): {text.strip()[-160:]}")
        return
    if proc.returncode != 0 or len(reports) != 2:
        check("тёмная системная тема", False,
              f"код {proc.returncode}, палитр {len(reports)}: {text.strip()[-160:]}")
        return
    system = payload.get("system") or {}
    follow_ok = (system.get("theme") == "dark" and payload.get("theme") == "dark"
                 and payload.get("follows_system") is True)
    check("тёмная системная тема", follow_ok,
          f"система {system.get('theme')} ({system.get('source')}), окно {payload.get('theme')}")
    try:
        proc = run([str(binary)] + override + ["--after", "8", "--measure"],
                   env=env, cwd=str(workdir), timeout=180)
    except Exception as exc:  # noqa: BLE001
        check("окно сразу тёмное", False, f"замер не запустился: {exc}")
        return
    text = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    line = next((ln for ln in text.splitlines() if ln.startswith("MEASURE ")), "")
    try:
        measured = json.loads(line[len("MEASURE "):])
    except Exception:  # noqa: BLE001
        check("окно собрано в тёмной теме", False,
              f"нет замеров (код {proc.returncode}): {text.strip()[-160:]}")
        return
    ok = (proc.returncode == 0 and measured.get("theme") == "dark"
          and measured.get("render_mismatch") is False)
    check("окно собрано в тёмной теме", ok,
          f"код {proc.returncode}, тема {measured.get('theme')}, "
          f"расхождение виджета {measured.get('render_mismatch')}")
    saved_path = cfg / "gui.json"
    saved_ok, saved_note = False, "файл настроек не создан"
    if saved_path.is_file():
        raw = saved_path.read_text(encoding="utf-8")
        try:
            data = json.loads(raw)
        except Exception:  # noqa: BLE001
            data, saved_note = None, f"gui.json не разобран: {raw.strip()[:120]}"
        else:
            saved_ok = isinstance(data, dict) and "theme" not in data and proc.returncode == 0
            saved_note = ("запись theme удалена из gui.json" if saved_ok
                          else f"в gui.json: {raw.strip()[:120]}")
    check("переопределение темы удалено", saved_ok, saved_note)


def _gui_prefix() -> list[str]:
    """Окну нужен экран: на Linux он берётся из Xvfb, если он есть."""
    if platform.system() == "Linux" and shutil.which("xvfb-run"):
        return ["xvfb-run", "-a"]
    return []


def run_gui_start(binary: Path, workdir: Path) -> None:
    env = dict(os.environ, CS_CONFIG_DIR=str(workdir / "cfg-gui"),
               PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    prefix = _gui_prefix()
    cmd = prefix + [str(binary), "--after", "10", "--measure"]
    started = time.time()
    try:
        proc = run(cmd, env=env, cwd=str(workdir), timeout=120)
    except Exception as exc:  # noqa: BLE001
        check("запуск окна", False, f"окно не закрылось само: {exc}")
        return
    elapsed = time.time() - started
    ok = proc.returncode == 0 and elapsed < 100
    check("запуск окна и автозакрытие", ok, f"код {proc.returncode}, {elapsed:.1f} с, без зависших процессов")
    run_menu_repeat(binary, workdir, prefix)
    run_font_sizes(binary, workdir, prefix)


def run_menu_repeat(binary: Path, workdir: Path, prefix: list[str]) -> None:
    """Сценарий владельца: неизвестный пункт, Enter, повторный вывод меню.

    Проверяется текст самого виджета: он должен совпадать с экраном построчно,
    иначе `0. Выход` склеивается с приглашением. Запускается собранное
    приложение, а не исходники.
    """
    env = dict(os.environ, CS_CONFIG_DIR=str(workdir / "cfg-menu"),
               PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    script = "1=t,2=,3=-1"
    cmd = prefix + [str(binary), "--after", "12", "--finish-on-script",
                    "--measure", "--script", script]
    try:
        proc = run(cmd, env=env, cwd=str(workdir), timeout=120)
    except Exception as exc:  # noqa: BLE001
        check("повторное меню в журнале", False, f"запуск не удался: {exc}")
        return
    text = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    line = next((ln for ln in text.splitlines() if ln.startswith("MEASURE ")), "")
    try:
        payload = json.loads(line[len("MEASURE "):])
    except Exception:  # noqa: BLE001
        check("повторное меню в журнале", False, f"нет замеров (код {proc.returncode}): {text.strip()[-160:]}")
        return
    raw_tail = payload.get("tail")
    # Пустой или нестроковый хвост — противоречивый отчёт: проверка склейки
    # на нём ничего не значит, поэтому это отказ, а не пропуск.
    tail_ok = (isinstance(raw_tail, list) and bool(raw_tail)
               and all(isinstance(item, str) for item in raw_tail))
    tail = raw_tail if tail_ok else []
    glued = [item for item in tail if "ВыходВыберите" in item]
    marks = payload.get("marks") or {}
    # Сценарий проверяется по всему журналу: два неизвестных пункта и повторный
    # вывод меню означают, что оба ввода и возврат в меню действительно были.
    steps = (int(marks.get("prompts") or 0) >= 2 and int(marks.get("unknown") or 0) >= 2
             and int(marks.get("menu") or 0) >= 2)
    completion = script_completion_problems(payload)
    ran = (payload.get("render_mismatch") is False and tail_ok
           and int(payload.get("widget_rows") or 0) > 0 and steps and not completion)
    check("повторное меню в журнале", proc.returncode == 0 and ran and not glued,
          f"код {proc.returncode}, виджет совпадает: {payload.get('render_mismatch') is False}, "
          f"строк {payload.get('widget_rows')}, сценарий {marks}, "
          f"завершение {completion or 'подтверждено'}, "
          f"примечание {payload.get('note')!r}, "
          f"хвост {len(tail)} строк, склеенные строки: {len(glued)}")


def run_font_sizes(binary: Path, workdir: Path, prefix: list[str]) -> None:
    """Меню читается при минимальном, стандартном и увеличенном шрифте.

    Проверяется собранное приложение: `--font-size` меняет кегль, геометрия
    консоли пересчитывается (колонки убывают с ростом шрифта), журнал совпадает
    с экраном, меню и приглашение печатаются целиком и без склейки.
    Диагностический запуск не должен писать настройки: `gui.json` остаётся
    без сохранённого размера.
    """
    sizes = (8, 11, 22)
    cols: dict[int, int] = {}
    for size in sizes:
        cfg = workdir / f"cfg-font-{size}"
        env = dict(os.environ, CS_CONFIG_DIR=str(cfg),
                   PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        cmd = prefix + [str(binary), "--after", "12", "--finish-on-script",
                        "--measure", "--font-size", str(size),
                        "--script", "1=t,2=,3=-1"]
        try:
            proc = run(cmd, env=env, cwd=str(workdir), timeout=180)
        except Exception as exc:  # noqa: BLE001
            check(f"шрифт {size} pt", False, f"запуск не удался: {exc}")
            return
        text = (proc.stdout + proc.stderr).decode("utf-8", "replace")
        line = next((ln for ln in text.splitlines() if ln.startswith("MEASURE ")), "")
        try:
            payload = json.loads(line[len("MEASURE "):])
        except Exception:  # noqa: BLE001
            check(f"шрифт {size} pt", False,
                  f"нет замеров (код {proc.returncode}): {text.strip()[-160:]}")
            return
        completion = script_completion_problems(payload)
        marks = payload.get("marks") or {}
        raw_tail = payload.get("tail")
        tail_ok = (isinstance(raw_tail, list) and bool(raw_tail)
                   and all(isinstance(item, str) for item in raw_tail))
        glued = [item for item in (raw_tail if tail_ok else []) if "ВыходВыберите" in item]
        cols[size] = int(payload.get("console_cols") or 0)
        saved = cfg / "gui.json"
        saved_ok = True
        if saved.exists():
            try:
                saved_ok = "font_size" not in json.loads(saved.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                saved_ok = False
        ok = (proc.returncode == 0
              and payload.get("font_size") == size
              and payload.get("render_mismatch") is False
              and int(payload.get("widget_rows") or 0) > 0
              and int(marks.get("prompts") or 0) >= 2
              and int(marks.get("unknown") or 0) >= 2
              and int(marks.get("menu") or 0) >= 2
              and tail_ok and not glued and saved_ok
              and not completion)
        check(f"шрифт {size} pt: меню и геометрия", ok,
              f"код {proc.returncode}, кегль {payload.get('font_size')}, "
              f"колонок {cols[size]}, строк {payload.get('console_rows')}, "
              f"совпадение {payload.get('render_mismatch') is False}, "
              f"сценарий {marks}, завершение {completion or 'подтверждено'}, "
              f"примечание {payload.get('note')!r}, "
              f"настройки не изменены: {saved_ok}")
    ordered = all(cols.get(a, 0) > cols.get(b, 0) for a, b in ((8, 11), (11, 22)))
    check("шрифт: колонки пересчитаны", ordered,
          f"колонки по кеглю: {cols}")


CORE = Path(__file__).resolve().parent.parent


def run_build_report(binary: Path, workdir: Path) -> None:
    """Сборка сверяется со снимком исходников и с репозиторием задания."""
    env = dict(os.environ, CS_CONFIG_DIR=str(workdir / "cfg-report"),
               PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    env.pop("PYTHONPATH", None)
    env.pop("CS_SOURCE_SNAPSHOT", None)
    try:
        proc = run([str(binary), "--build-report"], env=env, cwd=str(workdir), timeout=180)
    except Exception as exc:  # noqa: BLE001
        check("сборка соответствует исходникам", False, f"отчёт не запустился: {exc}")
        return
    text = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    ok = proc.returncode == 0 and "BUILD-REPORT ok" in text
    detail = next((line for line in text.splitlines() if line.startswith("CODE matched=")), "нет отчёта")
    check("сборка соответствует исходникам", ok, f"код {proc.returncode}, {detail}"[:200])
    snapshot = next(iter(workdir.rglob("SOURCE-SHA256.txt")), None)
    if snapshot is None:
        check("снимок исходников в сборке", False, "SOURCE-SHA256.txt не найден")
        return
    embedded = snapshot.parent / "carrier_app.py"
    if not (CORE / "carrier_app.py").is_file() or not embedded.is_file():
        check("снимок совпадает с репозиторием", None, "рядом нет исходников задания")
        return
    same = hashlib.sha256(embedded.read_bytes()).digest() == \
        hashlib.sha256((CORE / "carrier_app.py").read_bytes()).digest()
    check("снимок совпадает с репозиторием", same,
          "carrier_app.py в сборке совпадает с исходником" if same else "снимок отличается от исходника")


def check_dependencies(binary: Path) -> None:
    system = platform.system()
    if system == "Darwin" and shutil.which("otool"):
        out = run(["otool", "-L", str(binary)]).stdout.decode("utf-8", "replace")
        bad = [line for line in out.splitlines()[1:]
               if "/usr/lib/" not in line and "/System/" not in line and "@rpath" not in line
               and "@loader_path" not in line and "@executable_path" not in line]
        check("зависимости (macOS)", not bad, f"внешних библиотек: {len(bad)}" + (f": {bad[:2]}" if bad else ""))
    elif system == "Linux" and shutil.which("ldd"):
        out = run(["ldd", str(binary)]).stdout.decode("utf-8", "replace")
        bad = [line for line in out.splitlines() if "not found" in line]
        check("зависимости (Linux)", not bad, f"ненайденных библиотек: {len(bad)}" + (f": {bad[:2]}" if bad else ""))
    else:
        check("зависимости", None, "проверка зависимостей для этой платформы не автоматизирована")


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    archive = Path(argv[0]).resolve()
    manifest = None
    expect = "auto"
    report = None
    rest = argv[1:]
    while rest:
        key = rest.pop(0)
        if key == "--manifest":
            manifest = Path(rest.pop(0)).resolve()
        elif key == "--json":
            report = Path(rest.pop(0)).resolve()
        elif key == "--expect":
            expect = rest.pop(0)
            if expect not in ("auto", "full"):
                print("--expect принимает auto или full")
                return 2
        else:
            print(f"неизвестный аргумент: {key}")
            return 2

    if expect != "auto":
        print(f"ожидаемый вариант каталога: {expect}")
    check("архив существует", archive.is_file(), f"{archive.name}, {archive.stat().st_size} байт")
    if not archive.is_file():
        return 1
    with zipfile.ZipFile(archive) as zipped:
        bad = zipped.testzip()
        names = zipped.namelist()
    check("целостность ZIP", bad is None, f"записей {len(names)}" + (f", повреждено: {bad}" if bad else ""))
    check("нет AppleDouble в ZIP", not any("__MACOSX" in n or "/._" in n for n in names),
          "сторонние файлы найдены" if any("__MACOSX" in n or "/._" in n for n in names) else "чисто")

    workdir = Path(tempfile.mkdtemp(prefix="cs-accept-"))
    try:
        extract(archive, workdir)
        app = find_app(workdir)
        binary = find_binary(workdir)
        check("структура приложения", binary is not None,
              f"{app.name if app else 'приложение не найдено'}")
        if binary is None:
            return 1
        if platform.system() != "Windows":
            check("права на запуск", os.access(binary, os.X_OK),
                  oct(binary.stat().st_mode & 0o777))
        if platform.system() == "Darwin":
            codesign = shutil.which("codesign")
            if codesign:
                proc = run([codesign, "--verify", "--deep", "--strict", str(app)])
                check("подпись macOS", proc.returncode == 0,
                      (proc.stderr.decode("utf-8", "replace").strip() or "ad-hoc, проверка пройдена")[:160])
        entry = app.name if app else release_entry(workdir, binary)
        check_release_layout(workdir, entry, binary)
        licenses_report(workdir)
        readme = [p for p in workdir.rglob("README.txt") if "__MACOSX" not in p.parts]
        check("документ README.txt", bool(readme), "найден" if readme else "отсутствует")
        extras = sorted({p.name for name in ("INSTRUCTION-RU.txt", "CLI.txt")
                         for p in workdir.rglob(name) if "__MACOSX" not in p.parts})
        check("лишние документы", not extras, "нет" if not extras else f"лишние: {extras}")
        if readme:
            text = readme[0].read_text(encoding="utf-8", errors="replace")
            missing = [token for token in ("1. ТРЕБОВАНИЯ", "3. ОКНО ПРОГРАММЫ", "Ввод идёт прямо в журнал",
                                           "системную тему", "--cs-cli", "Шрифт журнала",
                                           "масштаб шрифта колесом") if token not in text]
            stale = [token for token in ("⌘T", "Ctrl+T", "--theme MODE",
                                         "переключает три режима") if token in text]
            check("содержание README.txt", not missing and not stale,
                  "разделы на месте" if not missing and not stale
                  else f"нет разделов: {missing}, остатки ручной темы: {stale}")
        verify_sums(workdir)
        catalog_report(workdir, manifest, expect)
        check_dependencies(binary)
        run_build_report(binary, workdir)
        run_cli(binary, workdir)
        run_terminal_input(binary, workdir)
        run_theme_report(binary, workdir)
        if platform.system() == "Darwin":
            run_dark_theme(binary, workdir)
        run_gui_start(binary, workdir)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    failed = [r for r in results if r["status"] == "FAIL"]
    skipped = [r for r in results if r["status"] == "SKIP"]
    print(f"\nИТОГ: {len(results) - len(failed) - len(skipped)} PASS, {len(failed)} FAIL, {len(skipped)} SKIP")
    if report:
        report.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    return aggregate(results)


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        raise SystemExit(130)
