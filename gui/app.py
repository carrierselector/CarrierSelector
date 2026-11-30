"""Окно CarrierSelector со встроенной консолью.

Требует Python 3.14 с Tcl/Tk 9: системный Tk 8.5 на macOS создаёт окно, но
не рисует содержимое.

Запуск:
    python gui/app.py
    python gui/app.py --theme-report
    python gui/app.py --diag-widgets
"""

from __future__ import annotations

import argparse
import codecs
import json
import os
import re
import signal
import subprocess
import sys
import time
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
FROZEN = bool(getattr(sys, "frozen", False))
# В замороженной сборке ресурсы лежат рядом с загрузчиком (onedir/_MEIPASS).
RESOURCE = getattr(sys, "_MEIPASS", HERE)
if not FROZEN:
    sys.path.insert(0, HERE)

from console import Screen  # noqa: E402

REPO_APP = os.path.abspath(
    os.path.join(HERE, "..", "carrier_app.py")
)
GITHUB_URL = "https://github.com/carrierselector/CarrierSelector"


def config_dir() -> str:
    override = os.environ.get("CS_CONFIG_DIR")
    if override:
        os.makedirs(override, exist_ok=True)
        return override
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support/CarrierSelector")
    elif os.name == "nt":
        base = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "CarrierSelector")
    else:
        base = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "carrierselector")
    try:
        os.makedirs(base, exist_ok=True)
    except OSError:
        base = os.path.join(HERE, ".config")
    return base


CONFIG_DIR = config_dir()
CONFIG_PATH = os.path.join(CONFIG_DIR, "gui.json")


def load_config() -> dict:
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(data: dict) -> None:
    try:
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_PATH)
    except OSError:
        pass
# ---------------------------------------------------------------- тема ОС
# Оформление только системное: ручного переключения и сохранённого выбора нет.
HINT_TEXT = "Ввод — после приглашения · Enter — отправить · Ctrl+C — прервать"
# Кегль моноширинного шрифта: 11 pt вместо 12 — строки ниже примерно на 10 %.
# Tk принимает только целые пункты, поэтому шаг зума — один пункт.
FONT_DEFAULT = 11
FONT_MIN, FONT_MAX = 8, 22


def clamp_font(value, default: int = FONT_DEFAULT) -> int:
    """Размер шрифта из настроек: только целые пункты в допустимом диапазоне."""
    try:
        size = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(FONT_MIN, min(FONT_MAX, size))


def zoom_keys() -> tuple[str, str]:
    """Подписи сочетаний масштабирования: в macOS Command, на других ОС Control."""
    return ("⌘+" if sys.platform == "darwin" else "Ctrl++",
            "⌘−" if sys.platform == "darwin" else "Ctrl+−")


def hint_text() -> str:
    plus, minus = zoom_keys()
    return f"{HINT_TEXT} · {plus}/{minus} — шрифт"


def _theme_from_apple_style(style) -> str | None:
    """AppleInterfaceStyle: «Dark» — тёмная, отсутствие ключа — светлая."""
    if style is None:
        return "light"
    text = str(style).strip().lower()
    if not text:
        return None
    return "dark" if "dark" in text else "light"


def _theme_from_color_scheme(value) -> str | None:
    """GNOME color-scheme: prefer-dark / prefer-light / default."""
    text = str(value or "").strip().strip("'\"").lower()
    if "prefer-dark" in text or text == "dark":
        return "dark"
    if "prefer-light" in text or text == "light":
        return "light"
    return None


def _theme_from_theme_name(name) -> str | None:
    """Имя GTK/KDE-темы: Adwaita-dark, Breeze-Dark, …"""
    text = str(name or "").strip().strip("'\"").lower()
    if not text:
        return None
    return "dark" if "dark" in text else "light"


def _theme_from_colorfgbg(value) -> str | None:
    """COLORFGBG='15;0' — светлый текст на тёмном фоне терминала."""
    parts = str(value or "").split(";")
    if len(parts) < 2 or not parts[-1].strip().isdigit():
        return None
    return "dark" if int(parts[-1]) < 8 else "light"


def _run_quiet(command, timeout: float = 2.0):
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _mac_theme_native() -> str | None:
    """NSUserDefaults AppleInterfaceStyle через objc: без Tk и без процессов."""
    try:
        import ctypes
        import ctypes.util

        library = ctypes.util.find_library("objc")
        if not library:
            return None
        objc = ctypes.cdll.LoadLibrary(library)
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]

        def send(restype, *args):
            prototype = ctypes.CFUNCTYPE(restype, ctypes.c_void_p, ctypes.c_void_p, *args)
            return prototype(("objc_msgSend", objc))

        defaults = send(ctypes.c_void_p)(
            objc.objc_getClass(b"NSUserDefaults"),
            objc.sel_registerName(b"standardUserDefaults"),
        )
        if not defaults:
            return None
        key = send(ctypes.c_void_p, ctypes.c_char_p)(
            objc.objc_getClass(b"NSString"),
            objc.sel_registerName(b"stringWithUTF8String:"),
            b"AppleInterfaceStyle",
        )
        if not key:
            return None
        value = send(ctypes.c_void_p, ctypes.c_void_p)(
            defaults, objc.sel_registerName(b"stringForKey:"), key,
        )
        if not value:
            return "light"
        raw = send(ctypes.c_char_p)(value, objc.sel_registerName(b"UTF8String"))
        return _theme_from_apple_style(raw.decode("utf-8", "replace") if raw else None)
    except Exception:
        return None


def _mac_theme_defaults() -> str | None:
    """Резервный путь: `defaults read -g AppleInterfaceStyle`."""
    result = _run_quiet(["defaults", "read", "-g", "AppleInterfaceStyle"])
    if result is None:
        return None
    if result.returncode == 0:
        return _theme_from_apple_style(result.stdout.strip())
    message = (result.stderr or "").lower()
    if "not found" in message or "does not exist" in message:
        # Ключа AppleInterfaceStyle нет — оформление светлое по определению.
        return "light"
    return None


def _windows_theme() -> str | None:
    """HKCU\\…\\Themes\\Personalize\\AppsUseLightTheme: 0 — тёмная."""
    try:
        import winreg
    except ImportError:
        return None
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        return "light" if int(value) else "dark"
    except (OSError, ValueError):
        return None


def _linux_gnome_color_scheme() -> tuple[str | None, str]:
    result = _run_quiet(["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"])
    if result is not None and result.returncode == 0:
        theme = _theme_from_color_scheme(result.stdout)
        if theme:
            return theme, "linux:gsettings-color-scheme"
    return None, ""


def _linux_gnome_gtk_theme() -> tuple[str | None, str]:
    result = _run_quiet(["gsettings", "get", "org.gnome.desktop.interface", "gtk-theme"])
    if result is not None and result.returncode == 0:
        theme = _theme_from_theme_name(result.stdout)
        if theme:
            return theme, "linux:gsettings-gtk-theme"
    return None, ""


def _linux_kde_theme() -> tuple[str | None, str]:
    for tool in ("kreadconfig6", "kreadconfig5"):
        result = _run_quiet(
            [tool, "--file", "kdeglobals", "--group", "General", "--key", "ColorScheme"])
        if result is not None and result.returncode == 0 and result.stdout.strip():
            theme = _theme_from_theme_name(result.stdout)
            if theme:
                return theme, f"linux:{tool}"
    return None, ""


def _linux_theme() -> tuple[str | None, str]:
    """Linux: окружение и настройки активного рабочего стола.

    gsettings описывает GNOME, kdeglobals — KDE. На машине с обоими пакетами
    читать чужие настройки нельзя: источник выбирается по XDG_CURRENT_DESKTOP,
    а настройки другого рабочего стола остаются лишь запасным вариантом.
    """
    theme = _theme_from_theme_name(os.environ.get("GTK_THEME"))
    if theme:
        return theme, "linux:env-GTK_THEME"
    desktop = " ".join(
        os.environ.get(name, "") for name in ("XDG_CURRENT_DESKTOP", "DESKTOP_SESSION")
    ).upper()
    kde = any(name in desktop for name in ("KDE", "PLASMA"))
    gnome = any(name in desktop for name in (
        "GNOME", "UNITY", "CINNAMON", "MATE", "BUDGIE", "PANTHEON", "ELEMENTARY"))
    if kde:
        probes = (_linux_kde_theme, _linux_gnome_color_scheme, _linux_gnome_gtk_theme)
    elif gnome:
        probes = (_linux_gnome_color_scheme, _linux_gnome_gtk_theme, _linux_kde_theme)
    else:
        probes = (_linux_gnome_color_scheme, _linux_gnome_gtk_theme, _linux_kde_theme)
    for probe in probes:
        theme, source = probe()
        if theme:
            return theme, source
    theme = _theme_from_colorfgbg(os.environ.get("COLORFGBG"))
    if theme:
        return theme, "linux:COLORFGBG"
    return None, "linux:unknown"


def detect_system_theme(platform: str | None = None, tk_call=None) -> tuple[str | None, str]:
    """Фактическое оформление ОС и источник сведений.

    Возвращает (None, источник), если среда оформление не сообщает: вызывающий
    подставляет светлую тему и показывает это в отчёте, а не угадывает.
    """
    system = platform or sys.platform
    if system == "darwin":
        if tk_call is not None:
            try:
                return ("dark" if int(tk_call("::tk::mac::isdark")) else "light"), "macos:tk-isdark"
            except Exception:
                pass
        theme = _mac_theme_native()
        if theme:
            return theme, "macos:NSUserDefaults"
        theme = _mac_theme_defaults()
        if theme:
            return theme, "macos:defaults"
        return None, "macos:unknown"
    if system.startswith("win") or os.name == "nt":
        theme = _windows_theme()
        return (theme, "windows:registry") if theme else (None, "windows:unknown")
    return _linux_theme()


PRODUCT = "CarrierSelector"
SUBTITLE = "Apple Carrier Bundle Manager"

HEADER_HEIGHT = 104
HEADER_PADX = 24
LOGO_SIZE = 64
SCROLL_TRACK = 12
SCROLL_THUMB = 6
WHEEL_ROWS_PER_DETENT = 3
SCROLL_MIN_THUMB = 24

DARK = {
    "surface": "#000000",
    "console": "#000000",
    "text": "#ececec",
    "dim": "#8e8e8e",
    "border": "#000000",
    "accent": "#4c8dff",
    "ansi": [
        "#8b9199", "#e06c75", "#98c379", "#d6a05c", "#61afef", "#c678dd", "#56b6c2", "#d7dae0",
        "#a7adb6", "#ff7b86", "#b5e890", "#f0c674", "#7cc4ff", "#d99bff", "#6fd4e0", "#ffffff",
    ],
}

LIGHT = {
    "surface": "#ffffff",
    "console": "#ffffff",
    "text": "#111111",
    "dim": "#5f5f5f",
    "border": "#ffffff",
    "accent": "#0a63d9",
    "ansi": [
        "#24292f", "#b5202a", "#1a7f37", "#8a5c00", "#0a56c0", "#7a3fd0", "#186b72", "#4a5158",
        "#5f666d", "#b5202a", "#1a7f37", "#8a5c00", "#0a56c0", "#7a3fd0", "#186b72", "#24292f",
    ],
}

KEYS = {
    "Return": b"\r",
    "KP_Enter": b"\r",
    "BackSpace": b"\x7f",
    "Tab": b"\t",
    "Escape": b"\x1b",
    "Up": b"\x1b[A",
    "Down": b"\x1b[B",
    "Right": b"\x1b[C",
    "Left": b"\x1b[D",
    "Home": b"\x1b[H",
    "End": b"\x1b[F",
    "Delete": b"\x1b[3~",
    "Prior": b"\x1b[5~",
    "Next": b"\x1b[6~",
}

# Навигация не работает в каноническом режиме tty: ядро вставляет эти
# последовательности в строку буквально (`GOT='IN\x1b[DSTALL'`), и строгое
# подтверждение получает испорченный текст при верном отображении.
NAV_KEYS = frozenset({"Up", "Down", "Left", "Right", "Home", "End", "Delete", "Prior", "Next"})

# Справка длиннее окна: если следовать за хвостом, пользователь видит конец
# текста и не видит ни заголовка, ни первых операторов. Окно узнаёт такой
# документ по заголовку и держит его первую строку сверху, не трогая сам поток
# вывода: текст остаётся полным, прокрутка доступна, а любой ввод возвращает
# живой режим.
DOC_HEADINGS = ("Справка: APN и MMS операторов России и Беларуси",)
# Дешёвый признак, что в порции может быть заголовок: по нему запускается
# разбор окна, поэтому обычный вывод не сканируется на каждом кадре.
DOC_MARKERS = tuple(heading.split(":")[0] for heading in DOC_HEADINGS)
_DOC_SCAN_ROWS = 600
_DOC_MIN_PREFIX = 6
# Экран не перестраивался с прошлого раза: номер строки чтения не менялся.
_NO_REFLOW = object()

# Служебные токены диагностического сценария: стирание кириллицы проверяется
# отдельными нажатиями Backspace, а не готовой строкой текста.
SCRIPT_TOKENS = {"^H": b"\x7f", "^M": b"\r", "^[": b"\x1b"}


def script_bytes(body: str) -> list[bytes]:
    """Строка сценария в байты: `^H` — Backspace, `^^` — литеральная крышка."""
    out = []
    index = 0
    while index < len(body):
        pair = body[index:index + 2]
        if pair == "^^":
            out.append(b"^")
            index += 2
        elif pair in SCRIPT_TOKENS:
            out.append(SCRIPT_TOKENS[pair])
            index += 2
        else:
            out.append(body[index].encode("utf-8"))
            index += 1
    return out


