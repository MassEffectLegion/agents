# -*- coding: utf-8 -*-
"""hive_agent.mcp.session — JSON-RPC 2.0 поверх NDJSON-транспорта.

Спека §3.2/§3.6: монотонный id в пределах сервера, слот ожидания на id,
таймаут закрывает слот ошибкой `timeout`, поздний ответ игнорируется и
логируется. Нотификации (без id) -> on_notification. Ответ с неизвестным id ->
игнор. Ответ, где есть и result, и error -> считаем ошибкой.
"""
from __future__ import annotations

import threading
import time

from . import config as C


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__("JSON-RPC %s: %s" % (code, message))
        self.code = code
        self.message = message


class _Slot:
    __slots__ = ("event", "result", "error", "expired", "created")

    def __init__(self):
        self.event = threading.Event()
        self.result = None
        self.error = None
        self.expired = False
        self.created = time.monotonic()


class Session:
    """JSON-RPC-сессия одного MCP-сервера."""

    def __init__(self, transport, on_notification=None, on_log=None):
        self.transport = transport
        self.on_notification = on_notification
        self.on_log = on_log
        self._lock = threading.Lock()
        self._pending = {}
        self._next_id = 0
        self._closed = False
        self._late = 0

    # ------------------------------------------------------------------ #
    # Входящие кадры (вызывает transport.on_frame)
    # ------------------------------------------------------------------ #
    def handle_frame(self, obj: dict):
        if not isinstance(obj, dict):
            return
        mid = obj.get("id")
        has_result = "result" in obj
        has_error = "error" in obj

        if mid is None:
            # нотификация сервера
            method = obj.get("method")
            if method and self.on_notification:
                try:
                    self.on_notification(method, obj.get("params") or {})
                except Exception:
                    pass
            return

        with self._lock:
            slot = self._pending.pop(mid, None)
        if slot is None:
            self._late += 1
            self._log("debug", "ответ с неизвестным/просроченным id=%r — игнорирован" % (mid,))
            return

        if has_result and has_error:
            self._log("warning", "кадр с id=%r содержит и result, и error — считаем ошибкой" % (mid,))
            slot.error = RpcError(-32603, "invalid response: both result and error")
        elif has_error:
            err = obj.get("error") or {}
            if isinstance(err, dict):
                slot.error = RpcError(err.get("code", -32603), err.get("message", "error"))
            else:
                slot.error = RpcError(-32603, str(err))
        else:
            slot.result = obj.get("result")
        slot.event.set()

    # ------------------------------------------------------------------ #
    # Исходящие
    # ------------------------------------------------------------------ #
    def _alloc_id(self) -> int:
        with self._lock:
            self._next_id += 1
            return self._next_id

    def notify(self, method: str, params=None) -> bool:
        """Нотификация (без id) — ответа не ждём."""
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        return self.transport.send(msg)

    def request(self, method: str, params=None, timeout: float = 30.0):
        """(result, error). error — RpcError | TimeoutError | RuntimeError.

        Никогда не бросает наружу.
        """
        if self._closed:
            return None, RuntimeError("сессия закрыта")
        mid = self._alloc_id()
        slot = _Slot()
        with self._lock:
            self._pending[mid] = slot
        msg = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            msg["params"] = params
        if not self.transport.send(msg):
            with self._lock:
                self._pending.pop(mid, None)
            return None, RuntimeError("канал записи закрыт (сервер упал)")

        ok = slot.event.wait(timeout=timeout)
        if not ok:
            with self._lock:
                self._pending.pop(mid, None)
            slot.expired = True
            self._log("warning", "timeout %.1fs: %s (id=%s)" % (timeout, method, mid))
            return None, TimeoutError("timeout %gs" % timeout)
        if slot.error is not None:
            return None, slot.error
        return slot.result, None

    def cancel_all(self, reason="сессия закрыта"):
        """Закрыть все ожидающие слоты (при падении/остановке сервера)."""
        with self._lock:
            slots = list(self._pending.values())
            self._pending.clear()
        for s in slots:
            if not s.event.is_set():
                s.error = RuntimeError(reason)
                s.event.set()

    def close(self):
        self._closed = True
        self.cancel_all("сессия закрыта")

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    @property
    def late_responses(self) -> int:
        return self._late

    def _log(self, level, msg):
        if self.on_log:
            try:
                self.on_log(level, msg)
            except Exception:
                pass
