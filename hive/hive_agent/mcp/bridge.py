# -*- coding: utf-8 -*-
"""hive_agent.mcp.bridge — фасад MCP-моста (то, что дёргают патчи 0.9.0).

ПУБЛИЧНЫЙ API (см. recon_qlm53.md):
    get_bridge(cfg=None) -> McpBridge | None
    init_bridge(cfg, on_event=None, on_log=None) -> McpBridge
    tools_schemas(cfg=None) -> list[dict]        # для tools/__init__.py:openai_schemas
    call_mcp_tool(name, ctx, args) -> str|None   # прокси; None = не mcp-инструмент
    is_mcp_tool(name) -> bool
    parse_mcp_name(name) -> (server, tool) | None
    stop_all()                                   # для atexit / закрытия окна

Спека §3.3 (start_all в фоне, reload, stop_all), §3.6 (watchdog),
§3.8.6 (сироты: atexit + stop_all + reaper по mcp_pids.json).
"""
from __future__ import annotations

import atexit
import json
import os
import queue
import threading
import time

from . import config as C
from .registry import (McpRegistry, McpToolProxy, dumps, is_mcp_tool,
                       parse_mcp_name)
from .server import (DISABLED, FAILED, READY, STOPPED, McpServer)

# --------------------------------------------------------------------------- #
# Логирование (маскирование + ротация 5 МБ x 3, Q8)
# --------------------------------------------------------------------------- #
class _Log:
    def __init__(self, on_log=None):
        self.on_log = on_log
        self._lock = threading.Lock()
        self._handles = {}

    def write(self, server, level, msg):
        text = C.mask_text(msg)
        if self.on_log:
            try:
                self.on_log(server, level, text)
            except Exception:
                pass
        try:
            path = self._path(server)
            with self._lock:
                fh = self._handles.get(path)
                if fh is None:
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    fh = open(path, "a", encoding="utf-8")
                    self._handles[path] = fh
                fh.write("%s [%s] %s\n" % (
                    time.strftime("%Y-%m-%d %H:%M:%S"), level, text))
                fh.flush()
                self._rotate(path, fh)
        except Exception:
            pass

    @staticmethod
    def _path(server):
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "hive", "logs", "mcp_%s.log" % (server or "bridge"))

    def _rotate(self, path, fh):
        try:
            if os.path.getsize(path) < C.LOG_MAX_BYTES:
                return
        except Exception:
            return
        try:
            fh.close()
        except Exception:
            pass
        self._handles.pop(path, None)
        for i in range(C.LOG_BACKUPS - 1, 0, -1):
            src = "%s.%d" % (path, i)
            dst = "%s.%d" % (path, i + 1)
            if os.path.exists(src):
                try:
                    os.replace(src, dst)
                except Exception:
                    pass
        try:
            os.replace(path, path + ".1")
        except Exception:
            pass

    def close(self):
        with self._lock:
            for fh in self._handles.values():
                try:
                    fh.close()
                except Exception:
                    pass
            self._handles.clear()


# --------------------------------------------------------------------------- #
# PID-файл (reaper сирот, §3.3)
# --------------------------------------------------------------------------- #
def _pids_path():
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "hive", "mcp_pids.json")


