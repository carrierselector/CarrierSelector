"""Минимальный VT100/ANSI-экран для встроенной консоли CarrierSelector.

Не зависит от Tk: модель экрана (строки, стили, курсор, scrollback)
отделена от отрисовки. Полноценная эмуляция терминала не нужна —
достаточно того, что печатает Rich и интерактивные меню.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Dict, List, Optional, Tuple

DEFAULT_STYLE: Dict[str, object] = {}


class Cell:
    __slots__ = ("ch", "style", "cont")

    def __init__(self, ch: str = " ", style: Optional[Dict[str, object]] = None) -> None:
        self.ch = ch
        self.style = style
        self.cont = False  # второй столбец широкого символа


def _blank_row(cols: int) -> List[Cell]:
    return [Cell() for _ in range(cols)]


class Screen:
    """Экран rows x cols с историей и курсором."""

    def __init__(self, rows: int = 24, cols: int = 80, history_limit: int = 4000) -> None:
        self.rows = rows
        self.cols = cols
        self.history: List[List[Cell]] = []
        self.history_limit = history_limit
        # Сколько строк уже выброшено из начала истории: по этой величине
        # наблюдатель пересчитывает абсолютные индексы строк.
        self.evicted = 0
        self.grid: List[List[Cell]] = [_blank_row(cols) for _ in range(rows)]
        self.cx = 0
        self.cy = 0
        self.style: Dict[str, object] = {}
        self.wrap_pending = False
        self.cursor_visible = True
        self.title = ""
        self.reply = ""  # ответ терминала (DSR), пока не используется
        self._pending = ""  # хвост неполной escape-последовательности
        self.dirty = True

    # ------------------------------------------------------------------ сетка
    def resize(self, rows: int, cols: int, marker_row: int | None = None) -> int | None:
        """Пересчёт под новый размер экрана.

        ``marker_row`` — строка в history+grid, которую вызывающий держит на
        виду (строка чтения). Перестройка сама сообщает её новый номер: перенос
        по новой ширине и обрезка истории меняют номера строк, и только эта
        операция знает, где очутилась выбранная строка. ``None`` — строки
        больше нет (вытеснена), вызывающий решает, что показать вместо неё.
        """
        rows = max(1, rows)
        cols = max(1, cols)
        marker = marker_row
        # Позиция курсора запоминается строкой текста и колонкой: эти
        # координаты не зависят от ширины и высоты экрана.
        row_index, cx, wrap_pending = self._cursor_state()
        if rows != self.rows:
            if rows > self.rows:
                self.grid.extend(_blank_row(self.cols) for _ in range(rows - self.rows))
            else:
                dropped = self.rows - rows
                # Выброшенные из истории строки исчезают из текста: номер
                # строки курсора уменьшается на их число.
                evicted = self._push_history(self.grid[:dropped])
                row_index = max(0, row_index - evicted)
                if marker is not None:
                    marker -= evicted
                    if marker < 0:
                        marker = None  # строка чтения вытеснена вместе с историей
                self.grid = self.grid[dropped:]
            self.rows = rows
        if cols != self.cols:
            # Ширина изменилась (зум шрифта, растяжение окна): содержимое
            # переносится заново, иначе строки обрезались бы по старой ширине.
            row_index, cx, wrap_pending, marker = self._reflow(
                cols, row_index, cx, wrap_pending, marker)
        for row in self.grid:
            if cols > len(row):
                row.extend(Cell() for _ in range(cols - len(row)))
            elif cols < len(row):
                del row[cols:]
        self.cols = cols
        self.cy, self.cx, self.wrap_pending = self._place(row_index, cx, wrap_pending)
        self.dirty = True
        return marker

    @staticmethod
    def _cell_width(cell: Cell) -> int:
        return Screen._char_width(cell.ch[0]) if cell.ch else 0

    @classmethod
    def _width(cls, cells: List[Cell]) -> int:
        return sum(cls._cell_width(cell) for cell in cells if not cell.cont)

    @staticmethod
    def _content_len(row: List[Cell]) -> int:
        """Длина строки без учёта заполнения справа — пробелы в приглашении живут."""
        cells = list(row)
        while cells and not cells[-1].cont and cells[-1].ch in ("", " ") and not cells[-1].style:
            cells.pop()
        return len(cells)

    def _cursor_state(self) -> Tuple[int, int, bool]:
        """Курсор в координатах текста: (строка в history+grid, колонка, перенос)."""
        return len(self.history) + self.cy, self.cx, self.wrap_pending

    def _place(self, row_index: int, cx: int, wrap_pending: bool) -> Tuple[int, int, bool]:
        """Переводит координаты текста в координаты экрана."""
        start = len(self.history)
        if row_index < start:
            # Строка курсора ушла в историю (обрезка истории или прокрутка):
            # продолжение ввода должно попасть в конец живого текста, а не
            # затереть готовую строку сверху.
            for y in range(self.rows - 1, -1, -1):
                length = self._content_len(self.grid[y])
                if length:
                    return y, min(self.cols - 1, length), length >= self.cols
            return 0, 0, False
        cy = min(self.rows - 1, row_index - start)
        col = max(0, min(self.cols - 1, cx))
        return cy, col, bool(wrap_pending and col >= self.cols - 1)

    @classmethod
    def _wrap(cls, cells: List[Cell], cols: int) -> List[List[Cell]]:
        """Делит строку на части по cols знакомест; широкий символ не разрывается."""
        parts: List[List[Cell]] = [[]]
        width = 0
        for cell in cells:
            if cell.cont or not cell.ch:
                continue
            size = cls._cell_width(cell)
            if size == 0:
                if parts[-1]:
                    parts[-1][-1].ch += cell.ch
                continue
            if width + size > cols and parts[-1]:
                parts.append([])
                width = 0
            parts[-1].append(Cell(cell.ch, cell.style))
            width += size
        return parts

    @classmethod
    def _pad(cls, cells: List[Cell], cols: int) -> List[Cell]:
        """Строка ровно на cols ячеек; широкий символ получает cont-ячейку."""
        row: List[Cell] = []
        for cell in cells:
            size = cls._cell_width(cell)
            if size == 2:
                if len(row) + 2 > cols:
                    break
                row.append(Cell(cell.ch, cell.style))
                trailing = Cell("", cell.style)
                trailing.cont = True
                row.append(trailing)
            elif size == 1:
                if len(row) + 1 > cols:
                    break
                row.append(Cell(cell.ch, cell.style))
        row.extend(Cell() for _ in range(cols - len(row)))
        return row

    def _locate(
        self,
        parts: List[List[Cell]],
        cx: int,
        wrap_pending: bool,
        base: int,
        cols: int,
    ) -> Tuple[int, int, bool]:
        """Строка курсора после переноса: часть строки, колонка, отложенный перенос."""
        if wrap_pending:
            # Курсор стоял за последней ячейкой полной строки. После расширения
            # перенос может исчезнуть: колонка тогда равна длине строки.
            width = self._width(parts[-1])
            return base + len(parts) - 1, min(cols - 1, width), width >= cols
        consumed = 0
        for position, part in enumerate(parts):
            width = self._width(part)
            if cx == consumed + width and position + 1 < len(parts):
                # Ровно на границе частей: продолжение текста начинается
                # следующей частью, поэтому курсор встаёт в её начало.
                return base + position + 1, 0, False
            if cx <= consumed + width:
                col = cx - consumed
                if col > cols - 1:
                    # Курсор за последней ячейкой полной строки — это перенос.
                    return base + position, cols - 1, True
                return base + position, col, False
            consumed += width
        return base + len(parts) - 1, max(0, min(cols - 1, consumed)), False

    def _reflow(
        self,
        cols: int,
        cursor_row: int,
        cursor_cx: int,
        cursor_wrap: bool,
        marker_row: int | None = None,
    ) -> Tuple[int, int, bool, int | None]:
        """Пересчёт содержимого под новую ширину.

        Каждая строка history+grid обрезается по значимой длине и переносится
        заново; стили ячеек сохраняются, хвостовое заполнение экрана
        отбрасывается. Курсор переводится в координаты нового текста: строка
        курсора не смешивается с соседними, поэтому пустые строки и жёсткие
        переводы строк остаются различимыми.

        ``marker_row`` переводится тем же проходом: номер первой части строки
        известен только здесь, до обрезки истории, поэтому никакая догадка о
        содержимом не требуется.
        """
        source = self.history + self.grid
        last = len(source) - 1
        while last > cursor_row and self._content_len(source[last]) == 0:
            last -= 1
        lines: List[List[Cell]] = []
        target = self._cursor_state()
        marker = None
        for index, row in enumerate(source[: last + 1]):
            if index == cursor_row:
                # Пробел, на котором стоит курсор, — значимый текст, а не заполнение.
                # Пробел под курсором значим и при отложенном переносе:
                # курсор стоит сразу за последним знакоместом строки.
                floor = cursor_cx + 1 if cursor_wrap else cursor_cx
                extent = max(self._content_len(row), floor)
                keep = min(extent, len(row))
            else:
                keep = self._content_len(row)
            parts = self._wrap(list(row[:keep]), cols)
            if index == cursor_row:
                target = self._locate(parts, cursor_cx, cursor_wrap, len(lines), cols)
            if index == marker_row:
                marker = len(lines)
            lines.extend(parts)
        padded = [self._pad(line, cols) for line in lines]
        if len(padded) < self.rows:
            self.grid = padded + [_blank_row(cols) for _ in range(self.rows - len(padded))]
            self.history = []
        else:
            self.grid = padded[-self.rows :]
            history = padded[: -self.rows]
            if len(history) > self.history_limit:
                history = history[-self.history_limit :]
                dropped = len(padded) - self.rows - len(history)
                self.evicted += dropped
                target = (max(0, target[0] - dropped), target[1], target[2])
                if marker is not None:
                    # Вытесненные из начала переноса строки — это ровно то,
                    # чего не хватило места: остаток и есть новый номер.
                    marker -= dropped
                    if marker < 0:
                        marker = None
            self.history = history
        self.cols = cols
        self.dirty = True
        return target[0], target[1], target[2], marker

    def _push_history(self, lines: List[List[Cell]]) -> int:
        """Добавляет строки в историю и возвращает число выброшенных старых."""
        self.history.extend(lines)
        over = len(self.history) - self.history_limit
        if over > 0:
            del self.history[:over]
            self.evicted += over
            return over
        return 0

    def _scroll(self) -> None:
        self._push_history([self.grid[0]])
        del self.grid[0]
        self.grid.append(_blank_row(self.cols))

    def _cell_at(self, x):
        if 0 <= x < self.cols and 0 <= self.cy < self.rows:
            return self.grid[self.cy][x]
        return None

    def _cell(self) -> Cell:
        row = self.grid[self.cy]
        if self.cx >= len(row):
            row.extend(Cell() for _ in range(self.cx + 1 - len(row)))
        return row[self.cx]

    # ------------------------------------------------------------------ вывод
    @staticmethod
    def _char_width(ch: str) -> int:
        if unicodedata.combining(ch):
            return 0
        if unicodedata.east_asian_width(ch) in ("W", "F"):
            return 2
        return 1

    def _attach_combining(self, ch: str) -> bool:
        """Дописывает комбинирующий знак к ячейке-основе, а не к её хвосту.

        Знак относится к предыдущему символу и при отложенном переносе тоже:
        курсор уже стоит за последним знакоместом строки, но новый символ ещё
        не начат, поэтому акцент обязан остаться на последнем символе.
        """
        row = self.grid[self.cy]
        # при отложенном переносе курсор стоит НА последней ячейке строки,
        # иначе — за ней
        previous = self.cx if self.wrap_pending else self.cx - 1
        while previous >= 0 and getattr(row[previous], "cont", False):
            previous -= 1
        if previous < 0:
            return False
        row[previous].ch += ch
        self.dirty = True
        return True

    def write(self, ch: str) -> None:
        width = self._char_width(ch)
        if width == 0 and self._attach_combining(ch):
            return
        if self.wrap_pending:
            self.cx = 0
            self._linefeed()
            self.wrap_pending = False
        if width == 0:
            return
        if width == 2 and self.cols > 1 and self.cx == self.cols - 1:
            # широкий символ не влезает в одну оставшуюся колонку: переносим
            # его на новую строку, иначе строка окажется шире экрана
            self.cx = 0
            self._linefeed()
        self._break_wide_at(self.cx)
        cell = self._cell()
        cell.ch = ch
        cell.cont = False
        cell.style = dict(self.style) if self.style else None
        if width == 2:
            trailing = self._cell_at(self.cx + 1)
            if trailing is not None:
                trailing.ch = ""
                trailing.style = cell.style
                trailing.cont = True
        self.cx += width
        if self.cx >= self.cols:
            self.cx = self.cols - 1
            self.wrap_pending = True
        self.dirty = True

    def _break_wide_at(self, column: int) -> None:
        """Перед записью в колонку разрывает широкую пару, которая её занимает."""
        row = self.grid[self.cy]
        if column < len(row) and getattr(row[column], "cont", False):
            head = column - 1
            while head >= 0 and getattr(row[head], "cont", False):
                head -= 1
            if head >= 0:
                row[head].ch = " "
                row[head].style = None
            row[column].cont = False
        trailing = column + 1
        if trailing < len(row) and getattr(row[trailing], "cont", False):
            row[trailing].ch = " "
            row[trailing].style = None
            row[trailing].cont = False

    def _linefeed(self) -> None:
        if self.cy == self.rows - 1:
            self._scroll()
        else:
            self.cy += 1

    def carriage_return(self) -> None:
        self.cx = 0
        self.wrap_pending = False

    def backspace(self) -> None:
        if self.cx > 0:
            self.cx -= 1
            self.wrap_pending = False

    def tab(self) -> None:
        stop = (self.cx // 8 + 1) * 8
        while self.cx < min(stop, self.cols - 1):
            self.write(" ")

    def erase_line(self, mode: int) -> None:
        row = self.grid[self.cy]
        if mode == 0:
            span = range(self.cx, self.cols)
        elif mode == 1:
            span = range(0, self.cx + 1)
        else:
            span = range(0, self.cols)
        for x in span:
            row[x] = Cell()
        self.dirty = True

    def erase_display(self, mode: int) -> None:
        if mode == 2 or mode == 3:
            self.grid = [_blank_row(self.cols) for _ in range(self.rows)]
            self.cx = self.cy = 0
        elif mode == 0:
            self.erase_line(0)
            for y in range(self.cy + 1, self.rows):
                self.grid[y] = _blank_row(self.cols)
        elif mode == 1:
            self.erase_line(1)
            for y in range(0, self.cy):
                self.grid[y] = _blank_row(self.cols)
        self.dirty = True

    def move(self, dy: int = 0, dx: int = 0) -> None:
        self.cy = max(0, min(self.rows - 1, self.cy + dy))
        self.cx = max(0, min(self.cols - 1, self.cx + dx))
        self.wrap_pending = False

    def move_to(self, row: Optional[int] = None, col: Optional[int] = None) -> None:
        if row is not None:
            self.cy = max(0, min(self.rows - 1, row))
            self.wrap_pending = False
        if col is not None:
            self.cx = max(0, min(self.cols - 1, col))
            self.wrap_pending = False

    # ------------------------------------------------------------------- SGR
    def sgr(self, params: List[int]) -> None:
        if not params:
            params = [0]
        i = 0
        while i < len(params):
            p = params[i]
            if p == 0:
                self.style = {}
            elif p == 1:
                self.style["bold"] = True
            elif p == 2:
                self.style["dim"] = True
            elif p == 3:
                self.style["italic"] = True
            elif p == 4:
                self.style["underline"] = True
            elif p == 7:
                self.style["reverse"] = True
            elif p == 9:
                self.style["strike"] = True
            elif p in (21, 22):
                self.style.pop("bold", None)
                self.style.pop("dim", None)
            elif p == 23:
                self.style.pop("italic", None)
            elif p == 24:
                self.style.pop("underline", None)
            elif p == 27:
                self.style.pop("reverse", None)
            elif p == 29:
                self.style.pop("strike", None)
            elif 30 <= p <= 37:
                self.style["fg"] = ("ansi", p - 30)
            elif p == 39:
                self.style.pop("fg", None)
            elif 40 <= p <= 47:
                self.style["bg"] = ("ansi", p - 40)
            elif p == 49:
                self.style.pop("bg", None)
            elif 90 <= p <= 97:
                self.style["fg"] = ("ansi", p - 90 + 8)
            elif 100 <= p <= 107:
                self.style["bg"] = ("ansi", p - 100 + 8)
            elif p in (38, 48):
                key = "fg" if p == 38 else "bg"
                if i + 1 < len(params) and params[i + 1] == 5 and i + 2 < len(params):
                    self.style[key] = ("ansi", params[i + 2] & 0xFF)
                    i += 2
                elif i + 1 < len(params) and params[i + 1] == 2 and i + 4 < len(params):
                    r, g, b = params[i + 2], params[i + 3], params[i + 4]
                    self.style[key] = ("rgb", r, g, b)
                    i += 4
            i += 1

    # ------------------------------------------------------------------ разбор
    _CSI_RE = re.compile(r"\[([0-9;?]*)([@-~])")

    def feed(self, text: str) -> None:
        if self._pending:
            text = self._pending + text
            self._pending = ""
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == "\x1b":
                nxt = self._escape(text, i)
                if nxt < 0:
                    self._pending = text[i:]
                    return
                i = nxt
            elif ch == "\r":
                self.carriage_return()
                i += 1
            elif ch == "\n":
                self._linefeed()
                i += 1
            elif ch == "\b":
                self.backspace()
                i += 1
            elif ch == "\t":
                self.tab()
                i += 1
            elif ch == "\x07":
                i += 1
            elif ord(ch) < 32 or ord(ch) == 127:
                i += 1
            else:
                self.write(ch)
                i += 1
        self.dirty = True

    def _escape(self, text: str, i: int) -> int:
        n = len(text)
        if i + 1 >= n:
            return -1
        nxt = text[i + 1]
        if nxt == "[":
            m = self._CSI_RE.match(text, i + 1)
            if not m:
                tail = text[i + 2 :]
                if all(c.isdigit() or c in ";?" for c in tail):
                    return -1
                return i + 2
            self._csi(m.group(1), m.group(2))
            return m.end()
        if nxt == "]":  # OSC — заголовок или гиперссылка
            end = i + 2
            while end < n and text[end] not in ("\x07", "\x1b"):
                end += 1
            if end >= n:
                return -1
            body = text[i + 2 : end]
            if text[end] == "\x1b":
                # ST = ESC \; хвост без второго байта ждём целиком
                if end + 1 >= n:
                    return -1
                consumed = end + 2
            else:
                consumed = end + 1
            if body.startswith("0;"):
                self.title = body[2:]
            return consumed
        if nxt in "()#":
            return i + 3
        if nxt == "7" or nxt == "8":
            return i + 2
        return i + 2

    def _csi(self, params_raw: str, final: str) -> None:
        private = params_raw.startswith("?")
        raw = params_raw.lstrip("?")
        params = [int(x) if x else 0 for x in raw.split(";")] if raw else []
        first = params[0] if params else 0
        n = first if first else 1
        if final == "m":
            self.sgr(params)
        elif final == "A":
            self.move(dy=-n)
        elif final == "B":
            self.move(dy=n)
        elif final == "C":
            self.move(dx=n)
        elif final == "D":
            self.move(dx=-n)
        elif final == "E":
            self.move(dy=n)
            self.carriage_return()
        elif final == "F":
            self.move(dy=-n)
            self.carriage_return()
        elif final == "G":
            self.move_to(col=n - 1)
        elif final in ("H", "f"):
            row = (params[0] if len(params) > 0 and params[0] else 1) - 1
            col = (params[1] if len(params) > 1 and params[1] else 1) - 1
            self.move_to(row=row, col=col)
        elif final == "d":
            self.move_to(row=n - 1)
        elif final == "J":
            self.erase_display(0 if not params else params[0])
        elif final == "K":
            self.erase_line(0 if not params else params[0])
        elif final == "X":
            row = self.grid[self.cy]
            for x in range(self.cx, min(self.cols, self.cx + n)):
                row[x] = Cell()
            self.dirty = True
        elif final in ("h", "l") and private and params and params[0] == 25:
            self.cursor_visible = final == "h"

    # --------------------------------------------------------------- чтение
    def visible_lines(self, offset: int = 0) -> List[Tuple[str, List[Tuple[int, int, Optional[Dict[str, object]]]]]]:
        """Видимые строки с учётом прокрутки истории.

        offset=0 — нижняя (живая) часть экрана.
        Возвращает список (текст, список (начало, конец, стиль)).
        """
        offset = max(0, min(offset, len(self.history)))
        combined = self.history + self.grid
        end = len(combined) - offset
        rows = combined[max(0, end - self.rows) : end]
        if len(rows) < self.rows:
            rows = rows + [_blank_row(self.cols) for _ in range(self.rows - len(rows))]
        result = []
        for row in rows:
            text_chars: List[str] = []
            spans: List[Tuple[int, int, Optional[Dict[str, object]]]] = []
            current: Optional[Dict[str, object]] = None
            start = 0
            position = 0
            for cell in row:
                if getattr(cell, "cont", False):
                    continue
                ch = cell.ch if cell.ch else " "
                if cell.style != current:
                    if current is not None and position > start:
                        spans.append((start, position, current))
                    current = cell.style
                    start = position
                text_chars.append(ch)
                position += len(ch)
            if current is not None:
                spans.append((start, position, current))
            line = "".join(text_chars).rstrip()
            narrow = [(a, min(b, len(line)), s) for a, b, s in spans if a < len(line)]
            result.append((line, narrow))
        return result

    def plain_text(self, offset: int = 0) -> str:
        return "\n".join(line for line, _ in self.visible_lines(offset)).rstrip("\n")
