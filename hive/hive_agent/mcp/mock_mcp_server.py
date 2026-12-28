#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mock MCP-сервер для selftest (NDJSON stdio). Только для тестов.

Задача 47aa6c4c-MCPIMPL (HTQ 92a75c99), приложение C дизайн-спеки.
Место в сборке: hive_agent/mcp/mock_mcp_server.py

Запуск:
    python -m hive_agent.mcp.mock_mcp_server [--crash-after N] [--crash-once]
        [--marker PATH] [--garbage] [--garbage-burst N] [--empty-tools]
        [--dynamic] [--lsp] [--sleep S] [--fail] [--dup] [--huge] [--env-dump]

Режимы покрывают selftest S1-S9 и негативные тесты N1-N5, N9, N12:
    --crash-after N   упасть os._exit(3) после N принятых кадров   (N1, S6)
    --crash-once      упасть только один раз (метка в --marker)     (S6)
    --marker PATH     файл-метка для --crash-once
    --sleep S         спать S секунд перед ответом на tools/call   (N2, S7)
    --garbage         писать в stdout не-JSON строку перед ответом (N3)
    --garbage-burst N написать N не-JSON строк сразу при старте    (N3)
    --empty-tools     tools/list возвращает []                     (N4)
    --dup             tools/list возвращает дубль имени echo       (N5)
    --lsp             написать Content-Length кадр (запрещено)     (N9)
    --fail            tools/call отвечает isError:true             (S4)
    --dynamic         после tools/list добавить late + list_changed (S5)
    --huge            tools/call отвечает ~2 МиБ текста            (N12)
    --env-dump        печатать в stderr ИМЕНА переменных окружения (S8)

Секретов нет; переменные окружения печатаются в stderr только именами (S8).
"""
import json
import os
import sys
import time

ARGS = sys.argv[1:]


def flag(name):
    return name in ARGS


def opt(name, default=None):
    if name in ARGS:
        i = ARGS.index(name)
        if i + 1 < len(ARGS):
            return ARGS[i + 1]
    return default


CRASH_AFTER = int(opt("--crash-after", "0") or 0)
CRASH_ONCE = flag("--crash-once")
MARKER = opt("--marker", "")
SLEEP = float(opt("--sleep", "0") or 0)
GARBAGE = flag("--garbage")
GARBAGE_BURST = int(opt("--garbage-burst", "0") or 0)
EMPTY_TOOLS = flag("--empty-tools")
DYNAMIC = flag("--dynamic")
LSP = flag("--lsp")
FAIL = flag("--fail")
DUP = flag("--dup")
HUGE = flag("--huge")
ENV_DUMP = flag("--env-dump")
# 0.9.0 (47aa6c4c, senior alfa, S7/N2): --sleep-once — спать SLEEP только на
# ПЕРВОМ tools/call (тест: 1-й вызов таймаутит, сервер жив, 2-й ок).
SLEEP_ONCE = flag("--sleep-once")

TOOLS = [{
    "name": "echo",
    "description": "Возвращает переданный текст",
    "inputSchema": {"type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"]},
}]
if DUP:
    TOOLS.append(dict(TOOLS[0]))          # дубль имени — тест N5

LATE_TOOL = {"name": "late", "description": "Появляется позже",
             "inputSchema": {"type": "object", "properties": {}}}
_DYNAMIC_SENT = False
_SLEPT_ONCE = False


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def log(msg):
    sys.stderr.write("[mock-mcp] %s\n" % msg)
    sys.stderr.flush()


def handle(msg):
    global _DYNAMIC_SENT
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {"listChanged": True}},
            "serverInfo": {"name": "mock-mcp", "version": "0.1.0"}}})
    elif method == "notifications/initialized":
        log("initialized")
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid,
              "result": {"tools": [] if EMPTY_TOOLS else TOOLS}})
        if DYNAMIC and not _DYNAMIC_SENT:
            # S5: инструмент появляется ПОСЛЕ первого tools/list + нотификация
            _DYNAMIC_SENT = True
            TOOLS.append(LATE_TOOL)
            send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
    elif method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if SLEEP:
            if SLEEP_ONCE:
                global _SLEPT_ONCE
                if not _SLEPT_ONCE:
                    time.sleep(SLEEP)
                    _SLEPT_ONCE = True
            else:
                time.sleep(SLEEP)
        if name not in [t["name"] for t in TOOLS]:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32602, "message": "unknown tool: %s" % name}})
            return
        if HUGE:
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": "X" * (2 * 1024 * 1024)}],
                "isError": False}})
            return
        if FAIL or args.get("fail"):
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": "инструмент отказал (isError)"}],
                "isError": True}})
            return
        text = str(args.get("text", ""))
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": text}], "isError": False}})
    elif method == "ping":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "shutdown":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
        sys.exit(0)
    elif mid is not None:
        send({"jsonrpc": "2.0", "id": mid,
              "error": {"code": -32601, "message": "Method not found"}})
    # нотификации без id — игнорируем


def _should_crash():
    """--crash-once: падаем только если метки ещё нет (S6)."""
    if not CRASH_ONCE:
        return True
    if not MARKER:
        return True
    if os.path.exists(MARKER):
        return False
    try:
        with open(MARKER, "w", encoding="utf-8") as f:
            f.write("crashed\n")
    except Exception:
        pass
    return True


def main():
    if LSP:
        sys.stdout.write("Content-Length: 2\r\n\r\n{}")
        sys.stdout.flush()
        time.sleep(1)
        sys.exit(0)
    log("start; env keys=%d" % len(os.environ))
    if ENV_DUMP:
        # только ИМЕНА переменных — значения не печатаем никогда (S8)
        for k in sorted(os.environ.keys()):
            log("env: %s" % k)
    for _ in range(GARBAGE_BURST):
        sys.stdout.write("NOT A JSON LINE\n")
        sys.stdout.flush()
    n = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        n += 1
        if CRASH_AFTER and n >= CRASH_AFTER and _should_crash():
            log("crash after %d frames" % n)
            os._exit(3)
        if GARBAGE:
            sys.stdout.write("NOT A JSON LINE\n")
            sys.stdout.flush()
        try:
            msg = json.loads(line)
        except Exception:
            log("bad json from host")
            continue
        handle(msg)


if __name__ == "__main__":
    main()
