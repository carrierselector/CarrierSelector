# Графический интерфейс CarrierSelector

Окно с журналом операций. Внутри окна работает тот же проверенный консольный
режим (`carrier_app.py`): окно запускает его отдельным процессом, показывает
вывод в прокручиваемой консоли и передаёт ввод. Сам `carrier_app.py` при этом
не изменяется и остаётся доступен как обычная программа в терминале.

Меню, порядок операций и подтверждения те же, что в консольном режиме:
окно не добавляет и не сокращает ни одного шага.

## Состав

| Файл | Назначение |
| --- | --- |
| `app.py` | окно: шапка, консоль, ввод, размер шрифта 8/11/22 pt, системная тема |
| `launcher.py` | запуск ядра: окно или `--cs-cli` (обычный терминал) |
| `console.py` | экранная сетка: ширина Unicode, стили, история прокрутки |
| `conpty.py` | псевдотерминал Windows |
| `build_report.py` | сверка собранного приложения со снимком исходников |
| `packaging/` | сборка приложения, упаковка ZIP, проверка комплектности |
| `tests/` | тесты окна, упаковки и отчёта о сборке |

## Запуск из исходников

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r python_assets/requirements.txt
python tools/fetch_catalog.py
python gui/app.py
```

Для отрисовки нужен Tk не ниже 8.6: системная привязка Python к Tk 8.5 на
macOS создаёт окно, но не рисует содержимое.

Консольный режим без окна:

```bash
python carrier_app.py
python gui/launcher.py --cs-cli
```

## Запуск готовой сборки

| Система | Файлы | Что запускать |
| --- | --- | --- |
| macOS | `CarrierSelector.app` | приложение целиком |
| Windows | в папке `CarrierSelector`: `CarrierSelector.exe`, `CarrierSelector-cli.exe`, `_internal\` | `CarrierSelector.exe` |
| Linux | папка `CarrierSelector/` с исполняемым файлом и `_internal/` | `./CarrierSelector` |

Каждый ZIP распаковывается в папку `CarrierSelector v6.5.2 - <платформа>`;
программа лежит в ней (на Windows и Linux — во вложенной папке `CarrierSelector`).

На Windows оконный и консольный запуск — два файла: сборка делает оконный
загрузчик (`console=False`) и консольный (`console=True`) отдельно, поэтому
`CarrierSelector-cli.exe` держит терминал, а окно запускает его отдельным
процессом. Это выбор сборки, а не ограничение Windows. Папка `_internal\` содержит библиотеки и каталог
профилей: её нельзя удалять, переименовывать или отделять от `.exe`.

Консольный режим готовой сборки:

```bash
CarrierSelector.app/Contents/MacOS/CarrierSelector --cs-cli  # macOS
./CarrierSelector --cs-cli                                    # Linux
CarrierSelector-cli.exe --cs-cli                              # Windows
```

Готовые архивы не добавляют команду в `PATH`: запускайте файлы из папки сборки.

Требования: macOS 11+, Windows 10/11 x64 с драйверами Apple (Apple Devices или
iTunes), Linux x64 с `usbmuxd` и `libusb`.

## Сборка приложения

Сборка выполняется PyInstaller по `packaging/CarrierSelectorGui.spec`:

```bash
cd gui
PYINSTALLER_CONFIG_DIR="$TMPDIR/pyi" packaging/build_app.sh dist
```

Скрипт собирает приложение, дедуплицирует каталог профилей жёсткими ссылками,
подписывает результат (ad-hoc на macOS) и проверяет подпись строгой проверкой.
Каталог операторских профилей берётся из `embedded_catalog` в корне
репозитория (`CS_CATALOG` задаёт другой путь).

Пользовательские ZIP собирает `packaging/make_zip.py`, готовый архив проверяет
`acceptance/accept_zip.py` из корня репозитория.

## Журнал программы

Рабочий журнал пишется рядом с программой: на macOS — в папку `logs` рядом с
`CarrierSelector.app`, на Windows и Linux — рядом с исполняемым файлом. Внутрь
подписанного приложения журналы не пишутся. Если эта папка недоступна, журнал
уходит в системный каталог (`~/Library/Application Support/CarrierSelector/logs`,
`%LOCALAPPDATA%\CarrierSelector\logs`, `~/.local/state/CarrierSelector/logs`).
Фактический абсолютный путь программа печатает при запуске.

## Тесты

```bash
cd gui
PYTHONPATH=.:.. python -m unittest discover -s tests -t .
```

Тесты окна не требуют iPhone: консольный режим работает с эмулятором из
`tests/fake_phone.py`. На Linux нужен виртуальный дисплей (`xvfb-run`).
