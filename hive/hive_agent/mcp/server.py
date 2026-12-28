# -*- coding: utf-8 -*-
"""hive_agent.mcp.server — жизненный цикл одного MCP-сервера.

Спека §3.3 (lifecycle/handshake/shutdown), §3.6 (backoff, таймауты, ping),
A6 (sha256-гейт бинарника), A4 (approve — НЕ здесь: гейт в agent_loop).

Статусы: disabled -> starting -> initializing -> ready
         ready -> restarting -> starting (crash/exit)
         shutdown -> stopping -> stopped
         ошибка/таймаут/исчерпание попыток -> failed
"""
from __future__ import annotations

import json
import os
import threading
import time

from . import config as C
from .session import RpcError, Session
from .transport import Transport, TransportError

# статусы
DISABLED = "disabled"
STARTING = "starting"
INITIALIZING = "initializing"
READY = "ready"
RESTARTING = "restarting"
STOPPING = "stopping"
STOPPED = "stopped"
FAILED = "failed"


class McpServer:
    """Один MCP-сервер: процесс + сессия + инвентарь инструментов."""

    def __init__(self, spec, cfg, on_event=None, on_log=None,
                 on_tools_changed=None, on_tool_filtered=None):
        self.spec = spec
        self.cfg = cfg
        self.on_event = on_event
        self.on_log = on_log
        self.on_tools_changed = on_tools_changed
        self.on_tool_filtered = on_tool_filtered

        self._lock = threading.RLock()
        self.status = DISABLED if not spec.enabled else STOPPED
        self.attempt = 0
        self.last_error = ""
        self.server_info = {}
        self.capabilities = {}
        self.tools = []            # сырой список из tools/list
        self.tools_count = 0
        self.hidden_count = 0
        self.started_at = 0.0
        self._restart_at = 0.0
        self._ping_fails = 0
        self._last_ping = 0.0
        self._active = 0
        self._stopping = False
        self._bad_frames = 0
        self._invalid_reason = None

        self.transport = None
        self.session = None
        self._list_changed_at = 0.0

        # невалидный spec (из config.validate_server_spec) -> failed без retry
        for w in (spec.warnings or []):
            if w.startswith("дублирующееся имя сервера"):
                self._invalid_reason = w
            elif "невалидн" in w or "секрет" in w:
                self._invalid_reason = w

    # ------------------------------------------------------------------ #
    # Служебное
    # ------------------------------------------------------------------ #
    def _emit(self, status=None, error=None):
        if status is not None:
            self.status = status
        if self.on_event:
            try:
                self.on_event("mcp_server_status", {
                    "server": self.spec.name,
                    "status": self.status,
                    "attempt": self.attempt,
                    "error": error if error is not None else self.last_error,
                    "tools_count": self.tools_count,
                    "hidden": self.hidden_count,
                })
            except Exception:
                pass

    def _log(self, level, msg):
        if self.on_log:
            try:
                self.on_log(self.spec.name, level, msg)
            except Exception:
                pass

    def status_info(self) -> dict:
        with self._lock:
            return {
                "name": self.spec.name,
                "status": self.status,
                "attempt": self.attempt,
                "error": self.last_error,
                # 0.9.0 (47aa6c4c, B-2/senior alfa): README/UI обещают last_error
                "last_error": self.last_error,
                "tools_count": self.tools_count,
                "hidden": self.hidden_count,
                "server_info": dict(self.server_info),
                "command": self.spec.command,
                "args": list(self.spec.args),
                "cwd": self.spec.cwd,
                "allow": list(self.spec.allow),
                "deny": list(self.spec.deny),
                "enabled": bool(self.spec.enabled),
                "log_path": self.log_path(),
            }

    def log_path(self) -> str:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "hive", "logs", "mcp_%s.log" % self.spec.name)

    # ------------------------------------------------------------------ #
    # Запуск / остановка
    # ------------------------------------------------------------------ #
    def start(self):
        """Неблокирующий запуск (в фоне, R9)."""
        with self._lock:
            if not self.spec.enabled:
                self.status = DISABLED
                self._emit(DISABLED, "")
                return
            if self._invalid_reason:
                self.status = FAILED
                self.last_error = self._invalid_reason
                self._emit(FAILED, self._invalid_reason)
                return
            if self.status in (STARTING, INITIALIZING, READY):
                return
            self._stopping = False
        threading.Thread(target=self._do_start, name="mcp-start-%s" % self.spec.name,
                         daemon=True).start()

    def _do_start(self):
        with self._lock:
            if self._stopping:
                return
            self.status = STARTING
            self.last_error = ""
            self._bad_frames = 0
        self._emit(STARTING, "")

        # --- A6: sha256-гейт бинарника ---
        if self.spec.sha256:
            actual = C.sha256_file(self.spec.command)
            if actual is None:
                self._fail("подмена бинарника: не удалось вычислить sha256 файла %s"
                           % self.spec.command)
                return
            if actual.lower() != self.spec.sha256.lower():
                self._fail("подмена бинарника: sha256 не совпал (%s != %s)"
                           % (actual[:12], self.spec.sha256[:12]))
                return

        env = C.build_child_env(self.spec.env)
        tr = Transport(
            command=self.spec.command, args=self.spec.args, cwd=self.spec.cwd,
            env=env, max_frame_bytes=self.cfg.max_frame_bytes,
            on_frame=self._on_frame, on_bad_frame=self._on_bad_frame,
            on_protocol_mismatch=self._on_protocol_mismatch,
            on_oversized=self._on_oversized, on_stderr=self._on_stderr,
            on_exit=self._on_exit,
        )
        # статус INITIALIZING ставим ДО старта потоков: если процесс умрёт
        # мгновенно, _on_exit увидит корректный статус и не будет двойного счёта
        with self._lock:
            if self._stopping:
                return
            self.status = INITIALIZING
            self.started_at = time.monotonic()
        try:
            tr.start()
        except TransportError as e:
            self._fail(str(e))
            return

        sess = Session(tr, on_notification=self._on_notification,
                       on_log=lambda lvl, m: self._log(lvl, m))
        with self._lock:
            if self._stopping or self.status != INITIALIZING:
                # процесс уже упал (или нас остановили) — выходим без гонки
                try:
                    tr.shutdown(grace=0.5)
                except Exception:
                    pass
                return
            self.transport = tr
            self.session = sess
        self._emit(INITIALIZING, "")

        # --- handshake: initialize -> notifications/initialized -> tools/list ---
        res, err = sess.request("initialize", {
            "protocolVersion": C.PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": C.CLIENT_NAME, "version": C.CLIENT_VERSION},
        }, timeout=self.spec.timeout("initialize"))

        if err is not None:
            if isinstance(err, RpcError) and err.code in (-32600, -32601):
                self._fail("ошибка протокола на initialize: %s" % err)
                return
            if isinstance(err, TimeoutError):
                self._crash("таймаут initialize")
                return
            self._crash("initialize не выполнен: %s" % err)
            return

        if not isinstance(res, dict):
            self._fail("невалидный ответ initialize")
            return
        self.server_info = res.get("serverInfo") or {}
        self.capabilities = res.get("capabilities") or {}
        pv = res.get("protocolVersion")
        if pv and pv != C.PROTOCOL_VERSION:
            self._log("warning", "protocolVersion сервера %r != %r — принимаем (R7)"
                      % (pv, C.PROTOCOL_VERSION))

        # notifications/initialized — строго после ответа initialize
        sess.notify("notifications/initialized")

        if not self.capabilities.get("tools"):
            # сервер без инструментов — не ошибка
            with self._lock:
                self.tools = []
                self.tools_count = 0
                self.status = READY
                self.attempt = 0
            self._emit(READY, "")
            self._notify_tools_changed()
            return

        self._fetch_tools(sess)

    def _fetch_tools(self, sess=None):
        sess = sess or self.session
        if sess is None:
            return
        res, err = sess.request("tools/list", {}, timeout=self.spec.timeout("list"))
        if err is not None:
            if isinstance(err, TimeoutError):
                self._crash("таймаут tools/list")
            else:
                self._crash("tools/list не выполнен: %s" % err)
            return
        tools = []
        if isinstance(res, dict):
            raw = res.get("tools")
            if isinstance(raw, list):
                tools = [t for t in raw if isinstance(t, dict)]
        with self._lock:
            self.tools = tools
            self.tools_count = len(tools)
            self.status = READY
            self.attempt = 0
            self._ping_fails = 0
            self._last_ping = time.monotonic()
        self._emit(READY, "")
        self._notify_tools_changed()

    def _notify_tools_changed(self):
        if self.on_tools_changed:
            try:
                self.on_tools_changed(self.spec.name, list(self.tools))
            except Exception:
                pass

    def stop(self, reason="штатная остановка"):
        """Мягкий -> жёсткий shutdown (спека §3.3)."""
        with self._lock:
            self._stopping = True
            if self.status in (STOPPED, DISABLED):
                return
            self.status = STOPPING
            sess = self.session
            tr = self.transport
        self._emit(STOPPING, "")
        if sess is not None:
            try:
                sess.request("shutdown", {}, timeout=self.spec.timeout("shutdown"))
            except Exception:
                pass
            sess.close()
        if tr is not None:
            tr.shutdown(grace=self.spec.timeout("shutdown"))
        with self._lock:
            self.session = None
            self.transport = None
            self.tools = []
            self.tools_count = 0
            self.status = STOPPED
        self._emit(STOPPED, "")
        self._notify_tools_changed()

    def restart(self):
        """Ручной перезапуск: сброс счётчика попыток (UI «Перезапустить»)."""
        self.stop("перезапуск")
        with self._lock:
            self.attempt = 0
            self._restart_at = 0.0
            self._stopping = False
            self.last_error = ""
        self.start()

    # ------------------------------------------------------------------ #
    # Ошибки / backoff
    # ------------------------------------------------------------------ #
    def _fail(self, reason):
        """Терминальная ошибка: failed, БЕЗ retry."""
        with self._lock:
            self.last_error = reason
            self.status = FAILED
            self._restart_at = 0.0
        self._log("error", "failed: %s" % reason)
        self._emit(FAILED, reason)
        self._cleanup_proc()

    def _crash(self, reason):
        """Падение/таймаут -> restarting по backoff либо failed."""
        with self._lock:
            if self._stopping:
                return
            if self.status in (RESTARTING, FAILED, STOPPING, STOPPED, DISABLED):
                return  # защита от двойного счёта попыток
            self.last_error = reason
            self.attempt += 1
            if self.attempt > C.RESTART_MAX_ATTEMPTS:
                self.status = FAILED
                self._restart_at = 0.0
                failed = True
            else:
                delay = min(C.BACKOFF_CAP_SEC,
                            C.BACKOFF_BASE_SEC * (C.BACKOFF_FACTOR ** (self.attempt - 1)))
                self._restart_at = time.monotonic() + delay
                self.status = RESTARTING
                failed = False
        self._log("warning", "crash: %s (попытка %d/%d)"
                  % (reason, self.attempt, C.RESTART_MAX_ATTEMPTS))
        self._emit(FAILED if failed else RESTARTING, reason)
        self._cleanup_proc()

    def _cleanup_proc(self):
        with self._lock:
            sess = self.session
            tr = self.transport
            self.session = None
            self.transport = None
            self.tools = []
            self.tools_count = 0
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass
        if tr is not None:
            try:
                tr.shutdown(grace=1.0)
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # Watchdog (вызывает bridge раз в ~1 с)
    # ------------------------------------------------------------------ #
    def tick(self):
        now = time.monotonic()
        with self._lock:
            st = self.status
            restart_at = self._restart_at
            stopping = self._stopping
            tr = self.transport
            uptime = now - self.started_at if self.started_at else 0.0
            active = self._active
            last_ping = self._last_ping

        if stopping:
            return

        if st == RESTARTING and restart_at and now >= restart_at:
            with self._lock:
                self._restart_at = 0.0
            threading.Thread(target=self._do_start,
                             name="mcp-restart-%s" % self.spec.name,
                             daemon=True).start()
            return

        if st == READY:
            if self.attempt and uptime >= C.RESTART_RESET_UPTIME_SEC:
                with self._lock:
                    self.attempt = 0
            if tr is not None and tr.poll() is not None:
                self._crash("процесс завершился (код %s)" % tr.poll())
                return
            if active == 0 and (now - last_ping) >= self.cfg.ping_interval_sec:
                with self._lock:
                    self._last_ping = now
                threading.Thread(target=self._ping_once,
                                 name="mcp-ping-%s" % self.spec.name,
                                 daemon=True).start()
            return

        if st in (STARTING, INITIALIZING):
            if tr is not None and tr.poll() is not None:
                self._crash("процесс завершился при старте (код %s)" % tr.poll())

    def _ping_once(self):
        sess = self.session
        if sess is None:
            return
        res, err = sess.request("ping", {}, timeout=self.spec.timeout("ping"))
        if err is None:
            with self._lock:
                self._ping_fails = 0
            return
        with self._lock:
            self._ping_fails += 1
            fails = self._ping_fails
        self._log("warning", "ping не отвечен (%d/%d): %s"
                  % (fails, C.PING_FAIL_LIMIT, err))
        if fails >= C.PING_FAIL_LIMIT:
            with self._lock:
                self._ping_fails = 0
            tr = self.transport
            if tr is not None:
                tr.terminate()
                tr.wait(timeout=2.0)
                tr.kill()
            self._crash("завис: %d ping без ответа" % fails)

    # ------------------------------------------------------------------ #
    # Колбэки транспорта
    # ------------------------------------------------------------------ #
    def _on_frame(self, obj):
        self._bad_frames = 0
        sess = self.session
        if sess is not None:
            sess.handle_frame(obj)

    def _on_bad_frame(self, text):
        self._bad_frames += 1
        self._log("warning", "mcp_bad_frame: %s" % C.mask_text(text))
        if self._bad_frames >= C.BAD_FRAMES_LIMIT:
            self._bad_frames = 0
            self._crash("протокол нарушен: невалидный JSON в stdout (%d подряд)"
                        % C.BAD_FRAMES_LIMIT)

    def _on_protocol_mismatch(self, reason):
        self._fail("несовместимый фрейминг: %s" % reason)

    def _on_oversized(self, nbytes):
        self._log("warning", "кадр > max_frame_bytes (%d байт) — отброшен" % nbytes)
        sess = self.session
        if sess is not None:
            sess.cancel_all("response too large")
        self._crash("кадр превысил max_frame_bytes (%d)" % nbytes)

    def _on_stderr(self, line):
        self._log("stderr", line)

    def _on_exit(self, reason):
        with self._lock:
            if self._stopping or self.status in (STOPPING, STOPPED, FAILED, DISABLED):
                return
        self._crash(reason)

    def _on_notification(self, method, params):
        if method == "notifications/tools/list_changed":
            now = time.monotonic()
            with self._lock:
                if now - self._list_changed_at < C.LIST_CHANGED_DEBOUNCE_SEC:
                    return
                self._list_changed_at = now
            threading.Thread(target=self._repoll_tools,
                             name="mcp-relist-%s" % self.spec.name,
                             daemon=True).start()
        # прочие notifications/* игнорируем

    def _repoll_tools(self):
        """Переопрос tools/list. Ждёт READY: нотификация может прийти раньше,
        чем завершится первичный handshake (гонка на старте)."""
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            st = self.status
            if st == READY:
                break
            if st in (FAILED, STOPPED, DISABLED, STOPPING):
                return
            time.sleep(0.05)
        if self.status != READY:
            return
        self._fetch_tools()

    # ------------------------------------------------------------------ #
    # tools/call
    # ------------------------------------------------------------------ #
    def call_tool(self, tool: str, arguments: dict, timeout=None) -> dict:
        """Возвращает dict-результат прокси (см. registry.McpToolProxy)."""
        with self._lock:
            st = self.status
            sess = self.session
        if st != READY or sess is None:
            return {"ok": False, "error": "сервер не готов: %s" % st,
                    "server": self.spec.name, "tool": tool}
        if not C.tool_allowed(self.spec, tool):
            if self.on_tool_filtered:
                try:
                    self.on_tool_filtered(self.spec.name, tool, "allow/deny")
                except Exception:
                    pass
            return {"ok": False, "error": "инструмент запрещён allow/deny",
                    "server": self.spec.name, "tool": tool}

        tmo = float(timeout) if timeout else self.spec.timeout("call")
        with self._lock:
            self._active += 1
        try:
            res, err = sess.request("tools/call",
                                    {"name": tool, "arguments": arguments or {}},
                                    timeout=tmo)
        finally:
            with self._lock:
                self._active -= 1

        if err is not None:
            if isinstance(err, TimeoutError):
                return {"ok": False, "error": "timeout %gs" % tmo,
                        "server": self.spec.name, "tool": tool}
            if isinstance(err, RpcError):
                return {"ok": False, "error": "JSON-RPC %s: %s" % (err.code, err.message),
                        "server": self.spec.name, "tool": tool}
            msg = str(err)
            if "response too large" in msg:
                return {"ok": False, "error": "response too large",
                        "server": self.spec.name, "tool": tool}
            return {"ok": False, "error": msg,
                    "server": self.spec.name, "tool": tool}

        try:
            size = len(json.dumps(res, ensure_ascii=False).encode("utf-8"))
        except Exception:
            size = 0
        if size > self.cfg.max_response_bytes:
            self._log("warning", "ответ > max_response_bytes (%d) — обрезан" % size)
            return {"ok": False, "error": "response too large",
                    "server": self.spec.name, "tool": tool}

        if not isinstance(res, dict):
            return {"ok": False, "error": "невалидный ответ tools/call",
                    "server": self.spec.name, "tool": tool}

        content = res.get("content")
        if not isinstance(content, list):
            content = []
        is_error = bool(res.get("isError"))
        text = _join_text(content, self.cfg.max_content_chars)

        if is_error:
            return {"ok": False, "error": text or "инструмент вернул isError",
                    "isError": True, "server": self.spec.name, "tool": tool}
        return {"ok": True, "content": content, "text": text,
                "server": self.spec.name, "tool": tool}


def _join_text(content, limit):
    parts = []
    total = 0
    for item in content or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "text":
            t = str(item.get("text") or "")
            if total + len(t) > limit:
                parts.append(t[:max(0, limit - total)])
                break
            parts.append(t)
            total += len(t)
    return "\n".join(parts)