SCRIPT_WAIT = "wait"
SCRIPT_COMPLETE = "complete"
SCRIPT_FAILED = "failed"


def script_outcome(*, steps_left: int, revoked: bool, child_exited: bool,
                   child_report_ready: bool, state, pending: int) -> str:
    """Исход диагностического сценария: ждать, готово или отказ.

    COMPLETE — только подтверждённое приглашение новее последней строки или
    наблюдаемый выход дочернего CLI с уже обработанной отметкой в журнале.
    Отзыв права, недостоверный канал и незавершённая очередь — не «готово»:
    это FAILED, который никогда не выдаётся за успех.
    """
    if revoked:
        return SCRIPT_FAILED
    if child_exited:
        return SCRIPT_COMPLETE if child_report_ready else SCRIPT_WAIT
    if steps_left > 0:
        return SCRIPT_WAIT
    if not isinstance(state, dict) or "kind" not in state:
        return SCRIPT_WAIT  # подтверждения ещё нет: ждём следующий тик
    if state.get("critical") is not None:
        return SCRIPT_WAIT  # идёт защищённая операция
    if state["consumed"] < pending or state["gen"] <= pending:
        return SCRIPT_WAIT
    return SCRIPT_COMPLETE


def read_version() -> str:
    try:
        with open(REPO_APP, "r", encoding="utf-8") as fh:
            head = fh.read(40000)
        m = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', head, re.M)
        if m:
            return m.group(1)
    except OSError:
        pass
    if FROZEN:
        try:
            import carrier_app

            return carrier_app.APP_VERSION
        except Exception:
            pass
    return "6.5.2"


