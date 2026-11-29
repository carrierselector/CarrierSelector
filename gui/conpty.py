"""Псевдоконсоль Windows (ConPTY) без сторонних зависимостей.

Модуль импортируется на любой платформе: Win32-функции разрешаются только
при запуске на Windows. Даёт то, чего не могут дать обычные pipes — настоящее
управляющее устройство для дочернего CLI: Ctrl+C доставляется как сигнал,
программа видит терминал, размер окна передаётся в приложение.

Ограничение: реализация проверена статически и на подставных вызовах Win32
(fake-Win32); нативное окно Windows не исполнялось, удалённый CI не запускался.
На macOS собрать и запустить ConPTY невозможно.
"""

from __future__ import annotations

import codecs
import ctypes
import os
import queue
import subprocess
import threading
import time

IS_WINDOWS = os.name == "nt"

EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
HANDLE_FLAG_INHERIT = 0x00000001
STILL_ACTIVE = 259

# Сколько времени даётся клиенту после подтверждения остановки до TerminateProcess.
ACK_GRACE = 2.0

# Сколько времени фоновая дочистка ждёт выхода потоков ввода-вывода, прежде чем
# сдаться: дескрипторы останутся открытыми до конца процесса, но не будут
# переиспользованы под живым вводом-выводом.
REAP_TIMEOUT = 60.0


class ConPtyError(RuntimeError):
    """ConPTY недоступен или не смог запустить процесс."""


