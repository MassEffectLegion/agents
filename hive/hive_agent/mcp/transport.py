# -*- coding: utf-8 -*-
"""hive_agent.mcp.transport — stdio/NDJSON транспорт MCP-сервера.

Спека §3.2: ТОЛЬКО NDJSON (кадр = строка, терминатор \\n, \\r отбрасывается,
UTF-8, BOM отбрасывается, пустые строки игнорируются). Первая непустая строка
stdout с "Content-Length:" -> несовместимый фрейминг (LSP), БЕЗ retry и без
автопереключения. shell=False всегда. Два daemon-потока чтения (stdout/stderr),
кольцо stderr 64 КБ (deadlock на болтливом stderr — риск R2).
"""
from __future__ import annotations

import collections
import json
import os
import subprocess
import threading
import time

from . import config as C

_CREATE_NO_WINDOW = 0x08000000  # Windows: не показывать консольное окно (R1)


class TransportError(Exception):
    pass


class Transport:
    """Процесс MCP-сервера + NDJSON-кадры.

    Колбэки (все опциональны, вызываются из потоков чтения):
      on_frame(obj: dict)            — валидный JSON-объект-кадр
      on_bad_frame(text: str)        — невалидный кадр (битый JSON / не объект)
      on_protocol_mismatch(reason)   — несовместимый фрейминг (Content-Length)
      on_oversized(bytes_len)        — кадр > max_frame_bytes
      on_stderr(line: str)           — строка stderr (уже с маскированием)
      on_exit(reason: str)           — процесс завершился / stdin сломан
    """

    def __init__(self, command, args=None, cwd=None, env=None,
                 max_frame_bytes=C.MAX_FRAME_BYTES,
                 on_frame=None, on_bad_frame=None, on_protocol_mismatch=None,
                 on_oversized=None, on_stderr=None, on_exit=None):
        self.command = command
        self.args = list(args or [])
        self.cwd = cwd
        self.env = env
        self.max_frame_bytes = int(max_frame_bytes or C.MAX_FRAME_BYTES)
        self.on_frame = on_frame
        self.on_bad_frame = on_bad_frame
        self.on_protocol_mismatch = on_protocol_mismatch
        self.on_oversized = on_oversized
        self.on_stderr = on_stderr
        self.on_exit = on_exit

        self.proc = None
        self._wlock = threading.Lock()
        self._ring = collections.deque()
        self._ring_bytes = 0
        self._ring_lock = threading.Lock()
        self._threads = []
        self._closed = False
        self._exit_notified = False
        self._first_line_checked = False
        self._mismatch = False
        self.bad_frames = 0
        self.frames_in = 0
        self.frames_out = 0

    # ------------------------------------------------------------------ #
    # Запуск
    # ------------------------------------------------------------------ #
    def start(self):
        """Popen(shell=False). FileNotFoundError -> TransportError('команда не найдена')."""
        kwargs = dict(
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=self.cwd, env=self.env, shell=False, bufsize=-1,
        )
        if os.name == "nt":
            kwargs["creationflags"] = _CREATE_NO_WINDOW
        try:
            self.proc = subprocess.Popen([self.command] + self.args, **kwargs)
        except FileNotFoundError:
            raise TransportError("команда не найдена: %s" % self.command)
        except PermissionError as e:
            raise TransportError("нет прав на запуск %s: %s" % (self.command, e))
        except OSError as e:
            raise TransportError("не удалось запустить %s: %s" % (self.command, e))

        t_out = threading.Thread(target=self._read_stdout, name="mcp-stdout",
                                 daemon=True)
        t_err = threading.Thread(target=self._read_stderr, name="mcp-stderr",
                                 daemon=True)
        t_out.start()
        t_err.start()
        self._threads = [t_out, t_err]
        return self.proc

    # ------------------------------------------------------------------ #
    # Чтение stdout: NDJSON-кадры
    # ------------------------------------------------------------------ #
    def _read_stdout(self):
        stream = self.proc.stdout
        limit = self.max_frame_bytes + 1
        try:
            while True:
                try:
                    raw = stream.readline(limit)
                except (ValueError, OSError):
                    break
                if not raw:
                    break  # EOF
                oversized = False
                if not raw.endswith(b"\n") and len(raw) >= limit:
                    oversized = True
                    # дочитываем остаток строки, чтобы не сбить границу кадра
                    drained = 0
                    while True:
                        try:
                            chunk = stream.readline(limit)
                        except (ValueError, OSError):
                            chunk = b""
                        if not chunk:
                            break
                        drained += len(chunk)
                        if chunk.endswith(b"\n") or drained > 64 * 1024 * 1024:
                            break
                if oversized:
                    self._safe(self.on_oversized, len(raw))
                    continue

                line = raw.rstrip(b"\r\n")
                if line.startswith(b"\xef\xbb\xbf"):
                    line = line[3:]
                if not line.strip():
                    continue  # пустые строки игнорируются

                # --- детект запрещённого LSP-фрейминга (первая непустая строка) ---
                if not self._first_line_checked:
                    self._first_line_checked = True
                    if line.lstrip().lower().startswith(b"content-length:"):
                        self._mismatch = True
                        self._safe(self.on_protocol_mismatch,
                                   "сервер использует LSP-фрейминг (Content-Length), "
                                   "MCP-stdio требует NDJSON")
                        break

                try:
                    text = line.decode("utf-8", errors="replace")
                except Exception:
                    text = repr(line[:200])
                try:
                    obj = json.loads(text)
                except Exception:
                    self.bad_frames += 1
                    self._safe(self.on_bad_frame, text[:200])
                    continue
                if not isinstance(obj, dict) or "jsonrpc" not in obj:
                    self.bad_frames += 1
                    self._safe(self.on_bad_frame, text[:200])
                    continue
                self.bad_frames = 0
                self.frames_in += 1
                self._safe(self.on_frame, obj)
        finally:
            if not self._mismatch and not self._closed:
                self._notify_exit("EOF на stdout")

    # ------------------------------------------------------------------ #
    # Чтение stderr: кольцо 64 КБ + лог (маскирование)
    # ------------------------------------------------------------------ #
    def _read_stderr(self):
        stream = self.proc.stderr
        try:
            while True:
                try:
                    raw = stream.readline(8192)
                except (ValueError, OSError):
                    break
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                self._push_ring(line)
                self._safe(self.on_stderr, C.mask_text(line))
        except Exception:
            pass

    def _push_ring(self, line: str):
        data = (line + "\n").encode("utf-8", errors="replace")
        with self._ring_lock:
            self._ring.append(data)
            self._ring_bytes += len(data)
            while self._ring_bytes > C.STDERR_RING_BYTES and self._ring:
                old = self._ring.popleft()
                self._ring_bytes -= len(old)

    def stderr_tail(self, max_bytes=8192) -> str:
        """Хвост кольца stderr (для UI/лога)."""
        with self._ring_lock:
            data = b"".join(self._ring)
        if len(data) > max_bytes:
            data = data[-max_bytes:]
        return data.decode("utf-8", errors="replace")

    # ------------------------------------------------------------------ #
    # Запись кадра
    # ------------------------------------------------------------------ #
    def send(self, obj) -> bool:
        """Кадр NDJSON в stdin. False — процесс/канал сломан (on_exit уже вызван)."""
        if self.proc is None or self.proc.stdin is None or self._closed:
            return False
        try:
            payload = json.dumps(obj, ensure_ascii=False,
                                 separators=(",", ":")).encode("utf-8") + b"\n"
        except Exception:
            return False
        with self._wlock:
            try:
                self.proc.stdin.write(payload)
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                self._notify_exit("BrokenPipeError при записи в stdin")
                return False
        self.frames_out += 1
        return True

    # ------------------------------------------------------------------ #
    # Состояние / остановка
    # ------------------------------------------------------------------ #
    def poll(self):
        if self.proc is None:
            return -1
        return self.proc.poll()

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def close_stdin(self):
        try:
            if self.proc and self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass

    def terminate(self):
        try:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
        except Exception:
            pass

    def kill(self):
        try:
            if self.proc and self.proc.poll() is None:
                self.proc.kill()
        except Exception:
            pass

    def wait(self, timeout=None):
        try:
            if self.proc:
                return self.proc.wait(timeout=timeout)
        except Exception:
            return None
        return None

    def join_readers(self, timeout=2.0):
        for t in self._threads:
            try:
                t.join(timeout=timeout)
            except Exception:
                pass

    def shutdown(self, grace=5.0):
        """Мягкая -> жёсткая остановка (спека §3.3)."""
        self._closed = True
        self.close_stdin()
        if self.proc is None:
            return
        try:
            self.proc.wait(timeout=grace)
        except Exception:
            self.terminate()
            try:
                self.proc.wait(timeout=2.0)
            except Exception:
                self.kill()
                try:
                    self.proc.wait(timeout=2.0)
                except Exception:
                    pass
        self.join_readers(2.0)

    # ------------------------------------------------------------------ #
    def _notify_exit(self, reason: str):
        if self._exit_notified:
            return
        self._exit_notified = True
        self._safe(self.on_exit, reason)

    @staticmethod
    def _safe(fn, *a):
        if fn is None:
            return
        try:
            fn(*a)
        except Exception:
            pass
