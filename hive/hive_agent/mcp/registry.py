# -*- coding: utf-8 -*-
"""hive_agent.mcp.registry — реестр MCP-инструментов и прокси-вызовы.

Спека §3.4 (именование/коллизии/лимиты), §3.5 (семантика результата прокси),
§3.8.4 (allow/deny при регистрации И при вызове).

Имя инструмента: `mcp:<server>/<tool>`, лимит 64 символа -> обрезка + sha1[:6].
Обратный словарь «полное имя -> (server, tool)» сохраняет работоспособность вызова.
"""
from __future__ import annotations

import hashlib
import json
import threading

from . import config as C


def sanitize_tool_name(tool: str) -> str:
    """Запрещённые символы (/, \\n, пробел, управляющие) -> `_`."""
    if not isinstance(tool, str):
        return ""
    out = C.TOOL_BAD_CHARS_RE.sub("_", tool.strip())
    return out


def make_tool_name(server: str, tool: str) -> str:
    """`mcp:<server>/<tool>` с обрезкой до 64 символов + sha1[:6]."""
    base = "%s%s/%s" % (C.MCP_PREFIX, server, tool)
    if len(base) <= C.MAX_TOOL_NAME_LEN:
        return base
    digest = hashlib.sha1(base.encode("utf-8")).hexdigest()[:6]
    head = "%s%s/" % (C.MCP_PREFIX, server)
    room = C.MAX_TOOL_NAME_LEN - len(head) - 1 - len(digest)
    if room < 1:
        # даже префикс не влезает — режем префикс (сервер обязан быть <=32)
        return (base[:C.MAX_TOOL_NAME_LEN - 7] + "_" + digest)
    return "%s%s_%s" % (head, tool[:room], digest)


def parse_mcp_name(name: str):
    """`mcp:<server>/<tool>` -> (server, tool) | None."""
    if not isinstance(name, str) or not name.startswith(C.MCP_PREFIX):
        return None
    rest = name[len(C.MCP_PREFIX):]
    if "/" not in rest:
        return None
    server, tool = rest.split("/", 1)
    if not server or not tool:
        return None
    return server, tool


def is_mcp_tool(name) -> bool:
    return isinstance(name, str) and name.startswith(C.MCP_PREFIX)


class McpRegistry:
    """Рантайм-реестр MCP-инструментов (в tools.json НЕ пишется)."""

    def __init__(self, on_log=None, on_tool_filtered=None):
        self._lock = threading.RLock()
        self._by_name = {}        # full_name -> {"server","tool","schema"}
        self._by_server = {}      # server -> [full_name]
        self._hidden = {}         # server -> count скрытых
        self.on_log = on_log
        self.on_tool_filtered = on_tool_filtered

    # ------------------------------------------------------------------ #
    # Регистрация
    # ------------------------------------------------------------------ #
    def rebuild(self, server: str, spec, tools: list):
        """Пересобрать инструменты одного сервера по свежему tools/list."""
        with self._lock:
            for old in self._by_server.get(server, []):
                self._by_name.pop(old, None)
            self._by_server[server] = []
            self._hidden[server] = 0

        seen_tools = set()
        registered = 0
        hidden = 0
        for raw in tools or []:
            if not isinstance(raw, dict):
                continue
            tname = raw.get("name")
            if not isinstance(tname, str) or not tname.strip():
                self._log("warning", "%s: инструмент с пустым именем — пропущен" % server)
                continue
            if tname in seen_tools:
                self._log("warning", "mcp_duplicate_tool: %s/%s — берём первый" % (server, tname))
                continue
            seen_tools.add(tname)

            if not C.tool_allowed(spec, tname):
                hidden += 1
                self._filtered(server, tname, "allow/deny")
                continue

            if registered >= C.MAX_TOOLS_PER_SERVER:
                hidden += 1
                self._log("warning", "%s: лимит %d инструментов — %s не зарегистрирован"
                          % (server, C.MAX_TOOLS_PER_SERVER, tname))
                self._filtered(server, tname, "limit")
                continue

            clean = sanitize_tool_name(tname)
            if not clean:
                self._log("warning", "%s: имя инструмента %r невалидно — пропущен"
                          % (server, tname))
                continue
            full = make_tool_name(server, clean)

            with self._lock:
                if full in self._by_name:
                    self._log("warning", "mcp_name_collision: %s — не регистрируется" % full)
                    hidden += 1
                    continue
                schema = self._build_schema(full, server, tname, raw)
                self._by_name[full] = {"server": server, "tool": tname,
                                       "schema": schema}
                self._by_server.setdefault(server, []).append(full)
            registered += 1

        with self._lock:
            self._hidden[server] = hidden
        return registered, hidden

    def _build_schema(self, full, server, tname, raw):
        desc = raw.get("description")
        if not isinstance(desc, str) or not desc.strip():
            desc = "MCP tool %s/%s" % (server, tname)
        if len(desc) > C.MAX_DESC_CHARS:
            desc = desc[:C.MAX_DESC_CHARS]
        params = raw.get("inputSchema")
        if not isinstance(params, dict):
            if params is not None:
                self._log("warning", "%s: inputSchema не объект — пустая схема" % full)
            params = {"type": "object", "properties": {}}
        return {"type": "function",
                "function": {"name": full, "description": desc, "parameters": params}}

    def unregister_server(self, server: str):
        with self._lock:
            for old in self._by_server.pop(server, []):
                self._by_name.pop(old, None)
            self._hidden.pop(server, None)

    # ------------------------------------------------------------------ #
    # Чтение
    # ------------------------------------------------------------------ #
    def schemas(self) -> list:
        with self._lock:
            return [v["schema"] for v in self._by_name.values()]

    def names(self) -> list:
        with self._lock:
            return list(self._by_name.keys())

    def resolve(self, full_name: str):
        """full_name -> (server, tool) | None (учитывает обрезку+хеш)."""
        with self._lock:
            rec = self._by_name.get(full_name)
        if rec:
            return rec["server"], rec["tool"]
        return parse_mcp_name(full_name)

    def count(self, server=None) -> int:
        with self._lock:
            if server is None:
                return len(self._by_name)
            return len(self._by_server.get(server, []))

    def hidden(self, server=None) -> int:
        with self._lock:
            if server is None:
                return sum(self._hidden.values())
            return self._hidden.get(server, 0)

    def clear(self):
        with self._lock:
            self._by_name.clear()
            self._by_server.clear()
            self._hidden.clear()

    # ------------------------------------------------------------------ #
    def _log(self, level, msg):
        if self.on_log:
            try:
                self.on_log(level, msg)
            except Exception:
                pass

    def _filtered(self, server, tool, reason):
        if self.on_tool_filtered:
            try:
                self.on_tool_filtered(server, tool, reason)
            except Exception:
                pass


class McpToolProxy:
    """Прокси-вызов MCP-инструмента. ВСЕГДА возвращает JSON-строку.

    ВАЖНО (A4/R4): прокси НЕ вызывает ctx["confirm"] — approve-гейт уже пройден
    в agent_loop (иначе двойной запрос пользователю).
    """

    def __init__(self, bridge, full_name: str):
        self.bridge = bridge
        self.full_name = full_name

    def __call__(self, ctx, args):
        return self.bridge.call_tool(self.full_name, ctx, args)


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)