def _load():
    if not IS_WINDOWS:
        raise ConPtyError("ConPTY доступен только на Windows")
    import ctypes.wintypes as wt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class COORD(ctypes.Structure):
        _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wt.DWORD),
            ("lpReserved", wt.LPWSTR),
            ("lpDesktop", wt.LPWSTR),
            ("lpTitle", wt.LPWSTR),
            ("dwX", wt.DWORD),
            ("dwY", wt.DWORD),
            ("dwXSize", wt.DWORD),
            ("dwYSize", wt.DWORD),
            ("dwXCountChars", wt.DWORD),
            ("dwYCountChars", wt.DWORD),
            ("dwFillAttribute", wt.DWORD),
            ("dwFlags", wt.DWORD),
            ("wShowWindow", wt.WORD),
            ("cbReserved2", wt.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
            ("hStdInput", wt.HANDLE),
            ("hStdOutput", wt.HANDLE),
            ("hStdError", wt.HANDLE),
        ]

    class STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wt.HANDLE),
            ("hThread", wt.HANDLE),
            ("dwProcessId", wt.DWORD),
            ("dwThreadId", wt.DWORD),
        ]

    kernel32.CreatePseudoConsole.argtypes = [
        COORD, wt.HANDLE, wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
    kernel32.CreatePseudoConsole.restype = ctypes.c_long
    kernel32.ResizePseudoConsole.argtypes = [wt.HANDLE, COORD]
    kernel32.ResizePseudoConsole.restype = ctypes.c_long
    kernel32.ClosePseudoConsole.argtypes = [wt.HANDLE]
    kernel32.ClosePseudoConsole.restype = None
    kernel32.CreatePipe.argtypes = [
        ctypes.POINTER(wt.HANDLE), ctypes.POINTER(wt.HANDLE), ctypes.c_void_p, wt.DWORD]
    kernel32.CreatePipe.restype = wt.BOOL
    kernel32.SetHandleInformation.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD]
    kernel32.SetHandleInformation.restype = wt.BOOL
    kernel32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.c_size_t)]
    kernel32.InitializeProcThreadAttributeList.restype = wt.BOOL
    kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p, wt.DWORD, ctypes.c_size_t, ctypes.c_void_p,
        ctypes.c_size_t, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t)]
    kernel32.UpdateProcThreadAttribute.restype = wt.BOOL
    kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel32.DeleteProcThreadAttributeList.restype = None
    kernel32.CreateProcessW.argtypes = [
        wt.LPCWSTR, wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wt.BOOL, wt.DWORD,
        ctypes.c_void_p, wt.LPCWSTR, ctypes.POINTER(STARTUPINFOEXW),
        ctypes.POINTER(PROCESS_INFORMATION)]
    kernel32.CreateProcessW.restype = wt.BOOL
    kernel32.ReadFile.argtypes = [
        wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    kernel32.ReadFile.restype = wt.BOOL
    kernel32.WriteFile.argtypes = [
        wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    kernel32.WriteFile.restype = wt.BOOL
    kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    kernel32.GetExitCodeProcess.restype = wt.BOOL
    kernel32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
    kernel32.TerminateProcess.restype = wt.BOOL
    kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel32.WaitForSingleObject.restype = wt.DWORD
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL
    kernel32.CancelIoEx.argtypes = [wt.HANDLE, ctypes.c_void_p]
    kernel32.CancelIoEx.restype = wt.BOOL
    return kernel32, COORD, STARTUPINFOEXW, PROCESS_INFORMATION


def _quote(argv) -> str:
    return subprocess.list2cmdline([str(part) for part in argv])


def _environment_block(env: dict) -> ctypes.Array:
    items = [f"{key}={value}" for key, value in sorted(env.items()) if value is not None]
    # Блок среды завершается двумя нулями: ctypes добавляет последний сам.
    return ctypes.create_unicode_buffer("\0".join(items) + "\0")


class ConPty:
    """Псевдоконсоль вокруг дочернего процесса."""

    def __init__(self, argv, env, cols=100, rows=30):
        self._k32, self._COORD, self._SIEX, self._PI = _load()
        # Диагностика обмена: тест должен отличать заблокированное чтение
        # от упавшего потока, а не догадываться по пустому выводу.
        self.read_calls = 0
        self.bytes_read = 0
        self.reader_started = False
        self.reader_error = ""
        self.argv = list(argv)
        self.env = dict(env)
        self.cols = max(1, int(cols))
        self.rows = max(1, int(rows))
        self.pid = None
        self._hpc = 0
        self._hprocess = 0
        self._in_write = 0
        self._out_read = 0
        self._queue: queue.Queue = queue.Queue()
        self._outbox: queue.Queue = queue.Queue()
        self._reader = None
        self._writer = None
        self._closed = False
        self._shutdown_started = False
        self._released = False
        self._lock = threading.RLock()
        self._teardown = threading.Lock()
        self._exit_code = None
        self.diagnostics: list[str] = []
        self._start()

    # ------------------------------------------------------------- запуск
    def _start(self) -> None:
        k32 = self._k32
        self._check_platform()
        size = self._COORD(self.cols, self.rows)
        in_read = in_write = out_read = out_write = None
        hpc = ctypes.c_void_p()
        attributes = None
        info = self._PI()
        started = False
        try:
            in_read, in_write = self._pipe()
            out_read, out_write = self._pipe()
            # Наследуются только концы, которые нужны псевдоконсоли; сбой
            # настройки наследственности не должен всплыть позже.
            for handle in (in_write, out_read):
                if not k32.SetHandleInformation(handle, HANDLE_FLAG_INHERIT, 0):
                    raise ConPtyError("SetHandleInformation не удался")

            if k32.CreatePseudoConsole(
                    size, in_read, out_write, 0, ctypes.byref(hpc)) != 0:
                raise ConPtyError("CreatePseudoConsole не удался")

            attributes = self._attributes(hpc)
            startup = self._SIEX()
            startup.StartupInfo.cb = ctypes.sizeof(self._SIEX)
            startup.lpAttributeList = ctypes.cast(attributes, ctypes.c_void_p)

            command = ctypes.create_unicode_buffer(_quote(self.argv))
            block = _environment_block(self.env)
            started = bool(k32.CreateProcessW(
                None, command, None, None, False,
                EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT,
                ctypes.cast(block, ctypes.c_void_p), None,
                ctypes.byref(startup), ctypes.byref(info)))
            if not started:
                self.diagnostics.append(
                    f"CreateProcessW err={ctypes.get_last_error()}")
                raise ConPtyError(f"CreateProcessW не удался: {ctypes.get_last_error()}")
            # Родительские копии концов псевдоконсоли закрываются только после
            # создания процесса: до этого их держит инициализация консоли.
            for handle in (in_read, out_write):
                k32.CloseHandle(handle)
            in_read = out_write = None
        finally:
            if attributes is not None:
                k32.DeleteProcThreadAttributeList(attributes)
            if not started:
                # Любая ошибка на полпути не должна оставлять дескрипторы и
                # псевдоконсоль без владельца.
                for handle in (in_read, in_write, out_read, out_write):
                    if handle:
                        k32.CloseHandle(handle)
                if hpc.value:
                    k32.ClosePseudoConsole(hpc)

        k32.CloseHandle(info.hThread)
        self._hpc = int(hpc.value or 0)
        self._hprocess = int(info.hProcess or 0)
        self._in_write = int(in_write or 0)
        self._out_read = int(out_read or 0)
        self.pid = int(info.dwProcessId)
        if not hasattr(self, "diagnostics"):
            self.diagnostics = []
        self.diagnostics.append(
            f"handles in_write={self._in_write} out_read={self._out_read} pid={self.pid}")
        # Передача владения: сбой запуска потока не должен оставлять процесс,
        # псевдоконсоль и дескрипторы без владельца.
        reader = writer = None
        try:
            reader = threading.Thread(target=self._read_loop, daemon=True)
            writer = threading.Thread(target=self._write_loop, daemon=True)
            reader.start()
            self._reader = reader
            writer.start()
            self._writer = writer
        except BaseException:
            self._reader = reader if reader is not None and reader.is_alive() else None
            self._writer = writer if writer is not None and writer.is_alive() else None
            self.kill()
            self.close()
            raise

    @staticmethod
    def _check_platform() -> None:
        if not IS_WINDOWS:
            raise ConPtyError("ConPTY доступен только на Windows")

    def _pipe(self):
        """Пара анонимных каналов; наследование не требуется.

        Концы псевдоконсоли передаются в CreatePseudoConsole, клиент получает
        консоль от системы. Родительские концы (in_write, out_read) затем
        лишаются наследования, чтобы не утекать в дочерний процесс.
        """
        read = ctypes.c_void_p()
        write = ctypes.c_void_p()
        if not self._k32.CreatePipe(ctypes.byref(read), ctypes.byref(write), None, 0):
            raise ConPtyError("CreatePipe не удался")
        return int(read.value or 0), int(write.value or 0)

    def _attributes(self, hpc):
        size = ctypes.c_size_t(0)
        self._k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        if not size.value:
            raise ConPtyError("размер списка атрибутов неизвестен")
        buffer = ctypes.create_string_buffer(size.value)
        if not self._k32.InitializeProcThreadAttributeList(
                buffer, 1, 0, ctypes.byref(size)):
            raise ConPtyError("InitializeProcThreadAttributeList не удался")
        if not self._k32.UpdateProcThreadAttribute(
                buffer, 0, PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
                ctypes.c_void_p(hpc.value), ctypes.sizeof(ctypes.c_void_p),
                None, None):
            self._k32.DeleteProcThreadAttributeList(buffer)
            raise ConPtyError("UpdateProcThreadAttribute не удался")
        return buffer

    # ------------------------------------------------------------- обмен
    def _read_loop(self) -> None:
        try:
            self._read_loop_body()
        except BaseException as exc:  # noqa: BLE001 - диагностика не должна теряться
            import traceback

            self.reader_error = repr(exc)
            self.diagnostics.append(
                f"read_loop: {exc!r} {traceback.format_exc(limit=3)}")
            self._queue.put(b"")

    def _read_loop_body(self) -> None:
        self.reader_started = True
        buffer = ctypes.create_string_buffer(8192)
        read = ctypes.c_ulong(0)
        handle = self._out_read
        # Читаем до конца потока: ClosePseudoConsole ждёт, пока труба не будет
        # вычитана, иначе закрытие зависает на заполненном буфере.
        while handle:
            ok = self._k32.ReadFile(
                handle, buffer, len(buffer), ctypes.byref(read), None)
            self.read_calls += 1
            if not ok or read.value == 0:
                self.diagnostics.append(
                    f"ReadFile #{self.read_calls} ok={bool(ok)} read={read.value} "
                    f"err={ctypes.get_last_error()} exit={self._exit_code}")
                break
            self.bytes_read += read.value
            self._queue.put(bytes(buffer[: read.value]))
        self._queue.put(b"")

    def _write_loop(self) -> None:
        while not self._closed:
            data = self._outbox.get()
            if data is None:
                return
            offset = 0
            while offset < len(data) and not self._closed:
                chunk = data[offset: offset + 4096]
                written = ctypes.c_ulong(0)
                buffer = ctypes.create_string_buffer(chunk, len(chunk))
                if not self._k32.WriteFile(
                        self._in_write, buffer, len(chunk), ctypes.byref(written), None):
                    return
                offset += max(1, written.value)

    def read(self, limit: int = 65536) -> bytes:
        chunks = []
        while len(b"".join(chunks)) < limit:
            try:
                chunk = self._queue.get_nowait()
            except queue.Empty:
                break
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)

    def send(self, data: bytes) -> None:
        if data and not self._closed:
            self._outbox.put(bytes(data))

    def interrupt(self) -> None:
        self.send(b"\x03")

    def resize(self, cols: int, rows: int) -> bool:
        """Меняет размер псевдоконсоли; False — Windows запрос отклонил."""
        cols = min(32767, max(1, int(cols)))
        rows = min(32767, max(1, int(rows)))
        with self._lock:
            self.cols, self.rows = cols, rows
            if self._closed or not self._hpc:
                return False
            result = self._k32.ResizePseudoConsole(
                self._hpc, self._COORD(cols, rows))
            return int(result) == 0

    def poll(self):
        with self._lock:
            if not self._hprocess:
                return self._exit_code
            code = ctypes.c_ulong(0)
            if not self._k32.GetExitCodeProcess(self._hprocess, ctypes.byref(code)):
                return None
            if code.value == STILL_ACTIVE:
                return None
            self._exit_code = int(code.value)
            return self._exit_code

    def kill(self) -> bool:
        """Аварийное завершение процесса без закрытия дескрипторов.

        True — процесс снят: оба вызова Windows завершились успешно.
        """
        with self._lock:
            process = self._hprocess
        if not process:
            return True
        terminated = bool(self._k32.TerminateProcess(process, 1))
        waited = int(self._k32.WaitForSingleObject(process, 5000))
        return terminated and waited == 0

    def terminate(self, grace: float = 5.0, confirmed=None) -> bool:
        """Мягкая остановка: Ctrl+C, ожидание, закрытие только после неё.

        Возвращает True, если псевдоконсоль закрыта. Без подтверждения (и без
        выхода процесса) ничего не убивается: очистка операции доигрывается.
        """
        if self.poll() is not None:
            self.close()
            return True
        self.send(b"\x03")
        deadline = time.time() + grace
        while time.time() < deadline:
            if self.poll() is not None:
                self.close()
                return True
            if confirmed is not None and confirmed():
                return self._await_exit(ACK_GRACE)
            time.sleep(0.05)
        return False

    def _await_exit(self, timeout: float) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.poll() is not None:
                self.close()
                return True
            time.sleep(0.05)
        self.kill()
        self.close()
        return True

    def _stop_reader_for_close(self) -> bool:
        """Останавливает читателя, когда клиента не удалось завершить.

        True — читатель вышел и его дескриптор закрыт. False — ввод-вывод ещё
        идёт: дескриптор остаётся учтённым, закрытие консоли откладывается до
        следующей попытки, чтобы не закрывать handle под живым ReadFile.
        """
        with self._lock:
            out_read = self._out_read
            reader = self._reader
        if not out_read or reader is None:
            return True
        self._cancel_io(out_read)
        if not self._join(reader, 1.0):
            return False
        with self._lock:
            if self._out_read == out_read:
                self._out_read = 0
        self._k32.CloseHandle(out_read)
        return True

    def _cancel_io(self, handle) -> None:
        """Отменяет висящие ReadFile/WriteFile на этом дескрипторе."""
        if not handle:
            return
        cancel = getattr(self._k32, "CancelIoEx", None)
        if cancel is None:
            return
        try:
            cancel(handle, None)
        except Exception:
            pass

    @staticmethod
    def _join(thread, timeout: float = 5.0) -> bool:
        """True, если поток действительно завершился."""
        if thread is None:
            return True
        if thread is threading.current_thread():
            return False
        try:
            thread.join(timeout)
        except RuntimeError:
            # Поток не запускался: ввода-вывода у него нет, дескрипторы свободны.
            return True
        return not thread.is_alive()

    def _release_handles(self, blocking: bool = True) -> bool:
        """Закрывает дескрипторы, только если потоки ввода-вывода уже вышли."""
        if blocking:
            reader_done = self._join(self._reader)
            writer_done = self._join(self._writer)
        else:
            reader_done = not self._thread_alive(self._reader)
            writer_done = not self._thread_alive(self._writer)
        doomed = []
        with self._lock:
            # Дескриптор сначала снимается с учёта и только потом закрывается:
            # параллельный вызов не должен получить тот же номер повторно.
            # Дескриптор процесса нужен, пока консоль открыта: по нему poll()
            # отличает живой клиент от завершившегося. Отпускаем только после
            # ClosePseudoConsole, иначе повторная попытка сочла бы процесс
            # мёртвым и закрыла консоль под живым читателем.
            if self._hprocess and not self._hpc:
                doomed.append(self._hprocess)
                self._hprocess = 0
            if writer_done and self._in_write:
                doomed.append(self._in_write)
                self._in_write = 0
            if reader_done and self._out_read:
                doomed.append(self._out_read)
                self._out_read = 0
            if not (self._hprocess or self._in_write or self._out_read):
                self._released = True
            released = self._released
        for handle in doomed:
            self._k32.CloseHandle(handle)
        return released

    @staticmethod
    def _thread_alive(thread) -> bool:
        if thread is None or thread is threading.current_thread():
            return False
        try:
            return bool(thread.is_alive())
        except RuntimeError:
            return False

    def _schedule_reaper(self) -> None:
        """Дочищает дескрипторы, если теардаун прервался или поток ещё жив."""
        def reap():
            deadline = time.time() + REAP_TIMEOUT
            while time.time() < deadline:
                try:
                    self._close_native()
                except Exception:
                    time.sleep(0.2)
                    continue
                if self._released:
                    return
                time.sleep(0.2)

        reaper = threading.Thread(target=reap, name="conpty-reaper", daemon=True)
        reaper.start()

    def close(self) -> None:
        with self._lock:
            first = not self._closed
            self._closed = True
            # Дочистка разрешена только после того, как теардаун уже выполнялся:
            # иначе она закроет те же дескрипторы параллельно с первичным close().
            can_retry = self._shutdown_started and not self._released
        if not first and not can_retry:
            return
        released = False
        try:
            self._close_native()
            released = self._released
        finally:
            # Сбой внутри теардауна (например, прерывание на ожидании потоков)
            # не должен оставлять дескрипторы без владельца: дочистка ставится
            # в очередь всегда, а исходное исключение уходит вызывающему.
            with self._lock:
                self._shutdown_started = True
            if not released:
                self._schedule_reaper()

    def _close_native(self) -> None:
        """Снимает консоль и процесс, затем отпускает вышедшие потоки.

        Идемпотентно: каждый шаг можно повторить, незавершённая псевдоконсоль
        остаётся учтённой в `_hpc` и будет снята следующей попыткой. Замок
        `_teardown` гарантирует, что нативные вызовы выполняет только один
        поток: иначе дочистка и повторный `close()` закрыли бы одну консоль
        дважды. `_lock` при этом не удерживается, чтобы не блокировать
        ожидание потоков.
        """
        with self._teardown:
            self._close_native_locked()

    def _close_native_locked(self) -> None:
        try:
            self._outbox.put_nowait(None)
        except queue.QueueFull:
            pass
        self._close_console()
        # Синхронные ReadFile/WriteFile нельзя отменить закрытием дескриптора:
        # сначала CancelIoEx, затем ждём фактического выхода потоков и только
        # потом отпускаем их дескрипторы.
        with self._lock:
            out_read, in_write = self._out_read, self._in_write
        self._cancel_io(out_read)
        self._cancel_io(in_write)
        self._release_handles(blocking=True)

    def _close_console(self) -> None:
        """Снимает процесс и псевдоконсоль. Прерывание оставляет её учтённой."""
        with self._lock:
            hpc = self._hpc
        if not hpc:
            return
        # ClosePseudoConsole ждёт завершения клиента, поэтому живой процесс
        # сначала снимаем.
        if self.poll() is None and not self.kill() and self.poll() is None:
            # Процесс пережил TerminateProcess (например, отказано в доступе):
            # его вывод может заполнить трубу, и ClosePseudoConsole будет ждать
            # слива. Останавливаем читателя и отпускаем трубу заранее.
            if not self._stop_reader_for_close():
                # Читатель ещё жив: консоль не закрываем, `_hpc` и дескриптор
                # остаются учтёнными, попытку повторит дочистка.
                return
        with self._lock:
            early = self._out_read if self._reader is None else 0
            if early:
                self._out_read = 0
        if early:
            # Читателя нет: остаток вывода вычитывать некому, поэтому отпускаем
            # трубу до закрытия консоли, иначе её закрытие ждёт слива буфера.
            self._k32.CloseHandle(early)
        self._k32.ClosePseudoConsole(hpc)
        with self._lock:
            if self._hpc == hpc:
                self._hpc = 0


class WinPty:
    """Псевдоконсоль Windows через библиотеку winpty (pywinpty).

    Собственная обвязка CreatePseudoConsole на нативном раннере не отдавала
    вывод: клиент завершался, а читающий поток оставался в ReadFile. Winpty —
    та же псевдоконсоль, но с проверенной реализацией обмена. Чтение библиотеки
    блокирующее, поэтому оно вынесено в отдельный поток: окно забирает
    готовые байты и никогда не ждёт терминал.
    """

    BACKEND = "winpty"

    def __init__(self, argv, env, cols=100, rows=30):
        from winpty import PtyProcess

        self.diagnostics = []
        self.argv = list(argv)
        self.env = dict(env)
        self.cols = max(1, int(cols))
        self.rows = max(1, int(rows))
        self._closed = False
        self._chunks = queue.Queue()
        self._stop = threading.Event()
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.read_calls = 0
        self.bytes_read = 0
        self.reader_started = False
        self.reader_error = ""
        self.reader_eof = False
        self.transport_error = ""
        self._exit_status = None
        self._state_lock = threading.Lock()
        self._proc = PtyProcess.spawn(
            list(argv), env=dict(env), dimensions=(self.rows, self.cols))
        self.pid = int(self._proc.pid)
        # Свой дескриптор процесса: он остаётся действительным и после того,
        # как библиотека освободит собственные, поэтому ожидание выхода не
        # зависит от её внутреннего состояния.
        self._os_handle, open_error = self._open_process(self.pid)
        self._handle_error = open_error
        self.diagnostics.append(
            f"winpty pid={self.pid} handle={self._os_handle} err={open_error or '-'}")
        self._reader = threading.Thread(
            target=self._pump, name="winpty-read", daemon=True)
        self._reader.start()

    # ------------------------------------------------------------- чтение
    def _pump(self) -> None:
        self.reader_started = True
        try:
            while not self._stop.is_set():
                try:
                    data = self._proc.read(65536)
                except EOFError:
                    # Конец потока доказывает только закрытие канала, не выход
                    # процесса. Ждать здесь wait() нельзя: он опрашивает тот же
                    # ненадёжный признак жизни и может заблокировать поток.
                    self.reader_eof = True
                    return
                except (OSError, ValueError) as exc:
                    self.reader_error = repr(exc)
                    self.diagnostics.append(f"read: {exc!r}")
                    return
                if not data:
                    time.sleep(0.01)
                    continue
                chunk = data.encode("utf-8", "replace") if isinstance(data, str) else data
                self.read_calls += 1
                self.bytes_read += len(chunk)
                self._chunks.put(chunk)
        except BaseException as exc:  # noqa: BLE001 - поток не должен падать молча
            self.reader_error = repr(exc)
            self.diagnostics.append(f"reader crashed: {exc!r}")

    def read(self, limit: int = 65536) -> bytes:
        """Неблокирующая выдача: пустой результат означает «данных пока нет»."""
        out = bytearray()
        while len(out) < limit:
            try:
                chunk = self._chunks.get_nowait()
            except queue.Empty:
                break
            out.extend(chunk)
        return bytes(out)

    # ------------------------------------------------------------- запись
    def send(self, data: bytes) -> None:
        if not data or self._closed:
            return
        try:
            # Ввод приходит кусками: граница может разрезать UTF-8-символ,
            # поэтому декодер хранит незавершённую последовательность.
            text = self._decoder.decode(bytes(data))
            if text:
                self._proc.write(text)
        except (EOFError, OSError, ValueError) as exc:
            self.transport_error = repr(exc)
            self.diagnostics.append(f"write: {exc!r}")

    def interrupt(self) -> None:
        self.send(b"\x03")

    def resize(self, cols: int, rows: int) -> bool:
        try:
            self._proc.setwinsize(max(1, int(rows)), max(1, int(cols)))
            return True
        except (EOFError, OSError, ValueError) as exc:
            self.diagnostics.append(f"resize: {exc!r}")
            return False

    @staticmethod
    def _kernel32():
        """Один типизированный набор Win32: без argtypes HANDLE обрезается."""
        import ctypes
        import ctypes.wintypes as wt

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        kernel32.OpenProcess.restype = wt.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
        kernel32.WaitForSingleObject.restype = wt.DWORD
        kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
        kernel32.GetExitCodeProcess.restype = wt.BOOL
        kernel32.GetProcessId.argtypes = [wt.HANDLE]
        kernel32.GetProcessId.restype = wt.DWORD
        kernel32.CloseHandle.argtypes = [wt.HANDLE]
        kernel32.CloseHandle.restype = wt.BOOL
        return kernel32

    def _open_process(self, pid):
        """Свой дескриптор процесса: (handle, ошибка).

        Дескриптор нужен по-настоящему широкий: усечённый до int на x64
        указывает уже на другой объект, а любой сбой обязан быть виден.
        """
        import ctypes

        kernel32 = self._kernel32()
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        SYNCHRONIZE = 0x00100000
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, int(pid))
        if not handle:
            return 0, f"OpenProcess err={ctypes.get_last_error()}"
        return int(handle), ""

    def _inspect_process(self):
        """Состояние процесса: ('exited', код) | ('alive', None) | ('unknown', None)."""
        import ctypes

        WAIT_OBJECT_0 = 0
        WAIT_TIMEOUT = 0x102
        WAIT_FAILED = 0xFFFFFFFF
        kernel32 = self._kernel32()
        with self._state_lock:
            handle = getattr(self, "_os_handle", 0)
            if not handle:
                return "unknown", None
            wait = int(kernel32.WaitForSingleObject(handle, 0))
            if wait == WAIT_OBJECT_0:
                code = ctypes.wintypes.DWORD(0)
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    self.transport_error = (
                        f"GetExitCodeProcess err={ctypes.get_last_error()}")
                    return "unknown", None
                return "exited", int(code.value)
            if wait == WAIT_TIMEOUT:
                return "alive", None
            error = ctypes.get_last_error()
            detail = "WAIT_FAILED" if wait == WAIT_FAILED else f"wait={wait:#x}"
            self.transport_error = f"{detail} err={error}"
            self.diagnostics.append(self.transport_error)
            return "unknown", None

    def poll(self):
        """Только настоящий код выхода; сбой опроса не выдаётся за успех.

        Признак жизни берётся у собственного дескриптора: WAIT_TIMEOUT —
        процесс работает, WAIT_OBJECT_0 — завершился, и тогда код читается
        без подстановок. WAIT_FAILED и отказ API попадают в transport_error.
        """
        if self._exit_status is not None:
            return self._exit_status
        state, code = self._inspect_process()
        if state == "exited" and code is not None:
            self._exit_status = code
            return code
        if state != "unknown":
            return None
        # Свой дескриптор недоступен: остаётся спросить библиотеку, но её
        # ответ принимается только как настоящий код, а не как признак жизни.
        try:
            status = self._proc.exitstatus
        except (EOFError, OSError, ValueError) as exc:
            if not self.transport_error:
                self.transport_error = repr(exc)
                self.diagnostics.append(f"poll: {exc!r}")
            return None
        if status is None:
            return None
        self._exit_status = int(status)
        return self._exit_status

    def kill(self) -> None:
        try:
            self._proc.terminate(force=True)
            status = self._proc.exitstatus
            if status is not None:
                self._exit_status = int(status)
        except (EOFError, OSError, ValueError) as exc:
            self.diagnostics.append(f"kill: {exc!r}")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        # Итоговый код фиксируется до освобождения дескриптора: после закрытия
        # опрашивать нечего, а повторный OpenProcess по PID может взять уже
        # другой процесс с тем же номером.
        if self._exit_status is None:
            state, code = self._inspect_process()
            if state == "exited":
                self._exit_status = code
        with self._state_lock:
            handle = getattr(self, "_os_handle", 0)
            self._os_handle = 0
            if handle:
                self._kernel32().CloseHandle(handle)
        try:
            self._proc.close()
        except (EOFError, OSError, ValueError):
            pass

    @property
    def eof(self) -> bool:
        return self.reader_eof and self._chunks.empty()