def xterm_color(index: int, palette) -> str:
    if 0 <= index < 16:
        return palette["ansi"][index]
    if 16 <= index < 232:
        n = index - 16
        steps = [0, 95, 135, 175, 215, 255]
        rgb = (steps[n // 36], steps[(n % 36) // 6], steps[n % 6])
        return "#%02x%02x%02x" % rgb
    if index >= 232:
        v = 8 + (index - 232) * 10
        return "#%02x%02x%02x" % (v, v, v)
    return palette["text"]


def _luminance(rgb) -> float:
    r, g, b = (channel / 255.0 for channel in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _wcag_luminance(rgb) -> float:
    def channel(c):
        c = c / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(v) for v in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(fg, bg) -> float:
    a, b = _wcag_luminance(fg), _wcag_luminance(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def _mix(rgb, target, k: float):
    return tuple(int(round(c + (t - c) * k)) for c, t in zip(rgb, target))


def adapt_pair(fg, bg, theme: str, owns_background: bool = True):
    """Совместная подгонка цвета текста и фона под выбранную тему.

    На белом фоне слишком светлый фон ячейки затемняется; затем текст при
    необходимости отдаляется от фона до контраста WCAG 4.5:1 в обеих темах.
    Уже проходящая пара не меняется.
    """
    if owns_background and theme == "light":
        bg = theme_color(tuple(bg), "light")
    if contrast_ratio(fg, bg) >= 4.5:
        return fg, bg
    first = (0, 0, 0) if _wcag_luminance(fg) <= _wcag_luminance(bg) else (255, 255, 255)
    second = (255, 255, 255) if first == (0, 0, 0) else (0, 0, 0)
    for target in (first, second):
        for step in range(1, 11):
            candidate = _mix(fg, target, step / 10)
            if contrast_ratio(candidate, bg) >= 4.5:
                return candidate, bg
    return tuple(fg), bg


def pid_alive(pid: int) -> bool:
    """Процесс с таким PID ещё существует (EPERM тоже означает «жив»).

    На Windows ``os.kill(pid, 0)`` не проверка, а ``TerminateProcess``: он
    завершает найденный процесс. Поэтому там используется OpenProcess и
    GetExitCodeProcess.
    """
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _hex_rgb(value: str):
    value = value.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def theme_color(rgb, theme: str):
    """На белом фоне слишком светлые цвета заменяются затемнёнными."""
    if theme != "light":
        return rgb
    if _luminance(rgb) <= 0.55:
        return rgb
    scale = 0.45
    return tuple(int(max(0, round(channel * scale))) for channel in rgb)


# LOGO_SIZE (сторона значка в Tk-пикселях) объявлен выше. Уменьшение делает
# fit_photo через subsample: Tk сам изображение не масштабирует.
def logo_path(theme: str) -> str:
    """Путь к 128-пиксельному исходнику, если он есть в сборке."""
    suffix = "dark" if theme == "dark" else "light"
    two_x = os.path.join(RESOURCE, "assets", f"logo-{suffix}-2x.png")
    if os.path.exists(two_x):
        return two_x
    return os.path.join(RESOURCE, "assets", f"logo-{suffix}.png")


def fit_photo(tk, path: str, size: int = LOGO_SIZE, master=None):
    """Уменьшает изображение целиком, а не обрезает его по размеру.

    -width/-height у PhotoImage только обрезают исходник: от 128-пиксельного
    значка остался бы левый верхний угол. subsample берёт пиксели по всей
    площади, поэтому рисунок виден полностью.

    master обязателен для второго окна в процессе: без него PhotoImage
    создаётся в первом (возможно уже уничтоженном) интерпретаторе Tk.
    """
    image = tk.PhotoImage(file=str(path), master=master) if master is not None \
        else tk.PhotoImage(file=str(path))
    factor = min(image.width() // size, image.height() // size)
    if factor >= 2:
        image = image.subsample(factor, factor)
    return image


def backing_scale(widget) -> int:
    """Масштаб значка: 1 по умолчанию, 2 только при CS_LOGO_SCALE=2.

    Проверено на Tk 9.0.4: tk scaling не влияет на размер изображения
    (Label с картинкой 128 px запрашивает 128 при scaling 1.33 и 2.0), а
    дробного уменьшения в Tk нет — только subsample. Поэтому 128-пиксельный
    ассет, показанный как есть, занимает вдвое больше места, и автоматически
    включать его по данным о плотности экрана нельзя. Переменная нужна для
    диагностики 2x-ассета на машине с Retina.
    """
    forced = os.environ.get("CS_LOGO_SCALE", "").strip()
    if forced.isdigit() and int(forced) >= 2:
        return 2
    return 1


def _tk_call(tk, *args):
    """Вызов Tcl: принимает и корень Tk, и модуль tkinter (как в тестах)."""
    root = getattr(tk, "tk", None)
    if root is None:
        import tkinter
        root = tkinter._default_root
    if root is None:
        raise RuntimeError("нет корня Tk")
    return root.call(*args)


def native_logo(tk, theme: str, master=None):
    """Значок как NSImage на macOS: Cocoa сам выберет разрешение под экран.

    `image create nsimage` — штатный путь Tk 9 на Aqua: Tk не уменьшает растр
    заранее, а рисует NSImage сам, поэтому Cocoa может взять представление под
    фактический масштаб backing. Локально проверено создание изображения и его
    ширина 64; поведение на физическом Retina-экране не измерялось.
    """
    if sys.platform != "darwin":
        return None
    suffix = "dark" if theme == "dark" else "light"
    path = os.path.join(RESOURCE, "assets", f"logo-{suffix}-2x.png")
    if not os.path.exists(path):
        return None
    try:
        return _tk_call(master or tk, "image", "create", "nsimage",
                          "-source", str(path), "-as", "file",
                          "-width", LOGO_SIZE, "-height", LOGO_SIZE)
    except Exception:
        return None


def logo_image(tk, theme: str, scale: int = 1, master=None):
    """Значок шапки: нативный NSImage на macOS, иначе PhotoImage."""
    if scale < 2:
        native = native_logo(tk, theme, master)
        if native:
            return native
    return load_logo(tk, theme, scale, master)


def image_width(tk, image) -> int:
    """Ширина в пикселях для PhotoImage и для нативного NSImage."""
    try:
        return int(image.width())
    except Exception:
        pass
    try:
        return int(_tk_call(tk, "image", "width", str(image)))
    except Exception:
        return 0


def load_logo(tk, theme: str, scale: int = 1, master=None):
    """Значок шапки: 128 px как есть при scale>=2, иначе 64 px.

    Ветка scale>=2 — диагностическая: она показывает полный 2x-ассет, но Tk
    размещает его пиксель-в-пиксель, поэтому значок занимает вдвое больше места.
    Настоящей удвоенной детализации при том же размере эта ветка не даёт;
    см. `backing_scale`.
    """
    suffix = "dark" if theme == "dark" else "light"
    if scale >= 2:
        two_x = os.path.join(RESOURCE, "assets", f"logo-{suffix}-2x.png")
        if os.path.exists(two_x):
            return tk.PhotoImage(file=two_x, master=master) if master is not None \
                else tk.PhotoImage(file=two_x)
    return fit_photo(tk, logo_path(theme), master=master)


# После подтверждения остановки процессу даётся это время на штатный выход;
# только затем допустима крайняя мера. До подтверждения SIGKILL не шлётся вовсе.
ACK_GRACE = 2.0


class InputSetupError(RuntimeError):
    """Терминал дочернего процесса не удалось подготовить к вводу UTF-8.

    Запускать CLI в таком терминале нельзя: Backspace стирает байт, строка
    приходит испорченной, а подтверждение защитной команды отклоняется при
    верном изображении на экране.
    """


class PtySession:
    """Дочерний CLI-процесс в PTY (POSIX) или в ConPTY (Windows)."""

    def __init__(self, argv, env, cols=100, rows=30):
        self.argv = argv
        self.backend = "pty"
        # Окружение всегда наследуется: на Windows без SystemRoot дочерний
        # процесс не инициализирует winsock и падает ещё до первого вывода.
        self.env = {**os.environ, **(env or {})}
        self.proc = None
        self.term = None
        self.master = None
        self.pending = b""
        self.pid = None
        self.alive = False
        self.exit_code = None
        self._spawn(cols, rows)

    def _spawn(self, cols, rows):
        if os.name == "nt":
            # Настоящая псевдоконсоль: Ctrl+C, размер окна и терминальные
            # последовательности работают так же, как в обычном окне Windows.
            import conpty

            # Рабочий бэкенд Windows — winpty. Молчаливый откат на собственный
            # ConPTY запрещён: он не отдаёт вывод, а второй запуск после
            # неудачного старта оставил бы лишний дочерний процесс.
            try:
                self.term = conpty.WinPty(self.argv, self.env, cols, rows)
            except ImportError as exc:
                raise conpty.ConPtyError(
                    "не установлена библиотека pywinpty для псевдоконсоли Windows") from exc
            self.backend = conpty.WinPty.BACKEND
            self.pid = self.term.pid
            self.alive = True
            return
        import pty

        master, slave = pty.openpty()
        # Оба дескриптора принадлежат этому методу, пока ребёнок не запущен:
        # любая ошибка настройки закрывает их и не оставляет утечек.
        try:
            self._winsize(slave, cols, rows)
            # Кириллица стирается посимвольно: без IUTF8 tty удаляет один байт,
            # и в буфере остаётся половина UTF-8-последовательности, хотя экран
            # выглядит правильно. Ядро сравнивает подтверждение строго, поэтому
            # молча работать без посимвольного стирания нельзя.
            if not self._utf8_erase(slave):
                raise InputSetupError(
                    "не удалось включить посимвольное стирание UTF-8 (IUTF8) "
                    "в терминале дочерней программы")
            self.proc = subprocess.Popen(
                self.argv, stdin=slave, stdout=slave, stderr=slave,
                env=self.env, close_fds=True,
            )
        except BaseException:
            for fd in (master, slave):
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise
        # Ребёнок получил свои копии дескриптора: наш slave больше не нужен.
        try:
            os.close(slave)
        except OSError:
            pass
        try:
            os.set_blocking(master, False)
        except OSError:
            # Дескриптор и процесс не должны остаться без владельца.
            try:
                self.proc.kill()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=5)
            except Exception:
                pass
            os.close(master)
            raise
        self.master = master
        self.pid = self.proc.pid
        self.alive = True

    # Код IUTF8 в системных заголовках зависит от ОС, а termios в Python
    # отдаёт его не всегда (macOS 3.9 не отдаёт вовсе): значения берутся из
    # sys/termios.h (Darwin) и asm-generic/termbits.h (Linux) по отдельности.
    IUTF8_BY_PLATFORM = {
        "darwin": 0x4000,
        "linux": 0o40000,
    }

    @classmethod
    def _iutf8_flag(cls) -> int:
        """Код IUTF8 для этой ОС: из termios, иначе по таблице, иначе 0."""
        try:
            import termios
        except ImportError:  # Windows: ввод разбирает ConPTY
            return 0
        flag = getattr(termios, "IUTF8", None)
        if flag:
            return int(flag)
        for prefix, value in cls.IUTF8_BY_PLATFORM.items():
            if sys.platform.startswith(prefix):
                return value
        return 0

    @classmethod
    def _utf8_erase(cls, fd) -> bool:
        """Учит tty стирать символ UTF-8, а не один байт (ICANON + IUTF8).

        Без этого Backspace в каноническом режиме удаляет один байт, и от
        кириллицы остаётся половина последовательности: экран выглядит верно,
        а строгое подтверждение получает испорченную строку. Остальные флаги
        терминала сохраняются, результат проверяется чтением обратно.
        """
        flag = cls._iutf8_flag()
        if not flag:
            return False
        try:
            import termios
        except ImportError:
            return False
        try:
            attrs = termios.tcgetattr(fd)
        except (termios.error, OSError):
            return False
        if not attrs[0] & flag:
            attrs[0] |= flag
            try:
                termios.tcsetattr(fd, termios.TCSANOW, attrs)
            except (termios.error, OSError):
                return False
        try:
            return bool(termios.tcgetattr(fd)[0] & flag)
        except (termios.error, OSError):
            return False

    @staticmethod
    def _winsize(fd, cols, rows):
        import fcntl
        import struct
        import termios

        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError:
            pass

    def resize(self, cols, rows):
        if self.term is not None:
            return bool(self.term.resize(cols, rows))
        if self.master is not None:
            self._winsize(self.master, cols, rows)
        return False

    @property
    def diagnostics(self):
        """Диагностика терминала нужна тестам и журналу, но её может не быть."""
        return list(getattr(self.term, "diagnostics", []))

    @property
    def read_calls(self):
        return int(getattr(self.term, "read_calls", 0))

    @property
    def bytes_read(self):
        return int(getattr(self.term, "bytes_read", 0))

    @property
    def reader_started(self):
        return bool(getattr(self.term, "reader_started", False))

    @property
    def reader_error(self):
        return str(getattr(self.term, "reader_error", ""))

    def read(self, limit=65536) -> bytes:
        if self.term is not None:
            return self.term.read(limit)
        if self.master is None:
            if not self.proc or not self.proc.stdout:
                return b""
            import select

            ready, _, _ = select.select([self.proc.stdout], [], [], 0)
            return os.read(self.proc.stdout.fileno(), limit) if ready else b""
        try:
            return os.read(self.master, limit)
        except (BlockingIOError, OSError):
            return b""

    def cooked_input(self) -> bool:
        """Ждёт ли дочерний CLI построчного редактирования от терминала.

        POSIX: канонический режим (ICANON) на нашем же pty. Windows: ConPTY
        отдаёт консольному процессу уже готовую строку — проверять нечем,
        поэтому считаем ввод построчным: наш CLI всегда читает input().
        """
        if self.term is not None:
            return True
        if self.master is None:
            return True
        try:
            import termios
        except ImportError:
            return True
        try:
            attrs = termios.tcgetattr(self.master)
        except (termios.error, OSError):
            return True
        return bool(attrs[3] & termios.ICANON)

    def send(self, data: bytes):
        """Ввод копится в очереди: короткая запись и EAGAIN не теряют данные."""
        if data:
            self.pending += data
        self.flush()

    def flush(self):
        if self.term is not None:
            if self.pending:
                self.term.send(self.pending)
                self.pending = b""
            return
        if self.master is None:
            if self.proc and self.proc.stdin and self.pending:
                try:
                    self.proc.stdin.write(self.pending)
                    self.proc.stdin.flush()
                    self.pending = b""
                except OSError:
                    self.pending = b""
            return
        while self.pending:
            try:
                written = os.write(self.master, self.pending)
            except BlockingIOError:
                return
            except OSError:
                self.pending = b""
                return
            if written <= 0:
                return
            self.pending = self.pending[written:]

    def poll(self):
        if self.term is not None:
            code = self.term.poll()
            if code is not None:
                self.alive = False
                self.exit_code = code
            return code
        if self.proc is None:
            return None
        code = self.proc.poll()
        if code is not None:
            self.alive = False
            self.exit_code = code
        return code

    def interrupt(self):
        self.send(b"\x03")

    def close(self):
        """Идемпотентное закрытие: дескрипторы, ожидание, отсутствие утечек."""
        if self.term is not None:
            self.term.close()
            self.term = None
            self.pending = b""
            return
        if self.master is not None:
            try:
                os.close(self.master)
            except OSError:
                pass
            self.master = None
        if self.proc is not None:
            try:
                self.proc.wait(timeout=5)
            except Exception:
                pass
        self.pending = b""

    def _signal_child(self, sig) -> None:
        """Сигнал только своему процессу или его собственной группе.

        killpg по группе родителя убил бы само окно: группа дочернего процесса
        используется лишь когда он действительно её лидер (bootstrap/setsid).
        """
        pid = self.proc.pid
        try:
            own_group = os.getpgid(pid) == pid
        except OSError:
            own_group = False
        try:
            if own_group:
                os.killpg(pid, sig)
            else:
                self.proc.send_signal(sig)
        except OSError:
            pass

    def signal_term(self) -> None:
        """Мягкий сигнал: CLI успевает свернуть меню и подтвердить остановку."""
        if self.term is not None:
            self.term.send(b"\x03")
            return
        if not self.proc or self.proc.poll() is not None:
            return
        if os.name == "nt":
            self.proc.terminate()
        else:
            self._signal_child(signal.SIGTERM)

    def kill(self) -> None:
        """Крайняя мера, только если мягкое завершение не удалось."""
        if self.term is not None:
            self.term.kill()
            return
        if not self.proc or self.proc.poll() is not None:
            return
        if os.name == "nt":
            self.proc.kill()
        else:
            self._signal_child(signal.SIGKILL)
        try:
            self.proc.wait(timeout=5)
        except Exception:
            pass

    def terminate(self, grace=5.0, confirmed=None, menu_exit=False) -> bool:
        """Мягкое завершение с ожиданием подтверждения и эскалацией.

        confirmed — функция без аргументов: дочерний процесс сообщил, что меню
        закрыто и новых операций не будет. Возвращает True, если окно можно
        закрывать. Без подтверждения процесс, состояние и окно сохраняются:
        SIGKILL не отправляется, иначе очистка после прерывания обрывается.
        """
        if self.poll() is not None:
            self.close()
            return True
        if menu_exit and self.term is not None:
            # На Windows Ctrl+C внутри действия только прерывает операцию:
            # программа остаётся в меню. Штатный выход — пункт 0, но точную
            # команду выбирает окно по видимому приглашению, а не догадка.
            self.term.send(menu_exit)
        else:
            try:
                self.signal_term()
            except OSError:
                pass
        deadline = time.time() + grace
        while time.time() < deadline:
            if self.poll() is not None:
                self.close()
                return True
            if confirmed is not None and confirmed():
                # Меню закрыто: даём процессу штатно выйти, без SIGKILL.
                if self.term is not None:
                    self.term.send(b"0\r")
                return self._await_exit(ACK_GRACE)
            time.sleep(0.05)
        # Срок вышел без подтверждения: убивать нельзя, окно остаётся открытым.
        return False

    def _await_exit(self, timeout) -> bool:
        """Подтверждение получено: ждём выхода, затем допустима эскалация."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.poll() is not None:
                self.close()
                return True
            time.sleep(0.05)
        self.kill()
        self.close()
        return True


class App:
    def __init__(self, version: str, persist: bool = True):
        import tkinter as tk
        import tkinter.font as tkfont

        self.tk = tk
        self.persist = persist
        self.config = load_config()
        # Кегль моноширинного шрифта хранится между запусками.
        self.font_size = clamp_font(self.config.get("font_size"))
        # Сохранённый ручной выбор из прежних версий больше не действует
        # и удаляется из файла при закрытии.
        self.config.pop("theme", None)
        self.theme_name = ""
        self.system_theme_name = None
        self.system_theme_source = ""
        self._theme_watch_paused = False
        self.pal = DARK
        self.version = version
        self.root = tk.Tk()
        # Окно показывается только после определения темы и первой отрисовки,
        # иначе на тёмной системе успевает мелькнуть светлый кадр.
        self.root.withdraw()
        self.logo_scale = backing_scale(self.root)
        self.set_theme(initial=True)
        self.root.title(PRODUCT)
        geometry = self._safe_geometry(self.config.get("geometry") or "960x640")
        self.root.geometry(geometry)
        self.root.minsize(760, 520)
        self.root.configure(bg=self.pal["surface"])

        families = set(tkfont.families())
        ui = next(
            (f for f in ("SF Pro Display", "SF Pro Text", "Helvetica Neue", "Helvetica")
             if f in families), "Helvetica",
        )
        mono = next((f for f in ("SF Mono", "Menlo", "Monaco", "Courier New") if f in families), "Courier")
        self.f_title = tkfont.Font(family=ui, size=28, weight="bold")
        self.f_ver = tkfont.Font(family=ui, size=13)
        self.f_sub = tkfont.Font(family=ui, size=13)
        self.f_link = tkfont.Font(family=ui, size=12)
        self.f_link_hover = tkfont.Font(family=ui, size=12, underline=1)
        self.f_mono = tkfont.Font(family=mono, size=self.font_size)
        self.f_mono_bold = tkfont.Font(
            family=mono, size=self.font_size, weight="bold",
        )

        self.screen = Screen(30, 100)
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._reset_document_state()
        self.state_path = os.path.join(CONFIG_DIR, "state.json")
        self._tags = {}
        self._rendered = []
        self._rendered_sig = []
        self._last_size = None
        self._child_done = False
        self.session = None
        self.started_at = time.time()

        self._build()
        if self.config.get("fullscreen"):
            self.root.attributes("-fullscreen", True)
        self.root.protocol("WM_DELETE_WINDOW", self.request_close)
        self.root.bind("<Command-q>", lambda _e: self.request_close())
        self.root.bind("<F11>", lambda _e: self.toggle_fullscreen())
        self.root.bind("<Control-Command-f>", lambda _e: self.toggle_fullscreen())
        self.root.bind("<<ThemeChanged>>", lambda _e: self._watch_system_theme(once=True))
        self.root.deiconify()
        self.root.after(30, self._start_when_ready)
        self.root.after(3000, self._watch_system_theme)

    def _hover_enter(self, _event=None):
        # Палитра берётся в момент события: после смены темы ОС цвета уже другие.
        self.link.configure(fg=self.pal["text"], font=self.f_link_hover)

    def _hover_leave(self, _event=None):
        self.link.configure(fg=self.pal["accent"], font=self.f_link)

    def _safe_geometry(self, geometry: str) -> str:
        """Сохранённая геометрия приводится к текущему экрану: после отключения
        внешнего монитора окно не должно оказаться вне видимой области."""
        try:
            size, x, y = geometry.replace("+-", "+ -").split("+")
        except ValueError:
            return "960x640"
        try:
            width, height = (int(v) for v in size.split("x"))
            left, top = int(x), int(y)
        except ValueError:
            return "960x640"
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        width = max(760, min(width, screen_w))
        height = max(520, min(height, screen_h))
        left = max(0, min(left, screen_w - width))
        top = max(0, min(top, screen_h - height))
        return f"{width}x{height}+{left}+{top}"

    # ------------------------------------------------------------------ тема
    def detect_theme(self) -> tuple[str, str]:
        """Тема ОС и источник сведений о ней (см. detect_system_theme)."""
        tk_call = None
        if sys.platform == "darwin":
            tk_call = self.root.tk.call
        theme, source = detect_system_theme(tk_call=tk_call)
        self.system_theme_source = source
        if theme is None:
            # Среда не сообщила оформление: светлая тема как безопасный выбор,
            # источник показывается в отчёте и подсказке.
            self.system_theme_source = source + "+default-light"
            return "light", self.system_theme_source
        return theme, source

    def system_theme(self) -> str:
        theme, source = self.detect_theme()
        self.system_theme_name = theme
        self.system_theme_source = source
        return theme

    def set_theme(self, initial: bool = False) -> None:
        """Единственный источник оформления — системная тема ОС."""
        theme = self.system_theme()
        if theme == self.theme_name:
            return
        previous_name, previous_pal = self.theme_name, self.pal
        self.theme_name = theme
        self.pal = DARK if theme == "dark" else LIGHT
        if initial:
            return
        try:
            self._apply_theme()
        except Exception:
            # Откат состояния: иначе следующий опрос увидит «ту же» тему,
            # выйдет по раннему возврату и недокрашенное окно останется.
            self.theme_name, self.pal = previous_name, previous_pal
            raise

    def _swap_logo(self, tk):
        """Меняет значок и освобождает предыдущий кадр в Tk."""
        old = getattr(self, "photo", None)
        if old is not None:
            try:
                _tk_call(tk, "image", "delete", str(old))
            except Exception:
                pass
        return logo_image(tk, self.theme_name, self.logo_scale, master=self.root)

    def _apply_theme(self) -> None:
        pal = self.pal
        self.root.configure(bg=pal["surface"])
        self.photo = self._swap_logo(self.tk)
        self.logo.configure(image=self.photo, bg=pal["surface"])
        for widget in (self.head, self.title.master, self.title.master.master):
            widget.configure(bg=pal["surface"])
        self.title.configure(bg=pal["surface"], fg=pal["text"])
        self.ver.configure(bg=pal["surface"], fg=pal["dim"])
        self.sub.configure(bg=pal["surface"], fg=pal["dim"])
        self.link.configure(bg=pal["surface"], fg=pal["accent"])
        self.body.configure(bg=pal["console"])
        self.separator.configure(bg=pal["border"])
        self.text.configure(
            bg=pal["console"], fg=pal["text"],
            selectbackground=pal["accent"], insertbackground=pal["text"],
        )
        self.scroll_col.configure(bg=pal["console"])
        self.thumb.configure(bg=pal["dim"])
        self.footer.configure(bg=pal["console"])
        self.hint.configure(bg=pal["console"], fg=pal["dim"])
        self._tags.clear()
        self._rendered = []
        self._rendered_sig = []
        self._render()

    # ------------------------------------------------------------------ вид
    def _build(self):
        tk = self.tk
        pal = self.pal

        self.head = tk.Frame(self.root, bg=pal["surface"])
        self.head.pack(fill="x", padx=HEADER_PADX, pady=(14, 12))

        self.photo = self._swap_logo(tk)
        self.logo = tk.Label(self.head, image=self.photo, bg=pal["surface"], bd=0)
        self.logo.pack(side="left", padx=(0, 16))

        col = tk.Frame(self.head, bg=pal["surface"])
        col.pack(side="left", fill="x", expand=True)

        row = tk.Frame(col, bg=pal["surface"])
        row.pack(anchor="w")
        self.title = tk.Label(row, text=PRODUCT, font=self.f_title, bg=pal["surface"], fg=pal["text"])
        self.title.pack(side="left")
        self.ver = tk.Label(row, text=f"v{self.version}", font=self.f_ver, bg=pal["surface"], fg=pal["dim"])
        self.ver.pack(side="left", padx=(10, 0), pady=(9, 0))

        self.sub = tk.Label(col, text=SUBTITLE, font=self.f_sub, bg=pal["surface"], fg=pal["dim"])
        self.sub.pack(anchor="w", pady=(0, 3))

        self.link = tk.Label(
            col, text=GITHUB_URL, font=self.f_link,
            bg=pal["surface"], fg=pal["accent"], cursor="hand2",
        )
        self.link.pack(anchor="w")
        self.link.bind("<Button-1>", lambda _e: webbrowser.open(GITHUB_URL))
        self.link.bind("<Enter>", self._hover_enter)
        self.link.bind("<Leave>", self._hover_leave)

        self.separator = tk.Frame(self.root, bg=pal["border"], height=1)
        self.separator.pack(fill="x")

        self.footer = tk.Frame(self.root, bg=pal["console"])
        self.footer.pack(side="bottom", fill="x", padx=16, pady=(0, 10))
        self.hint = tk.Label(
            self.footer, text=hint_text(), font=self.f_link,
            bg=pal["console"], fg=pal["dim"], anchor="w", justify="left",
        )
        self.hint.pack(side="left", fill="x", expand=True)

        self.body = body = tk.Frame(self.root, bg=pal["console"])
        body.pack(fill="both", expand=True)

        self.text = tk.Text(
            body, bg=pal["console"], fg=pal["text"], font=self.f_mono,
            bd=0, highlightthickness=0, padx=16, pady=14, wrap="none",
            insertwidth=2, insertbackground=pal["text"], insertontime=60000,
            insertofftime=0, cursor="xterm", takefocus=1,
            selectbackground=pal["accent"], selectforeground="#ffffff",
        )
        self.scroll_col = tk.Frame(body, bg=pal["console"], width=SCROLL_TRACK, cursor="arrow")
        self.scroll_col.pack(side="right", fill="y")
        self.scroll_col.pack_propagate(False)
        self.thumb = tk.Frame(self.scroll_col, bg=pal["dim"], width=SCROLL_THUMB, bd=0,
                              cursor="arrow")
        for widget in (self.scroll_col, self.thumb):
            widget.bind("<Button-1>", self._on_bar_click)
            widget.bind("<B1-Motion>", self._on_bar_drag)
            widget.bind("<ButtonRelease-1>", self._on_bar_release)
        self.text.pack(side="left", fill="both", expand=True)
        self.text.bind("<Key>", self._on_key)
        self._bind_wheel(self.text)
        # Колесо над полосой и над остальным окном должно крутить тот же журнал,
        # иначе прокрутка «не работает», если курсор не над текстом.
        for widget in (self.scroll_col, self.thumb):
            self._bind_wheel(widget)
        self._bind_wheel(self.root)
        self.text.bind("<Configure>", lambda _e: self._sync_size())
        self.text.bind("<Command-c>", self._copy)
        self.text.bind("<Control-c>", self._ctrl_c)
        self.text.bind("<Command-a>", self._select_all)
        self.text.bind("<Command-v>", self._paste)
        self.text.bind("<Control-Shift-v>", self._paste)
        self.text.bind("<Button-1>", lambda _e: self.text.focus_set(), add="+")
        self._bind_zoom()
        self.text.focus_set()

    # ------------------------------------------------------------- масштаб
    def _bind_zoom(self):
        """Стандартные сочетания масштабирования: и на окне, и в консоли.

        Привязки на самом Text специфичнее `<Key>`, поэтому зум не уходит
        дочернему CLI как ввод.
        """
        zoom_in = ("plus", "equal", "KP_Add", "Shift-plus", "Shift-equal")
        zoom_out = ("minus", "KP_Subtract", "Shift-minus")
        for widget in (self.root, self.text):
            for mod in ("Command", "Control"):
                for key in zoom_in:
                    widget.bind(f"<{mod}-{key}>", lambda _e: self._zoom(1))
                for key in zoom_out:
                    widget.bind(f"<{mod}-{key}>", lambda _e: self._zoom(-1))
                widget.bind(f"<{mod}-0>", lambda _e: self.set_font_size(FONT_DEFAULT))
                widget.bind(f"<{mod}-KP_0>", lambda _e: self.set_font_size(FONT_DEFAULT))
                widget.bind(f"<{mod}-MouseWheel>", self._zoom_wheel)
                try:
                    widget.bind(f"<{mod}-TouchpadScroll>",
                                lambda e: self._zoom_wheel(e, "<TouchpadScroll>"))
                except self.tk.TclError:
                    pass
                widget.bind(f"<{mod}-Button-4>", lambda _e: self._zoom(1))
                widget.bind(f"<{mod}-Button-5>", lambda _e: self._zoom(-1))

    def _zoom(self, delta):
        return self.set_font_size(self.font_size + delta)

    @staticmethod
    def _touchpad_dy(delta: int) -> int:
        """Вертикальное смещение точного жеста: Tk упаковывает dxdy в %D."""
        dy = delta & 0xFFFF
        return dy - 0x10000 if dy >= 0x8000 else dy

    def _zoom_wheel(self, event, sequence: str = "<MouseWheel>"):
        """Масштаб колесом: вид события задан привязкой, а не угадан по величине."""
        delta = int(getattr(event, "delta", 0) or 0)
        if sequence == "<TouchpadScroll>":
            delta = self._touchpad_dy(delta)
        if delta == 0:
            return "break"
        self._zoom(1 if delta > 0 else -1)
        return "break"

    def set_font_size(self, size):
        """Новый кегль: шрифты, геометрия, переносы, курсор и прокрутка заново."""
        size = clamp_font(size)
        if size == self.font_size:
            return "break"
        self.font_size = size
        for font in (self.f_mono, self.f_mono_bold):
            font.configure(size=size)
        self.config["font_size"] = size
        # Ширина знакоместа изменилась: пересчёт колонок, строк и содержимого.
        self._last_size = None
        self._rendered = []
        self._rendered_sig = []
        if self._doc_anchor is None:
            self.offset = 0
        self._sync_size()
        self._reanchor()
        self._render()
        self._place_caret()
        self._update_scrollbar()
        return "break"

    # ------------------------------------------------------- дочерний процесс
    def _start_when_ready(self):
        if self._last_size is None:
            self.root.after(30, self._start_when_ready)
            return
        env = dict(os.environ)
        env.update({
            "TERM": "xterm-256color", "COLORTERM": "truecolor",
            "PYTHONUNBUFFERED": "1", "CS_GUI": "1",
        })
        cols, rows = self._last_size
        self.screen.resize(rows, cols)
        self.state_token = f"{os.getpid()}-{int(time.time() * 1000)}"
        state_path = os.path.join(CONFIG_DIR, f"state-{self.state_token}.json")
        env["CS_STATE_FILE"] = state_path
        env["CS_STATE_TOKEN"] = self.state_token
        self.state_path = state_path
        self._write_own_state(None)
        if os.name == "nt":
            # ConPTY запускает консольный бинарник: окно консолью быть не может.
            if FROZEN:
                cli = os.path.join(os.path.dirname(sys.executable),
                                   "CarrierSelector-cli.exe")
                command = [cli if os.path.exists(cli) else sys.executable,
                           "--cs-cli"]
            else:
                command = [sys.executable, os.path.join(HERE, "launcher.py"),
                           "--cs-cli"]
        elif FROZEN:
            command = [sys.executable, "--bootstrap"]
        else:
            command = [sys.executable, os.path.join(HERE, "launcher.py"),
                       "--bootstrap"]
        try:
            self.session = PtySession(command, env, cols, rows)
        except InputSetupError as exc:
            # Ошибку подготовки терминала видно в журнале: без неё программа
            # молча работала бы с байтовым стиранием и отказывала бы в подтверждении.
            self._child_done = True
            self._feed(f"\n\x1b[2m[CLI не запущен: {exc}]\x1b[0m\n")
            self._render()
            return
        self.startup_ms = int((time.time() - self.started_at) * 1000)
        self.root.after(16, self._pump)

    # ------------------------------------------- удержание места в документе
    def _reset_document_state(self) -> None:
        """Начальное состояние удержания вида: один источник правды для окна и тестов."""
        self.offset = 0
        # Накопленный дробный остаток прокрутки: точные смещения трекпада
        # меньше строки не должны теряться между событиями.
        self._wheel_rest = 0.0
        # Точка захвата указателя полосы: сохраняется на весь проход перетаскивания.
        self._bar_grab = None
        # Что сообщила последняя перестройка экрана о строке чтения: новый
        # номер, None (вытеснена) или _NO_REFLOW, если перестройки не было.
        # Перенос и обрезка истории пересчитывают номера, и только сама
        # перестройка знает, где очутилась выбранная строка.
        self._reflow_row = _NO_REFLOW
        # Верхняя строка, которую окно держит на месте: индекс в history+grid,
        # а не число строк от хвоста, иначе якорь уезжает при новом выводе.
        self._doc_anchor = None
        self._anchor_is_help = False
        # Сколько строк уже вытеснено из истории на момент установки якоря:
        # по этой разнице индекс якоря пересчитывается сам.
        self._anchor_evicted = 0
        # Абсолютная позиция самой новой уже учтённой справки: она только
        # растёт, поэтому отличает новое вхождение даже когда старое
        # одновременно уходит из окна поиска.
        self._help_mark = -1
        self._decode_tail = ""
        self._scan_pending = False
        # Значение screen.evicted на прошлом разборе окна: вытеснение
        # уменьшает число видимых заголовков, и это надо заметить.
        self._scan_evicted = 0

    @staticmethod
    def _row_text(row) -> str:
        return "".join(cell.ch or " " for cell in row if not getattr(cell, "cont", False)).rstrip()

    @staticmethod
    def _squash(text: str) -> str:
        """Текст без пробелов: перенос строки не должен прятать заголовок.

        Screen переносит строку по колонкам и обрезает хвостовые пробелы,
        поэтому при узком окне заголовок распадается на несколько строк и может
        потерять пробел на границе. Сравнение без пробелов устойчиво к обоим
        случаям, а сам поток вывода и его разметка не меняются.
        """
        return "".join(ch for ch in text if not ch.isspace())

    def _screen_rows(self) -> list:
        return self.screen.history + self.screen.grid

    def _scan_headings(self) -> tuple[list[int], bool]:
        """Начала полных заголовков в окне и признак недописанного заголовка.

        Поиск идёт по тексту без пробелов: при узком окне Screen переносит
        заголовок на несколько строк и теряет пробел на границе переноса.
        Позиция в склейке переводится в номер первой физической строки.
        """
        total = self._screen_rows()
        base = max(0, len(total) - _DOC_SCAN_ROWS)
        rows = [self._squash(self._row_text(row)) for row in total[base:]]
        flat = "".join(rows)
        starts: list[int] = []
        incomplete = False
        for heading in DOC_HEADINGS:
            needle = self._squash(heading)
            position = flat.find(needle)
            while position >= 0:
                consumed = 0
                for index, row in enumerate(rows):
                    consumed += len(row)
                    if position < consumed:
                        starts.append(base + index)
                        break
                position = flat.find(needle, position + len(needle))
            for size in range(min(len(needle) - 1, len(flat)), _DOC_MIN_PREFIX - 1, -1):
                if needle.startswith(flat[-size:]):
                    incomplete = True
                    break
        return sorted(set(starts)), incomplete

    def _heading_starting_at(self, index: int) -> bool:
        """По этой строке действительно начинается полный заголовок документа."""
        total = self._screen_rows()
        if not 0 <= index < len(total):
            return False
        for heading in DOC_HEADINGS:
            needle = self._squash(heading)
            text = ""
            row = index
            while row < len(total) and len(text) < len(needle):
                text += self._squash(self._row_text(total[row]))
                row += 1
            if text.startswith(needle):
                return True
        return False

    def _find_heading(self) -> int:
        """Самое новое полное вхождение заголовка, иначе -1."""
        starts, _ = self._scan_headings()
        return starts[-1] if starts else -1

    def _set_anchor(self, index: int, *, is_help: bool) -> None:
        self._doc_anchor = index
        self._anchor_is_help = is_help
        self._anchor_evicted = self.screen.evicted

    def _feed(self, text: str) -> None:
        """Пишет вывод CLI в экран, удерживая начало длинного документа сверху.

        Якорь ставится по появлению заголовка справки, а не по числу строк или
        размеру порции: разбиение вывода на куски и задержки транспорта не
        меняют итоговое положение окна. Полнота текста и прокрутка не
        затрагиваются.
        """
        self.screen.feed(text)
        probe = self._decode_tail + text
        self._decode_tail = probe[-64:]
        self._sync_help_anchor(probe)

    def _sync_help_anchor(self, probe: str) -> None:
        """Каждое открытие справки получает собственный якорь начала документа.

        Вхождение распознаётся по абсолютной позиции самой новой полной
        справки, а не по числу заголовков в окне: старое вхождение может уйти
        из окна одновременно с появлением нового, и счётчик этого не заметит.
        Недописанный заголовок не удовлетворяется прежним полным, поэтому
        разбиение вывода на куски не меняет выбранную справку.
        """
        evicted = self.screen.evicted != self._scan_evicted
        if not (self._scan_pending or evicted
                or any(marker in probe for marker in DOC_MARKERS)):
            return
        starts, incomplete = self._scan_headings()
        self._scan_pending = incomplete
        self._scan_evicted = self.screen.evicted
        if not starts:
            return
        newest = self.screen.evicted + starts[-1]
        fresh = newest > self._help_mark
        self._help_mark = max(self._help_mark, newest)
        if not fresh:
            return
        if self._doc_anchor is not None and not self._anchor_is_help:
            return  # пользователь читает историю: его место не перехватывается
        self._set_anchor(starts[-1], is_help=True)

    def _sync_anchor(self) -> None:
        """Пересчитывает якорь по уже случившемуся вытеснению истории.

        Строка чтения задана номером в history+grid, а вытеснение сдвигает все
        номера. Пересчёт делается до любой работы с номером, иначе устаревший
        номер уедет в перестройку экрана.
        """
        if self._doc_anchor is None:
            return
        shift = self.screen.evicted - self._anchor_evicted
        if shift:
            # Вытеснение истории сдвигает индексы ровно на число выброшенных строк.
            self._doc_anchor -= shift
            self._anchor_evicted = self.screen.evicted

    def _apply_anchor(self) -> None:
        """Держит выбранную строку на месте, пока снизу приходят новые строки."""
        self._sync_anchor()
        if self._doc_anchor is None:
            return
        if self._doc_anchor < 0:
            if self._anchor_is_help:
                self._follow_tail()  # заголовок вытеснен: показываем живой хвост
                return
            # Строка читателя вытеснена: остаётся ближайшее доступное начало.
            self._set_anchor(0, is_help=False)
        if self._anchor_is_help and not self._heading_starting_at(self._doc_anchor):
            index = self._find_heading()
            if index < 0:
                self._follow_tail()
                return
            self._set_anchor(index, is_help=True)
        self.offset = max(0, min(len(self.screen.history),
                                 len(self.screen.history) - self._doc_anchor))

    def _pin_reading(self, offset: int) -> None:
        """Позиция чтения задаётся пользователем и держится по строке, а не по счёту."""
        if offset <= 0:
            self._follow_tail()
            return
        self.offset = offset
        self._set_anchor(max(0, len(self.screen.history) - offset), is_help=False)

    def _follow_tail(self) -> None:
        """Живой режим: внизу снова хвост вывода, якорь снят."""
        self._doc_anchor = None
        self._anchor_is_help = False
        self._scan_pending = False
        self.offset = 0

    def _reanchor(self) -> None:
        """После пересчёта строк якорь берётся из самой перестройки экрана."""
        mapped = self._reflow_row
        self._reflow_row = _NO_REFLOW
        if self._doc_anchor is None:
            self._refresh_help_mark()
            return
        if not self._anchor_is_help:
            if mapped is _NO_REFLOW:
                # Перестройки не было: номер строки чтения не менялся.
                self._apply_anchor()
                self._refresh_help_mark()
                return
            # Новый номер строки чтения сообщил сам пересчёт: он единственный
            # знает, как перенос и обрезка истории переставили строки.
            if mapped is None:
                # Строка читателя вытеснена: показываем самое старое из доступного.
                mapped = 0
            self._set_anchor(mapped, is_help=False)
            self._apply_anchor()
            self._refresh_help_mark()
            return
        index = self._find_heading()
        if index < 0:
            self._follow_tail()
            return
        self._set_anchor(index, is_help=True)
        self._apply_anchor()
        self._refresh_help_mark()

    def _refresh_help_mark(self) -> None:
        """Пересчёт строк меняет абсолютные позиции: база обновляется молча.

        Это не новое событие вывода — вид и якорь не меняются, иначе смена
        ширины окна или кегля открывала бы справку заново.
        """
        starts, _ = self._scan_headings()
        if starts:
            self._help_mark = self.screen.evicted + starts[-1]

    def _pump(self):
        """Обмен с CLI не должен останавливаться из-за сбоя одной отрисовки."""
        try:
            self._pump_once()
        except Exception as exc:  # noqa: BLE001 - журнал важнее отдельного кадра
            self._pump_error(exc)
        else:
            self._pump_failures = 0
        finally:
            if self._window_alive():
                try:
                    self.root.after(16, self._pump)
                except Exception:  # noqa: BLE001 - окно закрывается
                    pass

    def _pump_once(self):
        if self.session is not None:
            self.session.flush()
        if self.session is None:
            return
        data = self.session.read()
        if data:
            self._feed(self.decoder.decode(data))
        if self.screen.dirty:
            self._render()
        if not self._child_done and self.session.poll() is not None:
            self._child_done = True
            self._child_exit_code = self.session.exit_code
            self._feed(f"\n\x1b[2m[процесс завершён, код {self.session.exit_code}]\x1b[0m\n")
            self._render()
            # Отметка уже в журнале: только теперь отчёт может считать выход
            # наблюдённым (флаг _child_done ставится до вставки текста).
            self._child_report_ready = True

    def _pump_error(self, exc):
        """Сбой кадра: полная перерисовка на следующем шаге и запись в stderr.

        `_render()` очищает `dirty` в начале, поэтому после исключения кадр
        иначе считался бы нарисованным. Кэш тегов и подписей мог остаться в
        промежуточном состоянии — сбрасываем его, чтобы следующий проход
        перерисовал журнал целиком.
        """
        self._pump_failures = getattr(self, "_pump_failures", 0) + 1
        self._rendered = []
        self._rendered_sig = []
        self.screen.dirty = True
        if self._pump_failures in (1, 10, 100):
            print(f"журнал: сбой обработки кадра ({exc})", file=sys.stderr, flush=True)

    def _window_alive(self):
        try:
            return bool(self.root.winfo_exists())
        except Exception:  # noqa: BLE001 - окно уже уничтожено
            return False

    # ------------------------------------------------------------- отрисовка
    def _tag_for(self, style):
        if not style:
            return None
        key = tuple(sorted(style.items()))
        tag = self._tags.get(key)
        if tag:
            return tag
        pal = self.pal
        surface = _hex_rgb(pal["console"])
        fg_rgb = self._resolve_color(style.get("fg"), pal) or _hex_rgb(pal["text"])
        bg_rgb = self._resolve_color(style.get("bg"), pal)
        owns_bg = bg_rgb is not None
        if style.get("reverse"):
            fg_rgb, bg_rgb = (bg_rgb or surface), fg_rgb
            owns_bg = True
        if style.get("dim"):
            # Тусклый текст сначала смешивается с фактическим фоном, затем пара
            # проверяется на контраст: иначе проверка обходится.
            fg_rgb = _mix(fg_rgb, bg_rgb or surface, 0.45)
        base = bg_rgb or surface
        fg_rgb, base = adapt_pair(fg_rgb, base, self.theme_name, owns_background=owns_bg)
        fg = "#%02x%02x%02x" % fg_rgb
        bg = "#%02x%02x%02x" % base if owns_bg else None
        tag = f"s{len(self._tags)}"
        self.text.tag_configure(
            tag, foreground=fg, background=bg or pal["console"],
            font=self.f_mono_bold if style.get("bold") else self.f_mono,
            underline=bool(style.get("underline")),
            overstrike=bool(style.get("strike")),
        )
        self._tags[key] = tag
        return tag

    def _resolve_color(self, raw, pal):
        """Цвет из стиля ANSI/truecolor приводится к RGB без подгонки темы."""
        if not raw:
            return None
        if raw[0] == "ansi":
            return _hex_rgb(xterm_color(raw[1], pal))
        return tuple(raw[1:])

    def _row_tags(self, index: int, spans) -> None:
        start = f"{index + 1}.0"
        for a, b, style in spans:
            tag = self._tag_for(style)
            if tag is None or b <= a:
                continue
            self.text.tag_add(tag, f"{start}+{a}c", f"{start}+{b}c")

    def _row_line(self, index: int, line: str, spans) -> None:
        """Перезаписывает одну строку виджета вместе с её тегами.

        Перенос строки не удаляется: иначе соседняя строка склеивается с этой,
        а следующий insert попадает в чужую строку — так терялись переводы
        строк после повторного вывода меню.
        """
        start = f"{index + 1}.0"
        self.text.delete(start, f"{index + 1}.end")
        self.text.insert(start, line)
        self._row_tags(index, spans)

    def _write_rows(self, lines) -> None:
        """Полная перезапись журнала одним куском: строки всегда целые."""
        self.text.delete("1.0", "end")
        self.text.insert("1.0", self._canonical_body([line for line, _ in lines]))
        for index, (_line, spans) in enumerate(lines):
            self._row_tags(index, spans)

    def _widget_text(self) -> str:
        """Полный текст виджета: без обрезки лишних строк."""
        return self.text.get("1.0", "end-1c")

    def _widget_body(self):
        """Строки виджета как они есть, без завершающей пустой строки."""
        body = self._widget_text()
        if not body:
            return []
        return body.split("\n")[:-1] if body.endswith("\n") else body.split("\n")

    @staticmethod
    def _canonical_body(rows) -> str:
        return "\n".join(rows) + "\n" if rows else ""

    def _widget_matches(self, rows) -> bool:
        """Совпадает ли весь текст виджета с экраном, включая лишние строки."""
        return self._widget_text() == self._canonical_body(list(rows))

    @staticmethod
    def _signature(line: str, spans) -> str:
        """Текст плюс цвета: смена цвета без смены текста тоже требует перерисовки."""
        parts = [line]
        for a, b, style in spans:
            parts.append(f"{a}:{b}:{sorted(style.items()) if style else ''}")
        return "|".join(parts)

    def _render(self):
        """Обновляет изменившиеся строки на их месте, не перестраивая буфер."""
        self.screen.dirty = False
        self._apply_anchor()
        lines = self.screen.visible_lines(self.offset)
        fresh = [line for line, _ in lines]
        signatures = [self._signature(line, spans) for line, spans in lines]
        text = self.text
        text.configure(state="normal")
        written = False
        try:
            self._write_changes(lines, fresh, signatures)
            written = True
        finally:
            # Состояние возвращается даже при сбое: иначе окно остаётся редактируемым.
            text.configure(state="disabled")
            self._rendered = fresh
            # Подписи фиксируются только после успешной записи: иначе неполные
            # теги выглядели бы как готовое окно и следующая отрисовка их пропустила.
            self._rendered_sig = signatures if written else []
            self._update_scrollbar()
            if self.offset == 0:
                text.see("end")
            else:
                # Классовые привязки Tk умеют двигать yview самого виджета; в режиме
                # чтения это рассинхронизировало бы окно с моделью.
                text.yview_moveto(0.0)
            self._place_caret()

    def _write_changes(self, lines, fresh, signatures) -> None:
        old = self._rendered_sig
        clean = self._widget_matches(fresh)
        # Совпадения подписей мало: виджет мог накопить текст прошлой отрисовки.
        if signatures == old and clean:
            return
        if not old or len(fresh) != len(self._rendered) or not clean:
            self._write_rows(lines)
        else:
            start = 0
            limit = len(signatures)
            while start < limit and old[start] == signatures[start]:
                start += 1
            end_new = limit
            while end_new > start and old[end_new - 1] == signatures[end_new - 1]:
                end_new -= 1
            for index in range(start, end_new):
                line, spans = lines[index]
                self._row_line(index, line, spans)
        if not self._widget_matches(fresh):
            # Любое расхождение после записи (лишние строки, смещение) лечится
            # полной перезаписью блока.
            self._write_rows(lines)

    # ---------------------------------------------------------- прокрутка
    # Единственная формула геометрии полосы: ею же пользуется отрисовка
    # указателя, и обратное преобразование координаты в смещение. Расхождение
    # этих двух путей давало скачок при захвате указателя.
    @property
    def windowing(self) -> str:
        """Платформа Tk: от неё зависят единицы события прокрутки."""
        try:
            return str(self.root.tk.call("tk", "windowingsystem"))
        except Exception:
            return ""

    def _bar_metrics(self):
        """Геометрия полосы: total — сколько строк всего, height — высота дорожки.

        Верхняя строка окна читается как (history - offset) из history строк,
        поэтому доля берётся по history, а ход указателя — по height минус его
        собственная высота. Оба конца дорожки достигаются ровно.
        """
        total = max(1, len(self.screen.history) + self.screen.rows)
        height = max(1, self.scroll_col.winfo_height())
        visible = min(1.0, self.screen.rows / total)
        thumb_px = min(float(height), max(SCROLL_MIN_THUMB, visible * height))
        travel = max(1.0, height - thumb_px)
        top = (len(self.screen.history) - self.offset) / max(1, len(self.screen.history))
        return total, height, thumb_px, travel, top

    def _bar_thumb_top(self) -> float:
        _, _, _, travel, top = self._bar_metrics()
        return max(0.0, min(1.0, top)) * travel

    def _bar_offset_from_thumb_top(self, thumb_top: float) -> int:
        _, _, _, travel, _ = self._bar_metrics()
        rows = len(self.screen.history)
        top = max(0.0, min(1.0, thumb_top / travel))
        offset = int(round(rows * (1.0 - top)))
        return max(0, min(rows, offset))

    def _update_scrollbar(self):
        """Указатель прокрутки: тонкий, но с рабочей геометрией и захватом."""
        total, height, thumb_px, _, _ = self._bar_metrics()
        if total <= self.screen.rows:
            self.thumb.place_forget()
            return
        self.thumb.place(
            relx=1.0, x=-(SCROLL_TRACK + SCROLL_THUMB) // 2, y=self._bar_thumb_top(),
            width=SCROLL_THUMB, height=max(1, int(thumb_px)), anchor="nw",
        )

    def _bar_pointer_y(self, event=None) -> int:
        """Координата указателя в дорожке: из события, а не из системного курсора.

        Событие над указателем приходит в его координатах, поэтому высота самого
        указателя прибавляется: иначе точка захвата считается от чужого начала.
        """
        if event is None:
            return self.scroll_col.winfo_pointery() - self.scroll_col.winfo_rooty()
        if event.widget is self.thumb:
            return event.y + self.thumb.winfo_y()
        return event.y

    def _on_bar_click(self, event):
        total, height, thumb_px, _, _ = self._bar_metrics()
        if total <= self.screen.rows:
            return "break"
        if event.widget is self.thumb:
            # Захват за указатель: точка внутри указателя сохраняется весь проход,
            # иначе указатель прыгает под курсор в первый же пиксель движения.
            top = self._bar_thumb_top()
            self._bar_grab = max(0, self._bar_pointer_y(event) - top)
            return "break"
        self._bar_grab = None
        y = self._bar_pointer_y(event)
        top = self._bar_thumb_top()
        if top <= y <= top + thumb_px:
            self._bar_grab = y - top
            return "break"
        # Клик по дорожке — страница в сторону нажатия, без телепорта указателя.
        self._page(1 if y < top else -1)
        return "break"

    def _on_bar_drag(self, event):
        if self._bar_grab is None:
            # Движение без захвата (после клика по дорожке) не тянет указатель.
            return "break"
        target = self._bar_pointer_y(event) - self._bar_grab
        self._pin_reading(self._bar_offset_from_thumb_top(target))
        self._force_render()
        return "break"

    def _on_bar_release(self, _event):
        self._bar_grab = None
        return "break"

    def _scroll_cmd(self, *args):
        """Адаптер стандартных команд Tk: положительное смещение — к хвосту."""
        if not args:
            return
        if args[0] == "moveto":
            self._pin_reading(self._bar_offset_from_thumb_top(float(args[1]) * self._bar_metrics()[3]))
            self._force_render()
        elif args[0] == "scroll":
            amount = int(args[1])
            unit = args[2] if len(args) > 2 else "units"
            # В Tk положительное число — вниз, к более новым строкам: offset падает.
            if unit == "pages":
                self._scroll_by(-amount * max(1, self.screen.rows - 2))
            else:
                self._scroll_by(-amount * WHEEL_ROWS_PER_DETENT)

    def _wheel_rows(self, event, sequence: str) -> float:
        """Перевод события прокрутки в строки с учётом платформы и единиц."""
        delta = int(getattr(event, "delta", 0) or 0)
        if delta == 0:
            return 0.0
        if sequence == "<TouchpadScroll>":
            # Tk 9 на macOS упаковывает точные смещения как dxdy: младшие 16 бит — Y.
            dy = self._touchpad_dy(delta)
            if dy == 0:
                return 0.0
            try:
                scale = float(self.root.tk.call("tk", "scaling"))
            except Exception:
                scale = 1.0
            pixels = -dy * scale * 0.75
            line = max(1, self.f_mono.metrics("linespace"))
            return -pixels / line
        if self.windowing == "aqua":
            return delta * WHEEL_ROWS_PER_DETENT
        # Windows и X11 сообщают дискретные щелчки (120 = один щелчок).
        return delta / 120.0 * WHEEL_ROWS_PER_DETENT

    def _on_wheel(self, event, sequence="<MouseWheel>"):
        # Политика модификаторов решается в первой же точке потребления:
        # Ctrl/Cmd-колесо — масштаб, а не прокрутка, на любой цели.
        state = int(getattr(event, "state", 0) or 0)
        zoom_mask = 0x0004 | (0x0008 if self.windowing == "aqua" else 0)
        if state & zoom_mask:
            return self._zoom_wheel(event, sequence)
        rows = self._wheel_rows(event, sequence)
        if rows:
            self._wheel_rest += rows
            step = int(self._wheel_rest)
            if step:
                self._wheel_rest -= step
                self._scroll_by(step)
        return "break"

    def _on_wheel_x11(self, step):
        def handler(_event):
            self._scroll_by(step)
            return "break"
        return handler

    def _bind_wheel(self, widget):
        """Колесо и точные жесты на виджете; модификаторы уходят масштабу.

        <TouchpadScroll> есть только в Tk 9 и только на macOS: на Tk 8.6
        привязка к неизвестному событию — ошибка TclError, поэтому она
        проверяется отдельно и не мешает остальным привязкам.
        """
        widget.bind("<MouseWheel>", self._on_wheel)
        try:
            widget.bind("<TouchpadScroll>", lambda e: self._on_wheel(e, "<TouchpadScroll>"))
        except self.tk.TclError:
            pass
        widget.bind("<Button-4>", self._on_wheel_x11(WHEEL_ROWS_PER_DETENT))
        widget.bind("<Button-5>", self._on_wheel_x11(-WHEEL_ROWS_PER_DETENT))
        for mod in ("Command", "Control"):
            widget.bind(f"<{mod}-MouseWheel>", self._zoom_wheel)
            try:
                widget.bind(f"<{mod}-TouchpadScroll>",
                            lambda e: self._zoom_wheel(e, "<TouchpadScroll>"))
            except self.tk.TclError:
                pass
        for mod in ("Command", "Control"):
            widget.bind(f"<{mod}-Button-4>", lambda _e: self._zoom(1))
            widget.bind(f"<{mod}-Button-5>", lambda _e: self._zoom(-1))

    def _page(self, direction: int):
        self._scroll_by(direction * max(1, self.screen.rows - 2))

    def _scroll_by(self, rows: int):
        """Единственная точка изменения смещения: положительное — к старым строкам."""
        if not rows:
            return
        self._pin_reading(max(0, min(len(self.screen.history), self.offset + rows)))
        self._force_render()

    def _force_render(self):
        self._rendered_sig = []
        self._render()

    # --------------------------------------------------------------- ввод
    def _ctrl_c(self, _event=None):
        """Ctrl+C без выделения — прерывание операции, с выделением — копирование."""
        try:
            self.text.get("sel.first", "sel.last")
        except self.tk.TclError:
            return self._interrupt()
        return self._copy()

    def _copy(self, _event=None):
        try:
            data = self.text.get("sel.first", "sel.last")
        except self.tk.TclError:
            return "break"
        self.root.clipboard_clear()
        self.root.clipboard_append(data)
        return "break"

    def _select_all(self, _event=None):
        self.text.tag_add("sel", "1.0", "end-1c")
        return "break"

    def _submit(self, payload: str):
        if self.session is None:
            return
        self.session.send(payload.encode("utf-8") + b"\r")
        self._follow_tail()

    def _caret_text_index(self, cells, column: int) -> int:
        """Столбец терминала → индекс символа в строке журнала.

        Продолжение широкого символа и объединённые знаки не занимают отдельной
        ячейки текста, поэтому номер столбца и индекс в Text совпадают только
        для ASCII: считать нужно по самим ячейкам.
        """
        width = 0
        index = 0
        for cell in cells or ():
            if getattr(cell, "cont", False):
                continue
            if width >= column:
                break
            ch = cell.ch or " "
            width += max(1, self.screen._char_width(ch[0]))
            index += len(ch)
        return index

    def _restore_focus(self) -> None:
        """Фокус возвращается журналу, только если окно активно.

        Другого поля ввода в окне нет, поэтому перехват фокуса безопасен:
        неактивное окно фокус не забирает.
        """
        try:
            if self.text.focus_get() is self.text:
                return
            if self.root.focus_displayof() is None:
                return
            self.text.focus_set()
        except self.tk.TclError:
            pass

    def _place_caret(self) -> None:
        """Курсор стоит там, где его оставил CLI: сразу после приглашения."""
        if self.offset != 0 or not getattr(self.screen, "cursor_visible", True):
            return
        self._restore_focus()
        row = min(self.screen.rows, max(1, self.screen.cy + 1))
        col = max(0, min(self.screen.cols, self.screen.cx))
        grid = getattr(self.screen, "grid", None) or []
        cells = grid[self.screen.cy] if self.screen.cy < len(grid) else []
        try:
            self.text.mark_set("insert", f"{row}.{self._caret_text_index(cells, col)}")
        except self.tk.TclError:
            pass

    def _paste(self, _event=None):
        """Вставка из буфера: текст уходит дочернему CLI как ввод."""
        if self.session is None:
            return "break"
        try:
            data = self.root.clipboard_get()
        except self.tk.TclError:
            return "break"
        if data:
            self.session.send(data.replace("\r\n", "\r").replace("\n", "\r").encode("utf-8"))
            self._follow_tail()
        return "break"

    def _interrupt(self):
        if self.session is not None:
            self.session.interrupt()
        self._follow_tail()
        return "break"

    def _on_key(self, event):
        """Ввод идёт в консоль: CLI сам отражает символы после приглашения.

        Раскладка не важна: Tk отдаёт уже переведённый символ в event.char,
        поэтому цифры и текст работают одинаково.
        """
        if self.session is None:
            return "break"
        if event.state & 0x4 and event.keysym.lower() == "c":
            return self._copy()
        if event.keysym in NAV_KEYS and self.session.cooked_input():
            # Стрелки и Delete в построчном режиме испортили бы строку.
            return "break"
        seq = KEYS.get(event.keysym)
        if seq is not None:
            self.session.send(seq)
        elif event.char and event.char.isprintable():
            self.session.send(event.char.encode("utf-8"))
        else:
            return None
        self._follow_tail()
        return "break"

    # ----------------------------------------------------------- геометрия
    def _resize_screen(self, rows: int, cols: int) -> None:
        """Единая точка перестройки экрана.

        Строка чтения передаётся самой перестройке: перенос по новой ширине и
        обрезка истории пересчитывают номера строк, и только эта операция знает,
        где очутилась выбранная строка. Номер сначала приводится к текущему
        состоянию истории: вывод мог вытеснить строки до отрисовки кадра.
        """
        self._sync_anchor()
        self._reflow_row = self.screen.resize(rows, cols, marker_row=self._doc_anchor)

    def _sync_size(self):
        if self.text.winfo_width() < 300:
            return
        char_w = max(1, self.f_mono.measure("M"))
        line_h = max(1, self.f_mono.metrics("linespace"))
        cols = max(20, (self.text.winfo_width() - 32) // char_w)
        rows = max(6, (self.text.winfo_height() - 28) // line_h)
        if (cols, rows) == self._last_size:
            return
        self._last_size = (cols, rows)
        self._resize_screen(rows, cols)
        self._rendered = []
        if self.session is not None:
            self.session.resize(cols, rows)
        # Ширина окна изменилась — строки перелились, якорь ищется заново.
        self._reanchor()
        self._render()

    # ------------------------------------------------------------- служебное
    def widget_report(self) -> str:
        rows = []

        def walk(widget, depth=0):
            rows.append(
                "%s%s mapped=%d viewable=%d %dx%d+%d+%d req=%dx%d"
                % (
                    "  " * depth, widget.winfo_class(),
                    widget.winfo_ismapped(), widget.winfo_viewable(),
                    widget.winfo_width(), widget.winfo_height(),
                    widget.winfo_x(), widget.winfo_y(),
                    widget.winfo_reqwidth(), widget.winfo_reqheight(),
                )
            )
            for child in widget.winfo_children():
                walk(child, depth + 1)

        walk(self.root)
        return "\n".join(rows)

    def _rss_mb(self):
        try:
            import resource

            return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1048576, 1)
        except Exception:
            return None

    def measurements(self) -> dict:
        # Отрисовка синхронизируется перед сверкой: замер проверяет, что после
        # отрисовки текст виджета совпадает с экраном.
        self._render()
        rows = self.screen.visible_lines(self.offset)
        fresh = [line for line, _ in rows]
        widget_rows = self._widget_body()
        filled = [line for line in widget_rows if line]
        journal = self._journal_text()
        return {
            "theme": self.theme_name,
            "tk": self.root.tk.call("info", "patchlevel"),
            "python": sys.version.split()[0],
            "window": [self.root.winfo_width(), self.root.winfo_height()],
            "console_cols": self.screen.cols,
            "console_rows": self.screen.rows,
            "font_size": self.font_size,
            "char_width": self.f_mono.measure("M"),
            "line_height": self.f_mono.metrics("linespace"),
            "startup_ms": getattr(self, "startup_ms", None),
            "self_rss_mb": self._rss_mb(),
            "child_rss_mb": self._child_rss(),
            "nonempty_lines": len(filled),
            "tail": filled[-3:],
            "render_mismatch": not self._widget_matches(fresh),
            "widget_rows": len(widget_rows),
            "view_offset": self.offset,
            "view_top": fresh[0] if fresh else "",
            "heading_visible": any(heading in line for line, _ in rows for heading in DOC_HEADINGS),
            # Порядок сценария проверяется по самому журналу, а не по хвосту окна.
            "marks": {
                "prompts": journal.count("Выберите действие:"),
                "unknown": journal.count("Неизвестный пункт."),
                "menu": journal.count("0. Выход"),
                # Успешный выход CLI и аварийный разбор строки видны по журналу.
                "child_done": journal.count("[процесс завершён, код 0]"),
                "traceback": journal.count("Traceback"),
            },
            # Причина отказа диагностики и остаток сценария: без них отчёт
            # «право отозвано» и «шаги не успели» выглядят одинаково.
            "note": getattr(self, "diagnostics_note", ""),
            "steps_left": int(getattr(self, "_script_pending", 0)),
            "script_revoked": bool(getattr(self, "_script_revoked", False)),
            "finish_reason": getattr(self, "finish_reason", ""),
        }

    def _journal_text(self) -> str:
        """Весь журнал (история и экран) как строки: для проверки сценария."""
        rows = list(getattr(self.screen, "history", [])) + list(getattr(self.screen, "grid", []))
        lines = []
        for row in rows:
            chars = [cell.ch if cell.ch else " " for cell in row
                     if not getattr(cell, "cont", False)]
            lines.append("".join(chars).rstrip())
        return "\n".join(lines)

    def _child_rss(self):
        if not self.session or not self.session.pid:
            return None
        try:
            out = subprocess.run(
                ["/bin/ps", "-o", "rss=", "-p", str(self.session.pid)],
                capture_output=True, text=True, timeout=3,
            )
            return round(int(out.stdout.strip() or 0) / 1024, 1)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    def play(self, what: str):
        """Сценарий ввода для диагностики: те же байты, что при наборе вручную.

        `!` в начале означает «без Enter», `^H` — нажатие Backspace.
        """
        if what == "^C":
            self._interrupt()
            return
        if self.session is None:
            return
        body = str(what)
        enter = not body.startswith("!")
        if not enter:
            body = body[1:]
        for chunk in script_bytes(body):
            self.session.send(chunk)
        if enter:
            self.session.send(b"\r")
        self._follow_tail()

    def _write_own_state(self, name):
        """Начальное состояние окна: idle либо запись о своей сессии."""
        payload = {"critical": name, "pid": os.getpid(), "token": self.state_token,
                   "gui": True, "phase": "starting"}
        tmp = f"{self.state_path}.gui.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.state_path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def critical_state(self):
        """Состояние операции: 'install', 'reset', 'busy', 'unknown' или None (простой).

        Неизвестное состояние трактуется как занятость: закрывать окно нельзя.
        """
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return "unknown"
        except (OSError, ValueError):
            return "unknown"
        if not isinstance(data, dict):
            return "unknown"
        if data.get("token") != self.state_token:
            return "unknown"
        pid = data.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return "unknown"
        if "critical" not in data:
            return "unknown"
        name = data.get("critical")
        if name is None:
            # Записи об операции нет: остаток от прошлого запуска закрытию не мешает.
            return None
        if not pid_alive(pid):
            # Процесс, сообщивший об операции, уже завершился: результат неизвестен.
            return "stale"
        if name in ("install", "reset"):
            return name
        return "busy"

    _pid_alive = staticmethod(pid_alive)

    def request_close(self):
        op = self.critical_state()
        if op == "stale":
            # Процесса операции уже нет: прерывать нечего, но результат неизвестен.
            # Требуем подтверждения, чтобы след остался видимым для владельца.
            if getattr(self, "_stale_confirmed", False):
                if self.critical_state() in (None, "stale"):
                    self.close()
                else:
                    self._flash_busy("операция на iPhone")
            else:
                self._stale_confirmed = True
                self._hint_stale()
            return
        if op:
            titles = {
                "install": "установка пакета",
                "reset": "удаление привязки",
                "busy": "операция на iPhone",
                "unknown": "неизвестное состояние операции",
            }
            self._flash_busy(titles.get(op, op))
            return
        # Повторная проверка непосредственно перед завершением: операция могла
        # начаться между первым чтением и отправкой сигнала.
        if self.critical_state():
            self._flash_busy("операция на iPhone")
            return
        self.close()

    def _hint_stale(self) -> None:
        self.hint.configure(
            text="Прошлая операция не подтвердила результат — проверьте журнал. "
                 "Повторите закрытие, чтобы выйти",
            fg=self.pal["text"],
        )

    def _flash_busy(self, what: str) -> None:
        """Закрытие отложено: дочерний процесс выполняет операцию на iPhone."""
        self.hint.configure(
            text=f"Идёт {what}. Окно закроется только после завершения операции",
            fg=self.pal["text"],
        )
        self.root.after(4000, lambda: self.hint.configure(
            text=hint_text(), fg=self.pal["dim"],
        ))

    def _watch_system_theme(self, once: bool = False):
        """Следим за сменой оформления ОС и красим окно заново.

        Опроса раз в 3 с достаточно: Tk 9 на macOS не присылает
        <<ThemeChanged>>, поэтому событие лишь ускоряет реакцию там, где оно есть.
        На X11 Tk присылает это событие уже на первом update_idletasks, поэтому
        диагностике палитр нужно явно приостановить слежение (_theme_watch_paused).
        """
        if getattr(self, "_theme_watch_paused", False):
            return
        try:
            self.set_theme()
        except Exception as exc:  # сбой одного опроса не должен останавливать слежение
            if not getattr(self, "_theme_watch_error", False):
                self._theme_watch_error = True
                print(f"тема: опрос не удался ({exc}); следующая попытка через 3 с", file=sys.stderr)
        finally:
            if not once:
                self.root.after(3000, self._watch_system_theme)

    def toggle_fullscreen(self):
        current = bool(self.root.attributes("-fullscreen"))
        self.root.attributes("-fullscreen", not current)
        return "break"

    def close(self):
        """Закрытие окна: без подтверждения остановки состояние сохраняется.

        terminate() возвращает False, пока дочерний CLI не подтвердил, что
        очистка после прерывания завершена. В этом случае окно остаётся
        открытым и ждёт подтверждения, а не убивает процесс.
        """
        if getattr(self, "_closing", False):
            return
        if self.session is not None:
            self._closing = True
            try:
                options = {"confirmed": self._stop_confirmed}
                # Правило действует только там, где остановка идёт терминалом
                # окна (Windows). На POSIX процесс завершается SIGTERM, и
                # приглашение меню не нужно.
                windows_term = getattr(self.session, "term", None) is not None
                if getattr(self, "diagnostic", False) and windows_term:
                    command = self._diagnostic_menu_exit()
                    if command:
                        options["menu_exit"] = command
                    elif self.session.poll() is None:
                        # Приглашение не доказано, процесс жив: окно не подаёт
                        # ни команд, ни Ctrl+C и не закрывается само — иначе
                        # дочерний CLI остался бы без присмотра. Ограниченная
                        # неудача честнее мнимого успеха.
                        self._diagnostic_failed()
                        return
                stopped = self.session.terminate(**options)
            finally:
                self._closing = False
            if not stopped:
                self._hint_stopping()
                self.root.after(700, self._poll_close)
                return
        try:
            geo = self.root.geometry()
            if not bool(self.root.attributes("-fullscreen")):
                self.config["geometry"] = geo
            # Ручной выбор темы из прежних версий не сохраняется: оформление
            # всегда следует системе.
            self.config.pop("theme", None)
            self.config["font_size"] = getattr(self, "font_size", FONT_DEFAULT)
            self.config["fullscreen"] = bool(self.root.attributes("-fullscreen"))
            # persist=False — диагностический прогон: настройки не сохраняются.
            if getattr(self, "persist", True):
                save_config(self.config)
        finally:
            try:
                self._remove_own_state()
            finally:
                self.root.destroy()

    # Единственные сценарии, для которых разрешён выход из меню по пункту 0.
    # Это ограничение проверяется кодом, а не соглашением: иначе ввод попал бы
    # в произвольную команду сценария.
    ALLOWED_DIAGNOSTIC_SCRIPTS = ("", "1=t,2=,3=-1")

    def _ready_state(self):
        """Состояние канала.

        Возвращает dict(kind, gen, consumed) для подтверждённого приглашения,
        {} для допустимого промежуточного состояния (строка принята, нового
        приглашения ещё нет; идёт защищённая операция; неизвестное
        приглашение) и None для недостоверного канала. None отзывает право.
        """
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            # Файла ещё нет — дочерний CLI не успел опубликовать первое
            # состояние. Это ожидание, а не чужой канал: ввода всё равно не
            # будет. Пропажа файла после того, как валидное состояние уже
            # видели, — уже недостоверный канал.
            return None if getattr(self, "_state_seen", False) else {}
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("token") != self.state_token:
            return None
        if data.get("phase") == "starting":
            # Только собственная начальная запись окна, до первой публикации
            # CLI, означает ожидание. После старта её повтор недостоверен.
            expected = {"critical": None, "pid": os.getpid(),
                        "token": self.state_token, "gui": True, "phase": "starting"}
            return {} if data == expected and not getattr(self, "_state_seen", False) else None
        self._state_seen = True
        # Штатный finally CLI публикует stopped без phase: это ожидание
        # выхода процесса и отметки в журнале, а не недостоверный канал.
        # Запись не даёт kind и потому не разрешает никакого ввода.
        if data.get("stopped") is True or data.get("critical") is not None:
            return {}
        phase = data.get("phase")
        if phase == "consumed":
            return {}
        if phase != "ready":
            return None
        kind = data.get("ready")
        gen = data.get("gen")
        consumed = data.get("consumed")
        if kind not in ("menu", "pause"):
            return {}  # приглашение не из разрешённых: ждём, но не вводим
        if not isinstance(gen, int) or not isinstance(consumed, int):
            return None
        return {"kind": kind, "gen": gen, "consumed": consumed}

    def _snapshot(self):
        """Один снимок состояния. None — канал недостоверен, право отзывается.

        Пустой dict — законное ожидание (строка принята, меню ещё нет;
        идёт операция; неизвестное приглашение): ввода не будет, но право
        сохраняется до следующего подтверждённого приглашения.
        """
        state = self._ready_state()
        if state is None:
            self._script_revoked = True
        return state

    def play_scripted(self, what):
        """Отправляет шаг сценария по одному снимку состояния.

        Возвращает True только если строка действительно отправлена.
        Фрагмент без Enter (`!` в начале) редактирует ту же строку ввода и
        не создаёт обязательства приёма: строка ещё не отправлена в CLI.
        Завершённая строка требует нового приглашения и становится
        ожидающей приёма.
        """
        if getattr(self, "_script_revoked", False):
            return False
        state = self._snapshot()
        if state is None or "kind" not in state:
            return False
        pending = getattr(self, "_pending_gen", 0)
        if state["consumed"] < pending:
            return False
        if str(what).startswith("!"):
            if state["gen"] < pending:
                return False
            self.play(what)
            return True
        if state["gen"] <= pending:
            return False
        self._pending_gen = state["gen"]
        self.play(what)
        return True

    _prompt_ready = play_scripted

    def _diagnostic_menu_exit(self):
        """Команда выхода, подтверждённая состоянием CLI.

        Право даёт только меню после принятой очереди. Если сценарий
        закончился подтверждённой паузой, она закрывается одной пустой
        строкой, и только затем запрашивается выход из нового меню.
        """
        if self.session is None or getattr(self.session, "term", None) is None:
            return None
        if getattr(self, "_script_revoked", False):
            self.diagnostics_note = "право на ввод отозвано"
            return None
        script = getattr(self, "diagnostic_script", "")
        if script not in self.ALLOWED_DIAGNOSTIC_SCRIPTS:
            self.diagnostics_note = "сценарий вне разрешённого диагностического набора"
            return None
        if getattr(self, "_script_pending", 0) > 0:
            self.diagnostics_note = "ввод по сценарию ещё не отработан"
            return None
        state = self._snapshot()
        if state is None:
            self.diagnostics_note = "состояние CLI недостоверно"
            return None
        if "kind" not in state:
            self.diagnostics_note = "CLI ещё не подтвердил приглашение"
            return None
        pending = getattr(self, "_pending_gen", 0)
        if state["consumed"] < pending:
            self.diagnostics_note = "последняя команда сценария не принята CLI"
            return None
        if state["kind"] == "menu" and state["gen"] > pending:
            return b"0\r"
        if state["kind"] != "pause" or state["gen"] <= pending:
            self.diagnostics_note = "CLI не подтвердил готовность меню"
            return None
        pause_gen = state["gen"]
        self.session.send(b"\r")
        self._pending_gen = pause_gen
        deadline = time.time() + 3.0
        while time.time() < deadline:
            try:
                self._pump_once()
            except Exception:  # noqa: BLE001 - кадр не должен мешать выходу
                pass
            state = self._snapshot()
            if state is None:
                return None
            if "kind" not in state or state["consumed"] < pause_gen:
                time.sleep(0.05)
                continue
            if state["kind"] == "menu" and state["gen"] > pause_gen:
                return b"0\r"
            time.sleep(0.05)
        self.diagnostics_note = "меню не подтвердилось после выхода из паузы"
        return None

    def _script_tick(self) -> None:
        """Драйвер сценария: одна строка за раз, каждая — после подтверждения."""
        if getattr(self, "_finish_requested", False):
            return
        steps = getattr(self, "_script_steps", [])
        self._script_pending = len(steps)
        if not steps or getattr(self, "_script_revoked", False):
            self._script_check_end()
            return
        due, what = steps[0]
        if time.time() - getattr(self, "_script_started", 0) < due:
            self.root.after(25, self._script_tick)
            return
        if not self.play_scripted(what):
            self.root.after(50, self._script_tick)
            return
        steps.pop(0)
        self._script_pending = len(steps)
        self.root.after(50, self._script_tick)

    def _script_outcome(self) -> str:
        """Исход сценария в текущем состоянии канала."""
        child = self.session is not None and self.session.poll() is not None
        state = None if child else self._snapshot()
        # Флаг отзыва читается ПОСЛЕ снимка: недостоверный канал помечает его.
        return script_outcome(
            steps_left=len(getattr(self, "_script_steps", []) or []),
            revoked=bool(getattr(self, "_script_revoked", False)),
            child_exited=child,
            child_report_ready=bool(getattr(self, "_child_report_ready", False)),
            state=state,
            pending=getattr(self, "_pending_gen", 0),
        )

    def _script_check_end(self) -> None:
        """Ждёт подтверждения или просит общий finish — один раз на процесс."""
        if not getattr(self, "_finish_on_script", False):
            return
        if getattr(self, "_finish_requested", False):
            return
        outcome = self._script_outcome()
        if outcome == SCRIPT_WAIT:
            self.root.after(50, self._script_tick)
            return
        self._request_finish("script" if outcome == SCRIPT_COMPLETE else "script-failed")

    def _request_finish(self, reason: str) -> bool:
        """Единственная точка закрытия: защёлка до отчёта и остановки.

        Повторные просьбы (таймер-страховка после сценария, второй тик,
        повторный вызов из защёлки) ничего не делают.
        """
        if getattr(self, "_finish_requested", False):
            return False
        self._finish_requested = True
        self.finish_reason = reason
        watchdog = getattr(self, "_watchdog_id", None)
        if watchdog is not None:
            try:
                self.root.after_cancel(watchdog)
            except Exception:  # noqa: BLE001 - окно уже закрывается
                pass
        self._watchdog_id = None
        hook = getattr(self, "_finish_report", None)
        if hook is not None:
            hook()
        return True

    def _diagnostic_failed(self) -> None:
        """Живой CLI в неизвестном состоянии: закрываться нельзя."""
        note = self.diagnostics_note or "приглашение CLI не распознано"
        self.last_diagnostic_error = note
        print(f"Диагностика: {note}; окно не закрывается, CLI остаётся живым",
              file=sys.stderr)
        self._hint_stopping()

    def _poll_close(self) -> None:
        """Ждём подтверждения остановки, не прерывая очистку операции."""
        if getattr(self, "_closing", False):
            return
        if self._stop_confirmed() or (self.session is not None
                                      and self.session.poll() is not None):
            self.close()
        else:
            self.root.after(700, self._poll_close)

    def _hint_stopping(self) -> None:
        self.hint.configure(
            text="Операция ещё завершается — окно закроется автоматически",
            fg=self.pal["text"],
        )

    def _stop_confirmed(self) -> bool:
        """Дочерний CLI подтвердил остановку через файл состояния."""
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return False
        return isinstance(data, dict) and data.get("token") == self.state_token \
            and data.get("stopped") is True

    def _remove_own_state(self):
        if self.critical_state() not in (None,):
            # состояние занятости не удаляем: оно нужно для разбора результата
            return
        for path in (self.state_path, f"{self.state_path}.gui.tmp"):
            try:
                os.unlink(path)
            except OSError:
                pass

    def run(self):
        # SIGTERM (закрытие сеанса, kill) должен гасить дочерний CLI, а не оставлять его сиротой.
        for name in ("SIGTERM", "SIGHUP"):
            signum = getattr(signal, name, None)
            if signum is None:
                continue
            try:
                signal.signal(signum, lambda *_: self.root.after(0, self.request_close))
            except (OSError, ValueError):
                pass
        self.root.mainloop()


def theme_snapshot(app) -> dict:
    """Фактические цвета всех виджетов окна и измеренный контраст текущей темы."""
    pal = app.pal
    surface = _hex_rgb(pal["console"])

    def ratio(color: str, base=None) -> float:
        return round(contrast_ratio(_hex_rgb(color), base or surface), 2)

    widgets = {
        "title_fg": app.title.cget("foreground"),
        "title_bg": app.title.cget("background"),
        "version_fg": app.ver.cget("foreground"),
        "subtitle_fg": app.sub.cget("foreground"),
        "link_fg": app.link.cget("foreground"),
        "link_bg": app.link.cget("background"),
        "text_fg": app.text.cget("foreground"),
        "text_bg": app.text.cget("background"),
        "text_select_bg": app.text.cget("selectbackground"),
        "text_cursor": app.text.cget("insertbackground"),
        "text_cursor_width": int(app.text.cget("insertwidth")),
        "scroll_track_bg": app.scroll_col.cget("background"),
        "scroll_thumb_bg": app.thumb.cget("background"),
        "footer_bg": app.footer.cget("background"),
        "hint_fg": app.hint.cget("foreground"),
    }
    snapshot = {
        "theme": app.theme_name,
        "follows_system": app.theme_name == getattr(app, "system_theme_name", None),
        "system": {
            "theme": getattr(app, "system_theme_name", None),
            "source": getattr(app, "system_theme_source", ""),
        },
        "palette": {key: pal[key] for key in ("surface", "console", "text", "dim", "accent", "border")},
        "contrast": {
            "text": ratio(pal["text"]),
            "dim": ratio(pal["dim"]),
            "accent": ratio(pal["accent"]),
            "hint": ratio(widgets["hint_fg"]),
            "scroll_thumb": ratio(widgets["scroll_thumb_bg"], _hex_rgb(widgets["scroll_track_bg"])),
            "ansi_min": round(min(contrast_ratio(_hex_rgb(c), surface) for c in pal["ansi"]), 2),
        },
        "widgets": widgets,
        "logo": os.path.basename(logo_path(app.theme_name)),
        "logo_points": LOGO_SIZE,
        "logo_pixels": image_width(app.tk, app.photo),
        "logo_scale": getattr(app, "logo_scale", 1),
    }
    return snapshot


def report_themes(version: str) -> int:
    """Фактическая тема окна и контраст обеих палитр на текущей платформе (CI)."""
    if not check_tk():
        return 2
    # Диагностика не должна менять настройки: persist=False, App.close не пишет gui.json.
    app = App(version, persist=False)
    reports = []
    # На X11 <<ThemeChanged>> приходит уже на первом update_idletasks и вернул бы
    # системную тему вместо принудительно выбранной: слежение на время отчёта
    # приостановлено, иначе тёмная палитра не попадала в отчёт.
    app._theme_watch_paused = True
    try:
        system_theme = app.system_theme_name or app.system_theme()
        system_source = app.system_theme_source
        applied = app.theme_name
        follows = applied == system_theme
        for theme in ("dark", "light"):
            app.theme_name = theme
            app.pal = DARK if theme == "dark" else LIGHT
            app._apply_theme()
            app.root.update_idletasks()
            reports.append(theme_snapshot(app))
        # Возврат к фактической системной теме: проверяется реальная перерисовка.
        app.theme_name = ""
        app.set_theme()
        applied = app.theme_name
        follows = applied == app.system_theme()
    finally:
        app.close()
    print("THEMES " + json.dumps({
        "system": {"theme": system_theme, "source": system_source},
        "theme": applied,
        "follows_system": follows,
        "themes": reports,
    }, ensure_ascii=False))
    return 0


def detect_theme() -> str:
    """Тема ОС без окна (для диагностики): светлая, если среда молчит."""
    theme, _source = detect_system_theme()
    return theme or "light"


def run_headless(seconds: float, script, cols=100, rows=30, dump="") -> int:
    env = dict(os.environ)
    env.update({"TERM": "xterm-256color", "COLORTERM": "truecolor", "PYTHONUNBUFFERED": "1"})
    session = PtySession([sys.executable, os.path.join(HERE, "demo_cli.py")], env, cols, rows)
    screen = Screen(rows, cols)
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    started = time.time()
    pending = list(script)
    try:
        while time.time() - started < seconds:
            data = session.read()
            if data:
                screen.feed(decoder.decode(data))
            if pending and time.time() - started >= pending[0][0]:
                session.send(pending.pop(0)[1].encode())
            if session.poll() is not None and not data:
                break
            time.sleep(0.02)
        data = session.read()
        if data:
            screen.feed(decoder.decode(data))
    finally:
        # Здесь запускается демонстрационный demo_cli.py, у которого нет
        # протокола подтверждения остановки, поэтому после мягкой остановки
        # допускается принудительная очистка. Устройство не затрагивается.
        session.terminate(grace=1.0)
        if session.poll() is None:
            session.kill()
        session.close()
    text = screen.plain_text()
    if dump:
        with open(dump, "w", encoding="utf-8") as fh:
            fh.write(text)
    print(text)
    return 0


def check_tk() -> bool:
    """Системный Tk 8.5 на macOS 27 не рисует окно: сообщаем об этом явно."""
    try:
        import tkinter
    except ImportError:
        print("Ошибка: нет tkinter. Нужен Python с Tk не ниже 8.6.", file=sys.stderr)
        return False
    if tkinter.TkVersion < 8.6:
        print(
            "Ошибка: Tk %s — устаревшая системная привязка, она создаёт пустое окно.\n"
            "Запустите: python gui/app.py"
            % tkinter.TkVersion,
            file=sys.stderr,
        )
        return False
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Окно CarrierSelector")
    parser.add_argument("--headless", action="store_true", help="без окна: проверить PTY и парсер")
    parser.add_argument("--script", default="", help="сценарий ввода: '1.5=1,3=^C'")
    parser.add_argument("--diag-widgets", action="store_true", help="дерево виджетов и выход")
    parser.add_argument("--measure", action="store_true", help="замеры и выход")
    parser.add_argument("--font-size", type=int, default=None,
                        help="кегль моноширинного шрифта (диагностика, не сохраняется)")
    parser.add_argument("--theme-report", action="store_true",
                        help="JSON с фактическими цветами обеих тем и выход")
    parser.add_argument("--cpu", action="store_true", help="замер простоя и нагрузки")
    parser.add_argument("--after", type=float, default=None, help="закрыть через N секунд (диагностика)")
    parser.add_argument("--finish-on-script", action="store_true", dest="finish_on_script",
                        help="закрыть окно по факту сценария, а не по таймеру (диагностика)")
    parser.add_argument("--dump", default="",
                        help="живой хвост экрана (диагностика)")
    parser.add_argument("--dump-view", default="", dest="dump_view",
                        help="то, что реально видно в окне с учётом прокрутки")
    parser.add_argument("--build-report", action="store_true",
                        help="сверить сборку со снимком исходников ядра и выйти")
    # Неизвестные аргументы не считаются ошибкой: macOS передаёт служебные
    # ключи (`-psn_...`), а `-AppleInterfaceStyle Dark` в аргументах процесса
    # попадает в NSUserDefaults и позволяет проверить определение тёмной темы
    # на реальной сборке.
    args, _unknown = parser.parse_known_args(argv)

    if args.build_report:
        import build_report
        return build_report.main(["--build-report"])

    version = read_version()

    if args.theme_report:
        return report_themes(version)

    if args.headless:
        script = [(1.2, "1\r"), (2.6, "9\r")] if args.after else []
        return run_headless(args.after or 3.0, script, dump=args.dump)

    if not check_tk():
        return 2
    app = App(version, persist=args.font_size is None)
    # Диагностический запуск: окно закрывается само, операции не выполняются.
    app.diagnostic = bool(args.measure or args.dump or args.dump_view
                          or args.diag_widgets)
    if args.font_size is not None:
        app.set_font_size(args.font_size)

    steps = list(filter(None, (s.strip() for s in args.script.split(","))))
    # Пока сценарий не выполнен, состояние CLI неизвестно: окно не должно
    # подавать команды выхода, иначе они попадут в ещё не отработанный ввод.
    app._script_pending = len(steps)
    # Разрешённый набор диагностических сценариев: только он даёт окну право
    # просить меню о выходе. Любой другой ввод — вне границы, и тогда окно
    # ничего не подаёт.
    app.diagnostic_script = args.script.strip()

    app._script_steps = []
    for step in steps:
        when, _, what = step.partition("=")
        app._script_steps.append((float(when), what))
    app._script_started = time.time()
    app._script_revoked = False
    app._pending_gen = 0
    app.root.after(25, app._script_tick)

    def finish():
        # Один отчёт на процесс владеет защёлка App._request_finish.
        try:
            app._pump_once()  # дописать накопленный вывод до замера
        except Exception:  # noqa: BLE001 - кадр не должен мешать отчёту
            pass
        if args.diag_widgets:
            print(app.widget_report())
        if args.measure:
            print("MEASURE " + json.dumps(app.measurements(), ensure_ascii=False))
        if args.dump:
            with open(args.dump, "w", encoding="utf-8") as fh:
                fh.write(app.screen.plain_text(0))
        if args.dump_view:
            # Именно этот текст пользователь видит: он отличается от хвоста,
            # когда окно держит начало длинного документа.
            with open(args.dump_view, "w", encoding="utf-8") as fh:
                fh.write(app.screen.plain_text(app.offset))
        app.close()

    def pct(start, end):
        if not start or not end:
            return 0.0
        wall = end[1] - start[1]
        return round(100.0 * (end[0] - start[0]) / wall, 1) if wall else 0.0

    # Детерминированное закрытие: таймер `--after` остаётся верхней границей,
    # но при `--finish-on-script` окно закрывается по факту сценария. Иначе
    # на медленном раннере шаги не успевают к сроку и проверка падает не по
    # существу, а по загрузке машины.
    app._finish_report = finish
    app._finish_on_script = bool(args.finish_on_script) and bool(steps)
    app._finish_requested = False
    app._watchdog_id = None
    app.finish_reason = ""

    if args.cpu:
        marks = {}

        def mark(name):
            marks[name] = (time.process_time(), time.time())

        def after_idle():
            mark("idle_end")
            app.play("5")
            mark("busy_start")
            app.root.after(3000, after_busy)

        def after_busy():
            mark("busy_end")
            print("MARKS " + json.dumps({k: [round(v[0], 2), round(v[1], 2)] for k, v in marks.items()}))
            print("CPU " + json.dumps({
                "idle_pct": pct(marks.get("idle_start"), marks.get("idle_end")),
                "busy_pct": pct(marks.get("busy_start"), marks.get("busy_end")),
            }))
            app._request_finish("cpu")

        def phase():
            mark("idle_start")
            app.root.after(3000, after_idle)

        app.root.after(2500, phase)
        app.root.after(20000, lambda: app._request_finish("cpu"))
        app.run()
        return 0

    if args.after is not None:
        # Страховка: таймер просит тот же общий finish, а не закрывает сам.
        app._watchdog_id = app.root.after(
            int(args.after * 1000), lambda: app._request_finish("watchdog"))
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