def _read_pids():
    try:
        with open(_pids_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _write_pids(items):
    try:
        p = _pids_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _image_name(pid):
    """Имя образа процесса (Windows: tasklist; иначе /proc)."""
    try:
        if os.name == "nt":
            import subprocess
            out = subprocess.run(
                ["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=5, shell=False)
            line = (out.stdout or "").strip().splitlines()
            if line and "," in line[0]:
                return line[0].split(",")[0].strip('"')
            return None
        with open("/proc/%d/comm" % pid, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return None


def reap_orphans(log=None):
    """При старте: убить сирот из mcp_pids.json, если имя образа совпало."""
    items = _read_pids()
    if not items:
        return 0
    killed = 0
    for it in items:
        try:
            pid = int(it.get("pid"))
            want = os.path.basename(str(it.get("command") or "")).lower()
        except Exception:
            continue
        have = _image_name(pid)
        if not have:
            continue
        have_base = os.path.basename(have).lower()
        if want and (have_base == want or have_base.startswith(want.split(".")[0])):
            try:
                if os.name == "nt":
                    import subprocess
                    subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                                   capture_output=True, timeout=5, shell=False)
                else:
                    os.kill(pid, 15)
                killed += 1
                if log:
                    log("bridge", "warning", "reaper: убит сирота pid=%d (%s)" % (pid, have))
            except Exception:
                pass
        else:
            if log:
                log("bridge", "warning",
                    "reaper: pid=%d не совпал по имени образа (%r != %r) — не трогаем"
                    % (pid, have, want))
    _write_pids([])
    return killed


# --------------------------------------------------------------------------- #
# Мост
# --------------------------------------------------------------------------- #
class McpBridge:
    def __init__(self, cfg, on_event=None, on_log=None):
        """cfg — McpConfig | dict (секция `mcp`) | None."""
        if isinstance(cfg, C.McpConfig):
            self.cfg = cfg
        else:
            self.cfg = C.McpConfig.from_dict(cfg)

        self.on_event = on_event
        self._log = _Log(on_log)
        self._lock = threading.RLock()
        self._servers = {}          # name -> McpServer
        self._order = []            # порядок из конфига
        self.registry = McpRegistry(
            on_log=lambda lvl, m: self._log.write("bridge", lvl, m),
            on_tool_filtered=self._on_tool_filtered,
        )
        self.events = queue.Queue()
        self._watchdog = None
        self._stop_wd = threading.Event()
        self._started = False
        self._pids = []
        self._atexit_registered = False

        for w in self.cfg.warnings:
            self._log.write("bridge", "warning", w)

    # ------------------------------------------------------------------ #
    # События
    # ------------------------------------------------------------------ #
    def _emit(self, etype, payload):
        ev = {"type": etype}
        ev.update(payload or {})
        try:
            self.events.put(ev)
        except Exception:
            pass
        if self.on_event:
            try:
                self.on_event(etype, payload or {})
            except Exception:
                pass

    def _on_tool_filtered(self, server, tool, reason):
        self._emit("mcp_tool_filtered",
                   {"server": server, "tool": tool, "reason": reason})
        self._log.write(server, "info",
                        "mcp_tool_filtered: %s/%s (%s)" % (server, tool, reason))

    def _on_server_event(self, etype, payload):
        self._emit(etype, payload)

    def _on_tools_changed(self, server, tools):
        spec = self.cfg.server(server)
        if spec is None:
            return
        registered, hidden = self.registry.rebuild(server, spec, tools)
        srv = self._servers.get(server)
        if srv is not None:
            srv.tools_count = registered
            srv.hidden_count = hidden
        self._emit("mcp_tools_changed",
                   {"server": server, "count": registered, "hidden": hidden})
        self._log.write(server, "info",
                        "tools_changed: зарегистрировано %d, скрыто %d"
                        % (registered, hidden))

    # ------------------------------------------------------------------ #
    # Жизненный цикл
    # ------------------------------------------------------------------ #
    def start_all(self):
        """Запуск всех серверов в фоне (не блокирует GUI, R9)."""
        with self._lock:
            if self._started:
                return
            self._started = True
        if not self._atexit_registered:
            atexit.register(stop_all)
            self._atexit_registered = True
        reap_orphans(self._log.write)

        for spec in self.cfg.servers:
            srv = McpServer(
                spec, self.cfg,
                on_event=self._on_server_event,
                on_log=self._log.write,
                on_tools_changed=self._on_tools_changed,
                on_tool_filtered=self._on_tool_filtered,
            )
            with self._lock:
                self._servers[spec.name] = srv
                self._order.append(spec.name)
            if not spec.enabled:
                self._emit("mcp_server_status",
                           {"server": spec.name, "status": DISABLED, "attempt": 0,
                            "error": "", "reason": "", "tools_count": 0, "hidden": 0})
                continue
            srv.start()

        self._start_watchdog()

    def _start_watchdog(self):
        if self._watchdog is not None:
            return
        self._stop_wd.clear()
        self._watchdog = threading.Thread(target=self._wd_loop,
                                          name="mcp-watchdog", daemon=True)
        self._watchdog.start()

    def _wd_loop(self):
        while not self._stop_wd.is_set():
            try:
                with self._lock:
                    servers = list(self._servers.values())
                for srv in servers:
                    try:
                        srv.tick()
                    except Exception:
                        pass
                self._sync_pids()
            except Exception:
                pass
            self._stop_wd.wait(C.WATCHDOG_TICK_SEC)

    def _sync_pids(self):
        items = []
        with self._lock:
            servers = list(self._servers.values())
        for srv in servers:
            tr = srv.transport
            if tr is not None and tr.proc is not None and tr.is_alive():
                items.append({"pid": tr.proc.pid, "name": srv.spec.name,
                              "command": srv.spec.command,
                              "started_at": srv.started_at})
        if items != self._pids:
            self._pids = items
            _write_pids(items)

    def stop_all(self, timeout=8.0):
        """Остановить все серверы (общий дедлайн 8 с)."""
        self._stop_wd.set()
        with self._lock:
            servers = list(self._servers.values())
        threads = []
        for srv in servers:
            t = threading.Thread(target=srv.stop, args=("stop_all",), daemon=True)
            t.start()
            threads.append(t)
        deadline = time.monotonic() + timeout
        for t in threads:
            t.join(timeout=max(0.1, deadline - time.monotonic()))
        self.registry.clear()
        _write_pids([])
        self._pids = []
        self._log.close()
        with self._lock:
            self._started = False

    def restart(self, name):
        srv = self._servers.get(name)
        if srv is None:
            return False
        srv.restart()
        return True

    def set_enabled(self, name, enabled: bool):
        """Включить/выключить сервер (UI «Выключить»)."""
        spec = self.cfg.server(name)
        srv = self._servers.get(name)
        if spec is None:
            return False
        spec.enabled = bool(enabled)
        if srv is not None:
            srv.spec.enabled = bool(enabled)
        if not enabled:
            if srv is not None:
                srv.stop("выключен пользователем")
            self.registry.unregister_server(name)
            self._emit("mcp_server_status",
                       {"server": name, "status": DISABLED, "attempt": 0,
                        "error": "", "reason": "", "tools_count": 0, "hidden": 0})
        else:
            if srv is None:
                srv = McpServer(spec, self.cfg,
                                on_event=self._on_server_event,
                                on_log=self._log.write,
                                on_tools_changed=self._on_tools_changed,
                                on_tool_filtered=self._on_tool_filtered)
                with self._lock:
                    self._servers[name] = srv
                    self._order.append(name)
            srv.start()
        return True

    def reload(self, raw_cfg):
        """Перечитать секцию mcp: изменился -> stop+start, удалён -> stop, новый -> start."""
        new_cfg = raw_cfg if isinstance(raw_cfg, C.McpConfig) else C.McpConfig.from_dict(raw_cfg)
        old_names = set(self._servers.keys())
        new_names = {s.name for s in new_cfg.servers}
        for name in old_names - new_names:
            srv = self._servers.pop(name)
            srv.stop("удалён из конфига")
            self.registry.unregister_server(name)
        for spec in new_cfg.servers:
            srv = self._servers.get(spec.name)
            if srv is None:
                srv = McpServer(spec, new_cfg,
                                on_event=self._on_server_event,
                                on_log=self._log.write,
                                on_tools_changed=self._on_tools_changed,
                                on_tool_filtered=self._on_tool_filtered)
                with self._lock:
                    self._servers[spec.name] = srv
                srv.start()
            else:
                changed = (srv.spec.command != spec.command
                           or srv.spec.args != spec.args
                           or srv.spec.cwd != spec.cwd
                           or srv.spec.env != spec.env
                           or srv.spec.allow != spec.allow
                           or srv.spec.deny != spec.deny
                           or srv.spec.sha256 != spec.sha256
                           or srv.spec.timeouts != spec.timeouts)
                srv.spec = spec
                srv.cfg = new_cfg
                if changed:
                    srv.restart()
                elif spec.enabled != bool(srv.status != DISABLED):
                    self.set_enabled(spec.name, spec.enabled)
        self.cfg = new_cfg
        return True

    # ------------------------------------------------------------------ #
    # Публичные данные для патчей
    # ------------------------------------------------------------------ #
    def tools_schemas(self) -> list:
        return self.registry.schemas()

    def callables(self) -> dict:
        """{full_name: McpToolProxy} — для мержа в registry()/call()."""
        return {n: McpToolProxy(self, n) for n in self.registry.names()}

    def statuses(self) -> list:
        """Для agent_settings() -> mcp_servers[]."""
        out = []
        with self._lock:
            servers = [self._servers[n] for n in self._order if n in self._servers]
        for srv in servers:
            info = srv.status_info()
            info["tools"] = self.registry.count(srv.spec.name)
            info["hidden"] = self.registry.hidden(srv.spec.name)
            out.append(info)
        return out

    def server_status(self, name) -> str:
        srv = self._servers.get(name)
        return srv.status if srv else "unknown"

    def is_ready(self, name) -> bool:
        return self.server_status(name) == READY

    def wait_ready(self, name, timeout=15.0) -> bool:
        """Ожидание статуса ready (для selftest/тестов)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = self.server_status(name)
            if st == READY:
                return True
            if st == FAILED:
                return False
            time.sleep(0.05)
        return False

    # ------------------------------------------------------------------ #
    # Вызов инструмента (прокси)
    # ------------------------------------------------------------------ #
    def call_tool(self, full_name: str, ctx=None, args=None) -> str:
        """Прокси MCP-инструмента. ВСЕГДА возвращает JSON-строку.

        A4/R4: НЕ вызывает ctx["confirm"] — approve-гейт пройден в agent_loop.
        """
        parsed = self.registry.resolve(full_name)
        if not parsed:
            return dumps({"ok": False, "error": "неизвестный MCP-инструмент: %s" % full_name})
        server, tool = parsed

        if args is None:
            args = {}
        if not isinstance(args, dict):
            return dumps({"ok": False, "error": "arguments must be object",
                          "server": server, "tool": tool})

        # лимит args (4096)
        try:
            args_size = len(json.dumps(args, ensure_ascii=False).encode("utf-8"))
        except Exception:
            args_size = 0
        if args_size > C.MAX_ARGS_CHARS:
            return dumps({"ok": False,
                          "error": "args too large (%d > %d)" % (args_size, C.MAX_ARGS_CHARS),
                          "server": server, "tool": tool})

        srv = self._servers.get(server)
        if srv is None:
            return dumps({"ok": False, "error": "сервер не найден: %s" % server,
                          "server": server, "tool": tool})

        # повторная проверка allow/deny при вызове (защита от list_changed)
        if not C.tool_allowed(srv.spec, tool):
            self._on_tool_filtered(server, tool, "allow/deny (call)")
            return dumps({"ok": False, "error": "инструмент запрещён allow/deny",
                          "server": server, "tool": tool})

        self._log.write(server, "info",
                        "tools/call %s args=%s"
                        % (tool, C.mask_text(json.dumps(C.mask_obj(args),
                                                        ensure_ascii=False))[:512]))
        res = srv.call_tool(tool, args)
        return dumps(res)


# --------------------------------------------------------------------------- #
# Модульный синглтон (то, что дёргают патчи)
# --------------------------------------------------------------------------- #
_BRIDGE = None
_BRIDGE_LOCK = threading.RLock()


def init_bridge(cfg=None, on_event=None, on_log=None, start=True) -> McpBridge:
    """Создать (или пересоздать) мост. cfg — секция `mcp` из config.json."""
    global _BRIDGE
    with _BRIDGE_LOCK:
        if _BRIDGE is not None:
            try:
                _BRIDGE.stop_all()
            except Exception:
                pass
        _BRIDGE = McpBridge(cfg, on_event=on_event, on_log=on_log)
        if start:
            _BRIDGE.start_all()
        return _BRIDGE


def get_bridge(cfg=None) -> McpBridge:
    """Текущий мост. Если cfg передан и мост ещё не создан — создаёт.

    0.9.0 (47aa6c4c, B-5/senior alfa): spec §3.8 — start_all() ОДИН РАЗ при
    инициализации агент-сервиса (после load_config), в фоне (R9). Точка =
    первый вызов _mcp_pair(cfg) из tools/__init__.py (AgentLoop/registry).
    Пустая секция mcp = no-op (нулевая регрессия 0.8.5)."""
    global _BRIDGE
    with _BRIDGE_LOCK:
        if _BRIDGE is None:
            _BRIDGE = McpBridge(cfg if cfg is not None else {"servers": []})
            if cfg is not None and _BRIDGE.cfg.servers:
                _BRIDGE.start_all()   # один раз, в фоне
        elif (cfg is not None and not _BRIDGE.cfg.servers
                and C.McpConfig.from_dict(cfg).servers):
            # мост создан до появления секции (например, agent_settings) ->
            # подхватить конфиг и стартовать (один раз: дальше _started=True)
            _BRIDGE.cfg = C.McpConfig.from_dict(cfg)
            _BRIDGE.start_all()
        return _BRIDGE


def tools_schemas(cfg=None) -> list:
    """MCP-схемы для LLM (мерж в tools/__init__.py:openai_schemas)."""
    b = get_bridge(cfg)
    return b.tools_schemas()


def call_mcp_tool(name, ctx=None, args=None):
    """Прокси-вызов. None -> это НЕ mcp-инструмент (пусть работает штатный call())."""
    if not is_mcp_tool(name):
        return None
    b = get_bridge((ctx or {}).get("cfg") if isinstance(ctx, dict) else None)
    return b.call_tool(name, ctx, args)


def stop_all():
    """Остановить все серверы (atexit / закрытие окна)."""
    global _BRIDGE
    with _BRIDGE_LOCK:
        if _BRIDGE is not None:
            try:
                _BRIDGE.stop_all()
            except Exception:
                pass


def statuses() -> list:
    return get_bridge().statuses()

def tools_pair(cfg=None):
    """0.9.0 (47aa6c4c, B-1/senior alfa): (schemas, callables) для мержа в
    hive_agent/tools/__init__.py (openai_schemas/registry). Пустой/нет конфига
    -> ([], {}) — поведение 0.8.5 (нулевая регрессия)."""
    b = get_bridge(cfg)
    return b.tools_schemas(), b.callables()


def servers_view():
    """0.9.0 (47aa6c4c, B-1/senior alfa): mcp_servers[] для agent_settings()."""
    return get_bridge().statuses()


def restart(name):
    """0.9.0 (47aa6c4c, B-1/senior alfa): «Перезапустить» MCP-сервер (UI)."""
    b = get_bridge()
    return {"ok": bool(b.restart(name)), "name": name}


def set_enabled(name, enabled=True):
    """0.9.0 (47aa6c4c, B-1/senior alfa): вкл/выкл MCP-сервер (UI)."""
    b = get_bridge()
    return {"ok": bool(b.set_enabled(name, bool(enabled))), "name": name}

