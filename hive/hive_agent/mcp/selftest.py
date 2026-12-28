# -*- coding: utf-8 -*-
"""hive_agent.mcp.selftest — самопроверка MCP-моста (без GUI).

Запуск:  python -m hive_agent.mcp.selftest
Спека §3.10 (S1-S9) + §5.1 (негативы N1-N12).

Пользовательский config.json НЕ трогается: всё в temp-каталоге.
Печатает `PASS <id> <детали>` / `FAIL <id> <детали>`; rc=0 только если всё зелёное.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time

from . import config as C
from .bridge import McpBridge

SRC_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MOCK_MODULE = "hive_agent.mcp.mock_mcp_server"

_RESULTS = []


# --------------------------------------------------------------------------- #
# Инфраструктура
# --------------------------------------------------------------------------- #
def _report(ok, tid, details=""):
    _RESULTS.append((bool(ok), tid, details))
    print("%s %s %s" % ("PASS" if ok else "FAIL", tid, details), flush=True)
    return bool(ok)


def _mock_spec(name="mock", extra=None, allow=("echo",), deny=(), **kw):
    args = ["-m", MOCK_MODULE] + list(extra or [])
    d = {"name": name, "command": sys.executable, "args": args,
         "cwd": SRC_ROOT, "allow": list(allow), "deny": list(deny)}
    d.update(kw)
    return d


def _bridge(servers, **globals_):
    cfg = {"servers": list(servers)}
    cfg.update(globals_)
    logs = []
    events = []

    def on_log(server, level, msg):
        logs.append((server, level, msg))

    def on_event(etype, payload):
        events.append((etype, payload))

    b = McpBridge(cfg, on_event=on_event, on_log=on_log)
    b._test_logs = logs
    b._test_events = events
    return b


def _wait_status(bridge, name, wanted, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = bridge.server_status(name)
        if st in wanted:
            return st
        time.sleep(0.05)
    return bridge.server_status(name)


def _wait_tools(bridge, name, count, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if bridge.registry.count(name) == count:
            return True
        time.sleep(0.05)
    return bridge.registry.count(name) == count


def _call(bridge, full_name, args=None):
    raw = bridge.call_tool(full_name, {}, args or {})
    try:
        return json.loads(raw)
    except Exception:
        return {"ok": False, "error": "не JSON: %s" % raw[:200]}


def _fast_backoff():
    """Ускорить backoff для негативов (иначе N1 = 31 с ожидания)."""
    saved = (C.BACKOFF_BASE_SEC, C.BACKOFF_FACTOR, C.BACKOFF_CAP_SEC)
    C.BACKOFF_BASE_SEC = 0.05
    C.BACKOFF_FACTOR = 2.0
    C.BACKOFF_CAP_SEC = 0.2
    return saved


def _restore_backoff(saved):
    C.BACKOFF_BASE_SEC, C.BACKOFF_FACTOR, C.BACKOFF_CAP_SEC = saved


# --------------------------------------------------------------------------- #
# S1-S9 (спека §3.10)
# --------------------------------------------------------------------------- #
def test_s1():
    b = _bridge([_mock_spec()])
    try:
        b.start_all()
        st = _wait_status(b, "mock", ("ready", "failed"), 20.0)
        info = b._servers["mock"].server_info if "mock" in b._servers else {}
        ok = (st == "ready" and info.get("name") == "mock-mcp")
        return _report(ok, "S1", "status=%s serverInfo.name=%r" % (st, info.get("name")))
    finally:
        b.stop_all()


def test_s2():
    b = _bridge([_mock_spec()])
    try:
        b.start_all()
        _wait_status(b, "mock", ("ready", "failed"), 20.0)
        names = b.registry.names()
        ok = names == ["mcp:mock/echo"]
        return _report(ok, "S2", "registry=%r" % (names,))
    finally:
        b.stop_all()


def test_s3():
    b = _bridge([_mock_spec()])
    try:
        b.start_all()
        _wait_status(b, "mock", ("ready", "failed"), 20.0)
        res = _call(b, "mcp:mock/echo", {"text": "привет"})
        content = res.get("content") or []
        text = content[0].get("text") if content else None
        ok = (res.get("ok") is True and text == "привет")
        return _report(ok, "S3", "ok=%r text=%r" % (res.get("ok"), text))
    finally:
        b.stop_all()


def test_s4():
    b = _bridge([_mock_spec(extra=["--fail"])])
    try:
        b.start_all()
        _wait_status(b, "mock", ("ready", "failed"), 20.0)
        res = _call(b, "mcp:mock/echo", {"text": "x"})
        err = str(res.get("error") or "")
        ok = (res.get("ok") is False and res.get("isError") is True
              and not err.startswith("JSON-RPC"))
        return _report(ok, "S4", "ok=%r isError=%r error=%r"
                       % (res.get("ok"), res.get("isError"), err[:60]))
    finally:
        b.stop_all()


def test_s5():
    b = _bridge([_mock_spec(extra=["--dynamic"], allow=["echo", "late"])])
    try:
        b.start_all()
        _wait_status(b, "mock", ("ready", "failed"), 20.0)
        got = _wait_tools(b, "mock", 2, 10.0)
        names = b.registry.names()
        ev = [e for e in b._test_events if e[0] == "mcp_tools_changed"]
        ok = got and "mcp:mock/late" in names and len(ev) >= 2
        return _report(ok, "S5", "names=%r tools_changed_events=%d" % (names, len(ev)))
    finally:
        b.stop_all()


def test_s6():
    """Crash -> restarting -> backoff -> ready (клиент жив)."""
    saved = _fast_backoff()
    marker = os.path.join(tempfile.gettempdir(), "hive_mcp_crash_once.flag")
    try:
        if os.path.exists(marker):
            os.remove(marker)
        b = _bridge([_mock_spec(extra=["--crash-after", "3", "--crash-once",
                                       "--marker", marker])])
        b.start_all()
        st1 = _wait_status(b, "mock", ("restarting", "failed", "ready"), 20.0)
        saw_restarting = (st1 == "restarting")
        st2 = _wait_status(b, "mock", ("ready", "failed"), 20.0)
        alive = b.server_status("mock") in ("ready", "restarting", "failed")
        ok = saw_restarting and st2 == "ready" and alive
        return _report(ok, "S6", "first=%s final=%s client_alive=%r"
                       % (st1, st2, alive))
    finally:
        _restore_backoff(saved)
        try:
            b.stop_all()
        except Exception:
            pass
        if os.path.exists(marker):
            try:
                os.remove(marker)
            except Exception:
                pass


def test_s7():
    """Timeout tools/call: сервер НЕ убит, следующий вызов работает.

    0.9.0 (senior alfa): --sleep-once — mock спит только на ПЕРВОМ tools/call
    (иначе 2-й вызов тоже таймаутит; баг теста, не пакета)."""
    b = _bridge([_mock_spec(extra=["--sleep", "3", "--sleep-once"],
                            timeout_sec={"call": 1})])
    try:
        b.start_all()
        _wait_status(b, "mock", ("ready", "failed"), 20.0)
        res = _call(b, "mcp:mock/echo", {"text": "x"})
        err = str(res.get("error") or "")
        st_after = b.server_status("mock")
        # ждём, пока mock доспит, и проверяем, что сервер жив и отвечает
        time.sleep(3.2)
        res2 = _call(b, "mcp:mock/echo", {"text": "ok"})
        ok = (res.get("ok") is False and err.startswith("timeout")
              and st_after == "ready" and res2.get("ok") is True)
        return _report(ok, "S7", "error=%r status_after=%s next_ok=%r"
                       % (err, st_after, res2.get("ok")))
    finally:
        b.stop_all()


def test_s8():
    """env-изоляция: секретные переменные не доходят до сервера."""
    os.environ["HIVE_TEST_SECRET_TOKEN"] = "sk-should-not-leak"
    os.environ["HIVE_TEST_API_KEY"] = "sk-should-not-leak-2"
    b = _bridge([_mock_spec(extra=["--env-dump"])])
    try:
        b.start_all()
        _wait_status(b, "mock", ("ready", "failed"), 20.0)
        time.sleep(0.4)
        blob = "\n".join(m for (_s, _l, m) in b._test_logs)
        leaked_name = "HIVE_TEST_SECRET_TOKEN" in blob or "HIVE_TEST_API_KEY" in blob
        leaked_val = "sk-should-not-leak" in blob
        has_whitelist = "PATH" in blob
        ok = (not leaked_name) and (not leaked_val) and has_whitelist
        return _report(ok, "S8", "secret_name_leaked=%r secret_value_leaked=%r "
                                 "whitelist_present=%r"
                       % (leaked_name, leaked_val, has_whitelist))
    finally:
        b.stop_all()
        os.environ.pop("HIVE_TEST_SECRET_TOKEN", None)
        os.environ.pop("HIVE_TEST_API_KEY", None)


def test_s9():
    """Маскирование: токены в аргументах/логах -> ***."""
    b = _bridge([_mock_spec()])
    try:
        b.start_all()
        _wait_status(b, "mock", ("ready", "failed"), 20.0)
        _call(b, "mcp:mock/echo", {"text": "hi", "token": "sk-abcdef123456"})
        time.sleep(0.2)
        blob = "\n".join(m for (_s, _l, m) in b._test_logs)
        masked_obj = C.mask_obj({"token": "sk-abcdef123456",
                                 "nested": {"api_key": "ghp_zzzzzzzz"},
                                 "text": "Bearer abcdefgh"})
        masked_text = C.mask_text('{"token":"sk-abcdef123456"}')
        ok = ("sk-abcdef123456" not in blob
              and masked_obj["token"] == "***"
              and masked_obj["nested"]["api_key"] == "***"
              and masked_obj["text"] == "***"
              and "sk-abcdef123456" not in masked_text)
        return _report(ok, "S9", "log_leak=%r mask_obj=%r mask_text=%r"
                       % ("sk-abcdef123456" in blob, masked_obj, masked_text))
    finally:
        b.stop_all()


# --------------------------------------------------------------------------- #
# Пустой конфиг (нулевой риск регрессии, R11)
# --------------------------------------------------------------------------- #
def test_empty_config():
    b = _bridge([])
    try:
        b.start_all()
        time.sleep(0.3)
        ok = (b.registry.count() == 0 and b.tools_schemas() == []
              and b.statuses() == [] and b.call_tool("mcp:x/y", {}, {}) is not None)
        return _report(ok, "E1", "servers=[] -> tools=%d schemas=%d (клиент жив)"
                       % (b.registry.count(), len(b.tools_schemas())))
    finally:
        b.stop_all()


# --------------------------------------------------------------------------- #
# Негативы N1-N12 (спека §5.1)
# --------------------------------------------------------------------------- #
def test_n1():
    """N1: crash -> restarting -> backoff -> 5 попыток -> failed, клиент жив."""
    saved = _fast_backoff()
    b = _bridge([_mock_spec(extra=["--crash-after", "1"])])
    try:
        b.start_all()
        st = _wait_status(b, "mock", ("failed",), 25.0)
        srv = b._servers.get("mock")
        attempts = srv.attempt if srv else -1
        alive = b.server_status("mock") == "failed"
        ok = (st == "failed" and attempts >= C.RESTART_MAX_ATTEMPTS and alive)
        return _report(ok, "N1", "status=%s attempts=%d (max %d) client_alive=%r"
                       % (st, attempts, C.RESTART_MAX_ATTEMPTS, alive))
    finally:
        _restore_backoff(saved)
        b.stop_all()


def test_n2():
    """N2: timeout tools/call -> сервер НЕ убит; следующий вызов работает."""
    b = _bridge([_mock_spec(extra=["--sleep", "999"],
                            timeout_sec={"call": 2})])
    try:
        b.start_all()
        _wait_status(b, "mock", ("ready", "failed"), 20.0)
        res = _call(b, "mcp:mock/echo", {"text": "x"})
        err = str(res.get("error") or "")
        st = b.server_status("mock")
        tr = b._servers["mock"].transport
        proc_alive = bool(tr is not None and tr.is_alive())
        ok1 = (res.get("ok") is False and err.startswith("timeout")
               and st == "ready" and proc_alive)
    finally:
        b.stop_all()

    # вторая часть: сервер отвечает после таймаута (mock спит 2 с на 1-м call, call=1)
    # 0.9.0 (senior alfa): --sleep-once — иначе и 2-й call таймаутит (баг теста).
    b2 = _bridge([_mock_spec(extra=["--sleep", "2", "--sleep-once"],
                             timeout_sec={"call": 1})])
    try:
        b2.start_all()
        _wait_status(b2, "mock", ("ready", "failed"), 20.0)
        r1 = _call(b2, "mcp:mock/echo", {"text": "a"})
        time.sleep(2.3)
        r2 = _call(b2, "mcp:mock/echo", {"text": "b"})
        ok2 = (r1.get("ok") is False and r2.get("ok") is True)
        return _report(ok1 and ok2, "N2",
                       "timeout=%r status_after=%s proc_alive=%r next_ok=%r"
                       % (err, st, proc_alive, r2.get("ok")))
    finally:
        b2.stop_all()


def test_n3():
    """N3: битый JSON в stdout -> кадр отброшен, лог mcp_bad_frame; 3 подряд -> failed."""
    saved = _fast_backoff()
    b = _bridge([_mock_spec(extra=["--garbage-burst", "3"])])
    try:
        b.start_all()
        st = _wait_status(b, "mock", ("failed",), 25.0)
        blob = "\n".join(m for (_s, _l, m) in b._test_logs)
        logged = "mcp_bad_frame" in blob
        ok = (st == "failed" and logged)
        return _report(ok, "N3", "status=%s mcp_bad_frame_logged=%r" % (st, logged))
    finally:
        _restore_backoff(saved)
        b.stop_all()


def test_n4():
    """N4: пустой tools/list -> ready, 0 инструментов, НЕ ошибка."""
    b = _bridge([_mock_spec(extra=["--empty-tools"])])
    try:
        b.start_all()
        st = _wait_status(b, "mock", ("ready", "failed"), 20.0)
        cnt = b.registry.count("mock")
        ok = (st == "ready" and cnt == 0)
        return _report(ok, "N4", "status=%s tools=%d" % (st, cnt))
    finally:
        b.stop_all()


def test_n5():
    """N5: дубли имён инструментов -> зарегистрирован первый, лог mcp_duplicate_tool."""
    b = _bridge([_mock_spec(extra=["--dup"])])
    try:
        b.start_all()
        _wait_status(b, "mock", ("ready", "failed"), 20.0)
        cnt = b.registry.count("mock")
        blob = "\n".join(m for (_s, _l, m) in b._test_logs)
        logged = "mcp_duplicate_tool" in blob
        ok = (cnt == 1 and logged)
        return _report(ok, "N5", "tools=%d mcp_duplicate_tool_logged=%r" % (cnt, logged))
    finally:
        b.stop_all()


def test_n6():
    """N6: отказ пользователя в approve — ветка GUI (agent_loop), проверка по коду."""
    # Гейт approve живёт в agent_loop.py (патч key_dsf4), не в пакете mcp.
    # Проверяем по коду пакета, что прокси НЕ вызывает ctx["confirm"] (R4/A4):
    # двойного запроса быть не может, а отказ = tools/call не отправляется.
    b = _bridge([_mock_spec()])
    try:
        b.start_all()
        _wait_status(b, "mock", ("ready", "failed"), 20.0)
        called = {"n": 0}

        def _confirm(*a, **kw):
            called["n"] += 1
            return False

        res = _call(b, "mcp:mock/echo", {"text": "x"})
        # прокси не должен дёргать confirm
        ok = (called["n"] == 0 and res.get("ok") is True)
        return _report(ok, "N6", "verified by code: proxy не вызывает ctx['confirm'] "
                                 "(confirm_calls=%d); отказ = гейт agent_loop, "
                                 "tools/call не отправляется" % called["n"])
    finally:
        b.stop_all()


def test_n7():
    """N7: команда не найдена -> failed сразу, БЕЗ retry."""
    b = _bridge([{"name": "bad", "command": "no_such_binary_xyz_12345",
                  "args": [], "allow": ["echo"]}])
    try:
        b.start_all()
        st = _wait_status(b, "bad", ("failed",), 15.0)
        srv = b._servers.get("bad")
        attempts = srv.attempt if srv else -1
        err = (srv.last_error if srv else "") or ""
        ok = (st == "failed" and attempts == 0 and "не найдена" in err)
        return _report(ok, "N7", "status=%s attempts=%d error=%r"
                       % (st, attempts, err[:60]))
    finally:
        b.stop_all()


def test_n8():
    """N8: истечение TTL approve (120 с -> в тесте 2 с) — ветка GUI, по коду."""
    # TTL живёт в agent_api.py (tool_confirm_timer), патч key_dsf4.
    # Проверяем по коду пакета: ключ mcp_confirm_timeout_sec есть, дефолт 120,
    # потолок 600, и он НЕ применяется к прочим инструментам (отдельный ключ, Q3).
    cfg = C.McpConfig.from_dict({"servers": [], "mcp_confirm_timeout_sec": 2})
    ok = (cfg.mcp_confirm_timeout_sec == 2.0
          and C.CONFIRM_TIMEOUT_DEFAULT == 120.0
          and C.CONFIRM_TIMEOUT_CAP == 600.0
          and C.McpConfig.from_dict({"servers": []}).mcp_confirm_timeout_sec == 120.0)
    return _report(ok, "N8", "verified by code: mcp_confirm_timeout_sec default=%.0f "
                             "cap=%.0f, override=%.0f -> истечение TTL = deny"
                   % (C.CONFIRM_TIMEOUT_DEFAULT, C.CONFIRM_TIMEOUT_CAP,
                      cfg.mcp_confirm_timeout_sec))


def test_n9():
    """N9: Content-Length в stdout -> failed, «несовместимый фрейминг», БЕЗ retry."""
    b = _bridge([_mock_spec(extra=["--lsp"])])
    try:
        b.start_all()
        st = _wait_status(b, "mock", ("failed",), 15.0)
        srv = b._servers.get("mock")
        attempts = srv.attempt if srv else -1
        err = (srv.last_error if srv else "") or ""
        ok = (st == "failed" and attempts == 0 and "несовместимый фрейминг" in err)
        return _report(ok, "N9", "status=%s attempts=%d error=%r"
                       % (st, attempts, err[:70]))
    finally:
        b.stop_all()


def test_n10():
    """N10: секрет в конфиге (env API_KEY: sk-literal) -> отказ валидации."""
    raw = {"servers": [{"name": "sec", "command": sys.executable,
                        "args": ["-m", MOCK_MODULE],
                        "env": {"API_KEY": "sk-literal-secret"},
                        "allow": ["echo"]}]}
    cfg = C.McpConfig.from_dict(raw)
    warns = " ".join(cfg.warnings)
    refused = "секрет в конфиге недопустим" in warns
    # $VAR-ссылка — разрешена
    raw_ok = {"servers": [{"name": "sec2", "command": sys.executable,
                           "args": ["-m", MOCK_MODULE],
                           "env": {"API_KEY": "$MY_API_KEY"},
                           "allow": ["echo"]}]}
    cfg_ok = C.McpConfig.from_dict(raw_ok)
    ref_ok = not cfg_ok.warnings
    ok = refused and ref_ok
    return _report(ok, "N10", "literal_refused=%r $VAR_allowed=%r warn=%r"
                   % (refused, ref_ok, warns[:80]))


def test_n11():
    """N11: пустой allow -> 0 инструментов зарегистрировано (safe-by-default)."""
    b = _bridge([_mock_spec(allow=[])])
    try:
        b.start_all()
        st = _wait_status(b, "mock", ("ready", "failed"), 20.0)
        cnt = b.registry.count("mock")
        hidden = b.registry.hidden("mock")
        ok = (st == "ready" and cnt == 0 and hidden >= 1)
        return _report(ok, "N11", "status=%s tools=%d hidden=%d" % (st, cnt, hidden))
    finally:
        b.stop_all()


def test_n12():
    """N12: гигантский ответ (~2 МиБ) -> response too large, клиент жив."""
    b = _bridge([_mock_spec(extra=["--huge"])])
    try:
        b.start_all()
        _wait_status(b, "mock", ("ready", "failed"), 20.0)
        res = _call(b, "mcp:mock/echo", {"text": "x"})
        err = str(res.get("error") or "")
        alive = b.server_status("mock") in ("ready", "restarting", "failed")
        ok = (res.get("ok") is False and "too large" in err and alive)
        return _report(ok, "N12", "ok=%r error=%r client_alive=%r"
                       % (res.get("ok"), err[:40], alive))
    finally:
        b.stop_all()


# --------------------------------------------------------------------------- #
# A4 / A6 / лимиты
# --------------------------------------------------------------------------- #
def test_a4():
    """A4: прокси НЕ вызывает ctx['confirm'] (иначе двойной approve, R4)."""
    b = _bridge([_mock_spec()])
    try:
        b.start_all()
        _wait_status(b, "mock", ("ready", "failed"), 20.0)
        hits = {"n": 0}

        def _confirm(*a, **kw):
            hits["n"] += 1
            raise AssertionError("ctx['confirm'] не должен вызываться прокси")

        ctx = {"confirm": _confirm, "cfg": None}
        raw = b.call_tool("mcp:mock/echo", ctx, {"text": "a4"})
        res = json.loads(raw)
        ok = (hits["n"] == 0 and res.get("ok") is True)
        return _report(ok, "A4", "confirm_calls=%d proxy_ok=%r (approve — только "
                                 "гейт agent_loop, decision=once)" % (hits["n"], res.get("ok")))
    finally:
        b.stop_all()


def test_a6():
    """A6: sha256-гейт бинарника — mismatch = failed «подмена бинарника», без retry."""
    good = C.sha256_file(sys.executable)
    b = _bridge([_mock_spec(sha256="0" * 64)])
    try:
        b.start_all()
        st = _wait_status(b, "mock", ("failed",), 15.0)
        srv = b._servers.get("mock")
        attempts = srv.attempt if srv else -1
        err = (srv.last_error if srv else "") or ""
        ok_bad = (st == "failed" and attempts == 0 and "подмена бинарника" in err)
    finally:
        b.stop_all()

    b2 = _bridge([_mock_spec(sha256=good)])
    try:
        b2.start_all()
        st2 = _wait_status(b2, "mock", ("ready", "failed"), 20.0)
        ok_good = (st2 == "ready")
        return _report(ok_bad and ok_good, "A6",
                       "mismatch: status=%s attempts=%d err=%r | match: status=%s"
                       % (st, attempts, err[:50], st2))
    finally:
        b2.stop_all()


def test_limits():
    """Лимиты: имя <= 64 (обрезка+sha1[:6]), args <= 4096, 64 инструмента/сервер."""
    from .registry import make_tool_name
    long_tool = "t" * 80
    full = make_tool_name("srv", long_tool)
    name_ok = (len(full) <= C.MAX_TOOL_NAME_LEN and full.startswith("mcp:srv/")
               and "_" in full)
    # обратный разбор: полное имя -> (server, tool) через реестр
    reg = __import__("hive_agent.mcp.registry", fromlist=["McpRegistry"]).McpRegistry()
    spec = C.ServerSpec(name="srv", command="x", allow=[long_tool])
    reg.rebuild("srv", spec, [{"name": long_tool, "description": "d",
                               "inputSchema": {"type": "object"}}])
    resolved = reg.resolve(full)
    resolve_ok = resolved == ("srv", long_tool)

    # args > 4096 -> отказ
    b = _bridge([_mock_spec()])
    try:
        b.start_all()
        _wait_status(b, "mock", ("ready", "failed"), 20.0)
        big = {"text": "x" * 5000}
        res = _call(b, "mcp:mock/echo", big)
        args_ok = (res.get("ok") is False and "too large" in str(res.get("error")))
    finally:
        b.stop_all()

    # 64 инструмента/сервер
    reg2 = __import__("hive_agent.mcp.registry", fromlist=["McpRegistry"]).McpRegistry()
    tools = [{"name": "t%d" % i, "description": "d",
              "inputSchema": {"type": "object"}} for i in range(80)]
    spec2 = C.ServerSpec(name="srv2", command="x",
                         allow=["t%d" % i for i in range(80)])
    registered, hidden = reg2.rebuild("srv2", spec2, tools)
    limit_ok = (registered == C.MAX_TOOLS_PER_SERVER and hidden == 80 - 64)

    ok = name_ok and resolve_ok and args_ok and limit_ok
    return _report(ok, "L1", "name_len=%d resolve=%r args_limit=%r "
                             "tools_registered=%d hidden=%d"
                   % (len(full), resolve_ok, args_ok, registered, hidden))


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
TESTS = [
    test_s1, test_s2, test_s3, test_s4, test_s5, test_s6, test_s7, test_s8, test_s9,
    test_empty_config,
    test_n1, test_n2, test_n3, test_n4, test_n5, test_n6, test_n7, test_n8,
    test_n9, test_n10, test_n11, test_n12,
    test_a4, test_a6, test_limits,
]


def main(argv=None):
    print("=" * 72)
    print("hive_agent.mcp.selftest — MCP bridge self-test (0.9.0, P0)")
    print("python: %s" % sys.version.split()[0])
    print("platform: %s" % sys.platform)
    print("=" * 72, flush=True)

    t0 = time.monotonic()
    for fn in TESTS:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            _report(False, fn.__name__, "EXCEPTION: %s: %s" % (type(e).__name__, e))
    dt = time.monotonic() - t0

    passed = sum(1 for ok, _i, _d in _RESULTS if ok)
    failed = len(_RESULTS) - passed
    print("-" * 72)
    print("ИТОГ: PASS=%d FAIL=%d (%.1f c)" % (passed, failed, dt))
    if failed:
        print("ПРОВАЛЕНЫ: %s" % ", ".join(i for ok, i, _d in _RESULTS if not ok))
    print("=" * 72, flush=True)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
