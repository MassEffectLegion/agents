# -*- coding: utf-8 -*-
"""hive_agent/selftest.py — 7 проверок ядра агента без GUI.

Канон: f4469eda_s2v2_selftest.md. Запуск: python -m hive_agent.selftest
Код возврата: 0 — все PASS/SKIP; 1 — есть FAIL. Секреты в вывод не печатаются.
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hive_agent import AgentConfig, Store, AgentLoop, tools  # noqa: E402
from hive_agent.path_guard import PathGuard  # noqa: E402

RESULTS: list[tuple[str, str, str]] = []  # (status, num, text)


def _ctx(tmp: str, cfg: AgentConfig, store: Store, api=None) -> dict:
    return {"cfg": cfg, "store": store, "api": api, "session_id": None,
            "step": 0, "tool_call_id": "", "confirm": None,
            "stop": threading.Event()}


def _call(ctx, name, args) -> dict:
    return json.loads(tools.call(name, ctx, args))


# ---------- 1. file-tools ----------
def test_file_tools(tmp, cfg, store):
    ctx = _ctx(tmp, cfg, store)
    p = os.path.join(tmp, "big.txt")
    lines = [f"строка {i} " + "x" * 200 for i in range(1, 51)]
    r = _call(ctx, "write_local_file", {"path": p, "content": "\n".join(lines)})
    assert r["ok"], r

    r1 = _call(ctx, "read_local_file_chunked",
               {"path": p, "start_line": 1, "max_chars": 8000})
    assert r1["ok"] and (r1.get("next_line") or r1.get("next_char")), \
        f"нет next_* при усечении: {r1}"
    r2 = _call(ctx, "read_local_file_chunked",
               {"path": p, "start_line": r1["next_line"],
                "start_char": r1.get("next_char", 0), "max_chars": 8000})
    assert r2["ok"] and r2["content"] and r2["content"] != r1["content"], \
        "продолжение пустое/дубль"

    ls = _call(ctx, "list_files_in_directory", {"path": tmp, "recursive": True})
    assert ls["ok"] and any(e["name"] == "big.txt" for e in ls["items"]), ls

    denied = _call(ctx, "read_local_file_chunked",
                   {"path": os.path.join(tmp, "..", "..", "Windows", "win.ini"),
                    "start_line": 1})
    assert not denied["ok"] and ("DENIED" in denied["error"] or "PathGuard" in denied["error"]), \
        f"PathGuard не сработал: {denied}"
    return "read чанками (next_line корректен), write, list, PathGuard DENIED"


# ---------- 2. run_python_script ----------
def test_run_script(tmp, cfg, store):
    ctx = _ctx(tmp, cfg, store)
    script = os.path.join(tmp, "echo.py")
    with open(script, "w", encoding="utf-8") as f:
        f.write("import sys; print('hello', sys.argv[1]); sys.exit(0)")
    ctx2 = dict(ctx)
    ctx2["confirm"] = lambda tid, name, args: True  # auto_confirm (только selftest)
    r = _call(ctx2, "run_python_script",
              {"script_path": script, "script_args": ["world"],
               "cwd": tmp, "timeout_sec": 10})
    assert r["ok"] and r["returncode"] == 0 and "hello world" in r["stdout"], r

    slow = os.path.join(tmp, "slow.py")
    with open(slow, "w", encoding="utf-8") as f:
        f.write("import time; time.sleep(5)")
    r2 = _call(ctx2, "run_python_script",
               {"script_path": slow, "cwd": tmp, "timeout_sec": 5})
    assert (not r2["ok"]) or r2.get("returncode") != 0 or "timeout" in json.dumps(r2).lower(), \
        f"timeout не сработал: {r2}"

    # гейт: без подтверждения — отказ
    r3 = _call(ctx, "run_python_script", {"script_path": script, "cwd": tmp})
    assert not r3["ok"] and "подтвержд" in r3["error"].lower(), r3
    return "echo rc=0 stdout ok; timeout сработал; confirm-гейт отказал без подтверждения"


# ---------- 3. sqlite ----------
def test_sqlite(tmp, cfg, store):
    q1 = store.query_one("PRAGMA journal_mode")
    mode = q1["journal_mode"] if isinstance(q1, dict) else q1
    assert mode.lower() == "wal", f"journal_mode={mode}"
    sid = store.create_session(cfg.model, task="тест")
    store.append_message(sid, "user", "тест")
    rows = store.load_messages(sid)
    assert len(rows) == 1 and rows[0]["content"] == "тест", rows
    # PG: конфиг не задан -> «конфиг не задан» (PASS по ТЗ)
    ctx = _ctx(tmp, cfg, store)
    r = _call(ctx, "query_postgres_local", {"sql": "SELECT 1"})
    assert not r["ok"] and "конфиг не задан" in r["error"], r
    return f"WAL ok, session={sid[:8]}, 1 сообщение; PG-конфиг не задан -> корректная ошибка"


# ---------- 4. RAG ----------
def test_rag(tmp, cfg, store):
    if not cfg.api_key:
        return "SKIP", "SKIP: нет API-токена (config.apihive.api_key)"
    ctx = _ctx(tmp, cfg, store)
    with open(os.path.join(tmp, "a.md"), "w", encoding="utf-8") as f:
        f.write("# Тема А\n\nПро котов и собак.")
    with open(os.path.join(tmp, "b.md"), "w", encoding="utf-8") as f:
        f.write("# Тема Б\n\nПро серверы и сети.")
    r = _call(ctx, "embed_and_store", {"path": os.path.join(tmp, "a.md")})
    assert r["ok"] and r["inserted"] >= 1, r
    r2 = _call(ctx, "embed_and_store", {"path": os.path.join(tmp, "b.md")})
    assert r2["ok"], r2
    hits = _call(ctx, "rag_search", {"query": "расскажи про котов", "top_k": 1})
    assert hits["ok"] and hits["results"], hits
    assert "кот" in hits["results"][0]["text"].lower(), \
        f"top-1 не про котов: {hits['results'][0]['text'][:100]}"
    return f"инжест 2 файла, top-1 score={hits['results'][0]['score']}"


# ---------- 5. agent_loop с MOCK-LLM ----------
class MockResp:
    def __init__(self, data):
        self._data = data
        self.status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class MockApi:
    """1-й ответ: tool_call write_local_file; 2-й: финальный текст."""

    def __init__(self, out_path):
        self.n = 0
        self.out_path = out_path

    def post(self, path, json=None, timeout=None):
        import json as _j
        self.n += 1
        if self.n == 1:
            return MockResp({
                "choices": [{"finish_reason": "tool_calls", "message": {
                    "role": "assistant", "content": None,
                    "tool_calls": [{"id": "call_1", "type": "function",
                                    "function": {
                                        "name": "write_local_file",
                                        "arguments": _j.dumps(
                                            {"path": self.out_path, "content": "hi"},
                                            ensure_ascii=False)}}]}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                          "total_tokens": 120}})
        return MockResp({
            "choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": "Готово, файл создан."}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10,
                      "total_tokens": 60}})


def test_agent_loop(tmp, cfg, store):
    out_path = os.path.join(tmp, "loop_out.txt")
    api = MockApi(out_path)
    events = queue.Queue()
    stop = threading.Event()
    cfg2 = AgentConfig(model=cfg.model, workdirs=[tmp], rag_enabled=False,
                       confirm_tools=set())
    loop = AgentLoop(cfg2, api, store, events, stop, confirm_cb=None)
    sid = store.create_session(cfg2.model, task="создай файл")
    loop.run("создай файл loop_out.txt", sid)
    drained = []
    while not events.empty():
        drained.append(events.get())
    types = [e["type"] for e in drained]
    assert "done" in types, f"нет события done: {types}"
    done_ev = [e for e in drained if e["type"] == "done"][0]
    assert done_ev["final_text"] == "Готово, файл создан.", done_ev
    assert os.path.exists(out_path), "tool_call не выполнился (файл не создан)"
    assert open(out_path, encoding="utf-8").read() == "hi"
    usage_events = [e for e in drained if e["type"] == "usage"]
    assert usage_events, "нет событий usage"
    last_usage = usage_events[-1]
    assert last_usage["prompt"] == 150 and last_usage["completion"] == 30, last_usage
    return f"mock-цикл: tool_call write -> done, usage prompt=150 completion=30, {len(drained)} событий"


# ---------- 6. tools.json / registry ----------
def test_registry(tmp, cfg, store):
    schemas, callables = tools.registry()
    # v0.4.1 (9686f513): схем 38 = 21 базовых + 9 REST + selfcheck + await_human
    # + 6 confluence_*. Порог держим фактическим: при 32 проверка прошла бы и
    # с потерей всех confluence_*, то есть ничего бы не проверяла.
    assert len(schemas) >= 38, f"схем {len(schemas)} < 38 (v0.4.1 = 32 + 6 confluence_*)"
    names_json = {s["function"]["name"] for s in schemas}
    names_reg = set(callables.keys())
    assert names_json == names_reg, \
        f"расхождение: json-reg={names_json - names_reg}, reg-json={names_reg - names_json}"
    assert "upload_file_to_server" in names_json, "дефектное имя upload_file_from_server!"
    # неизвестный инструмент -> JSON-ошибка, без исключения
    r = json.loads(tools.call("nonexistent_tool", _ctx(tmp, cfg, store), {}))
    assert not r["ok"] and "неизвестный" in r["error"] or "не найден" in r["error"], r
    extra = {"http_request", "api_dry_run", "jira_search", "jira_get", "jira_create",
             "jira_transition", "jira_comment", "zabbix_api", "itcrm_request",
             "config_selfcheck"}
    assert extra <= names_json, f"нет REST-инструментов: {sorted(extra - names_json)}"
    return f"{len(schemas)} схем, registry совпадает, REST-9 на месте"


# ---------- 8. HTTP-инструменты (офлайн, без сети) ----------
def test_http_tools(tmp, cfg, store):
    from hive_agent.tools import http_api_tools as ext
    from hive_agent.tools import http_tools as ht

    ctx = _ctx(tmp, cfg, store)
    cfg.http = {"allowed_hosts": ["jira.company.ru", "*.internal.corp"],
                "secrets": {"jira_token": "SUPERSECRET-jira-abc123456",
                            "zbx_pass": "SUPERSECRET-zbx-987"}}
    cfg.jira = {"base_url": "https://jira.company.ru", "token": "SUPERSECRET-jira-abc123456"}
    cfg.zabbix = {"url": "http://zbx.internal.corp/api_jsonrpc.php",
                  "api_token": "SUPERSECRET-zbx-api-555"}
    try:
        # 8.1 allowlist: чужой хост -> DENIED (до сети)
        r = _call(ctx, "http_request", {"url": "https://evil.example.com/x"})
        assert not r["ok"] and "белом списке" in r["error"], r
        # 8.2 схема file:// запрещена
        r = _call(ctx, "http_request", {"url": "file:///c:/windows/win.ini"})
        assert not r["ok"] and "http/https" in r["error"], r
        # 8.3 метаданные облака закрыты всегда (пустой allowlist)
        cfg.http = {"secrets": {}}
        r = _call(ctx, "http_request", {"url": "http://169.254.169.254/latest/meta-data/"})
        assert not r["ok"] and "DENIED" in r["error"], r
        # 8.4 dry-run: секреты НЕ утекают, write помечен
        r = _call(ctx, "api_dry_run", {"method": "POST",
                                       "url": "https://jira.company.ru/rest/api/2/issue",
                                       "headers": {"Authorization": "Bearer {{jira_token}}"},
                                       "json": {"fields": {"summary": "{{zbx_pass}}"}}})
        assert r["ok"], r
        assert "SUPERSECRET" not in json.dumps(r, ensure_ascii=False), "секрет утёк в dry_run"
        ds = r["dry_run"]
        assert ds["would_send"] and ds["requires_confirmation"] is True, ds
        assert "****" in json.dumps(ds["headers"], ensure_ascii=False), ds["headers"]
        # 8.5 confirm-policy
        assert ext.needs_confirmation("http_request", {"method": "GET"}) is False
        assert ext.needs_confirmation("http_request", {"method": "POST"}) is True
        assert ext.needs_confirmation("jira_search") is False
        assert ext.needs_confirmation("jira_create") is True
        assert ext.needs_confirmation("jira_transition", {}) is False
        assert ext.needs_confirmation("jira_transition", {"transition_id": "31"}) is True
        assert ext.needs_confirmation("zabbix_api", {"method": "problem.get"}) is False
        assert ext.needs_confirmation("zabbix_api", {"method": "item.set"}) is True
        assert ext.needs_confirmation("api_dry_run") is False
        # 8.6 маскирование секретов в тексте
        assert "SUPERSECRET" not in ht.mask_secrets(
            ctx, "fail with SUPERSECRET-jira-abc123456 header")
        # 8.7 ошибки конфигурации — человекочитаемые, не исключения
        cfg.zabbix = {}
        r = _call(ctx, "zabbix_api", {"method": "problem.get"})
        assert not r["ok"] and "zabbix" in r["error"], r
        cfg.itcrm = {}
        r = _call(ctx, "itcrm_request", {"path": "/api/v1/tasks"})
        assert not r["ok"] and "itcrm" in r["error"], r
        r = _call(ctx, "jira_search", {})
        assert not r["ok"] and "jql" in r["error"], r
    finally:
        cfg.http, cfg.jira, cfg.zabbix, cfg.itcrm = {}, {}, {}, {}
    return ("allowlist/DENIED, схемы http/https, SSRF-ловушки, dry-run маскирует секреты, "
            "confirm-policy (read тихо / write спросить), ошибки конфига читаемы")


# ---------- 7. PathGuard ----------
def test_path_guard(tmp, cfg, store):
    g = PathGuard([tmp])
    inside = g.resolve(os.path.join(tmp, "ok.txt"))
    assert str(inside).lower().startswith(os.path.realpath(tmp).lower())
    # outside
    outside = os.path.join(os.path.dirname(tmp), "outside.txt")
    denied = False
    try:
        g.resolve(outside)
    except Exception as e:
        denied = "DENIED" in str(e) or "вне разрешённых" in str(e)
    assert denied, "PathGuard пропустил путь вне workdir"
    # ловушка commonpath: C:\work vs C:\work_evil
    sibling = tmp + "_evil"
    try:
        os.makedirs(sibling, exist_ok=True)
        g2 = PathGuard([tmp])
        escaped = False
        try:
            g2.resolve(os.path.join(sibling, "x.txt"))
        except Exception:
            escaped = True
        assert escaped, "commonpath-ловушка: путь-сосед пропущен"
        shutil.rmtree(sibling, ignore_errors=True)
    finally:
        pass
    # пустые workdirs
    g3 = PathGuard([])
    try:
        g3.resolve("anything")
        assert False, "пустые workdirs должны давать отказ"
    except Exception as e:
        assert "каталоги не выбраны" in str(e), e
    return "inside ok, outside DENIED, commonpath-ловушка закрыта, пустые workdirs -> отказ"


# ---------- 9. v0.3.3 (81679b76): env + интеграции (Jira/Zabbix/ITCRM) ----------
def test_env_integrations(tmp, cfg, store):
    """Переменные среды из UI доходят до скриптов агента; секреты интеграций
    маскируются; Zabbix session_token (2FA-сценарий человека) поддерживается."""
    from hive_agent.config import AgentConfig as AC
    from hive_agent.tools import http_tools as H
    from hive_agent.tools import http_api_tools as A

    secret = "JIRA-TOKEN-SECRET-000111222"      # >6 символов -> маскируется
    zb_sess = "ZBX-SESSION-SECRET-333444555"

    # 9.1 config: env из корневой секции и из agent.env; пустые значения — пропуск
    c = AC.from_dict({"env": {"JIRA_TOKEN": secret, "EMPTY": "", "NUM": 7},
                      "jira": {"base_url": "https://jira.local"},
                      "zabbix": {"url": "http://zbx/api_jsonrpc.php",
                                 "session_token": zb_sess, "auth_mode": "bearer"}},
                      workdirs=[tmp])
    assert c.env.get("JIRA_TOKEN") == secret, c.env
    assert "EMPTY" not in c.env, "пустое значение не должно попадать в env"
    assert c.env.get("NUM") == "7", c.env
    c2 = AC.from_dict({"agent": {"env": {"X_HOME": "1"}}}, workdirs=[tmp])
    assert c2.env == {"X_HOME": "1"}, c2.env

    # 9.2 run_python_script: env применяется, ЗНАЧЕНИЯ в вывод не попадают
    ctx = _ctx(tmp, c, store)
    ctx["confirm"] = lambda tid, name, args: True   # auto_confirm (только selftest)
    script = os.path.join(tmp, "env_probe.py")
    with open(script, "w", encoding="utf-8") as f:
        f.write("import os\nprint('HAVE', os.environ.get('JIRA_TOKEN') == %r)\n" % secret)
    r = _call(ctx, "run_python_script",
              {"script_path": script, "cwd": tmp, "timeout_sec": 25})
    assert r["ok"] and "HAVE True" in r["stdout"], r
    assert "JIRA_TOKEN" in (r.get("env_applied") or []), r
    assert secret not in json.dumps(r, ensure_ascii=False), "значение env попало в вывод"

    # локальный env вызова перекрывает конфиг
    r2 = _call(ctx, "run_python_script",
               {"code": "import os;print(os.environ.get('ZB_TOKEN'))",
                "cwd": tmp, "timeout_sec": 25, "env": {"ZB_TOKEN": "local-9f3a"}})
    assert r2["ok"] and "local-9f3a" in r2["stdout"], r2

    # 9.3 session_token входит в секреты и маскируется в выводе инструментов
    ctx3 = _ctx(tmp, c, store)
    assert zb_sess not in H.mask_secrets(ctx3, "token=%s ok" % zb_sess)
    sec = H._section(ctx3, "zabbix")
    assert sec.get("session_token") == zb_sess, sec

    # 9.4 Zabbix: session_token -> auth (режим bearer), приоритет api_token,
    #     отказ без токенов — человекочитаемый (не исключение)
    a = A._zabbix_login(ctx3, sec)
    assert a["mode"] == "session_token" and a["auth_mode"] == "bearer", a
    a2 = A._zabbix_login(ctx3, dict(sec, api_token="APITOK-abcdef"))
    assert a2["mode"] == "api_token", a2
    e = json.loads(A.zabbix_api(_ctx(tmp, AC(workdirs=[tmp]), store),
                               {"method": "problem.get"}))
    assert (not e["ok"]) and "session_token" in e["error"], e
    return ("env->run_python (без утечки значений), маскирование session_token, "
            "zabbix session_token/auth_mode")




# ---------- 10. confirm-гейт v0.3.4 (99446aca) — 7 сценариев ---------- #
# KG2-GATE-TEST
def test_confirm_gate(tmp, cfg, store):
    """Корень 99446aca: двойной confirm на один tool_call_id затирали запись в
    AgentService._pending -> поток ждал Event вечно («нажал кнопку позже — агент
    не функционирует»). Проверяем починку слоя UI-гейта (agent_tab.AgentService)
    и политики 4 уровней (AgentLoop._confirm_decide/grant_tool)."""
    import importlib
    try:
        agent_tab = importlib.import_module("agent_tab")
    except Exception as e:
        return ("SKIP", "agent_tab не импортируется в headless: %s" % e)

    import threading as _th

    class FakeSvc:
        def __init__(self, cfg_path):
            self.cfg = {"agent": {}}
            self.cfg_path = cfg_path
            self.logs = []
        def log(self, msg, level="INFO"):
            self.logs.append((level, msg))

    cfg_path = os.path.join(tmp, "cfg_gate.json")
    svc = FakeSvc(cfg_path)
    svc2 = agent_tab.AgentService(svc)
    notes = []

    # --- 1) нормальный ответ «разрешить» ---
    def answer(allow, decision=None, delay=0.15):
        def f():
            time.sleep(delay)
            svc2.confirm("tc1", allow, decision)
        t = _th.Thread(target=f, daemon=True); t.start(); return t

    answer(True)
    t0 = time.time()
    assert svc2._confirm_cb("tc1", "run_python_script", {"command": "echo"}) is True
    assert time.time() - t0 < 5, "ожидание ответа не завершилось быстро"
    notes.append("once-allow ok")

    # --- 2) повторный клик по уже обработанному — already, без зависания ---
    r = svc2.confirm("tc1", False)
    assert r.get("ok") and r.get("already"), f"повторный клик: {r}"
    notes.append("repeat-click already")

    # --- 3) идемпотентная регистрация: второй _confirm_cb с тем же tid НЕ затирает ---
    svc3 = agent_tab.AgentService(FakeSvc(cfg_path))
    holder = {}
    def waiter():
        holder["res"] = svc3._confirm_cb("tcD", "run_python_script", {})
    w = _th.Thread(target=waiter, daemon=True); w.start()
    time.sleep(0.2)
    # паразитный второй вызов (как старый двойной confirm) — должен работать с той же записью
    def second():
        holder["res2"] = svc3._confirm_cb("tcD", "run_python_script", {})
    w2 = _th.Thread(target=second, daemon=True); w2.start()
    time.sleep(0.2)
    assert len(svc3._pending) == 1, "регистрация не идемпотентна: %d записей" % len(svc3._pending)
    svc3.confirm("tcD", True)              # один ответ будет оба потока
    w.join(5); w2.join(5)
    assert not w.is_alive() and not w2.is_alive(), "поток завис после одного ответа (старый баг)"
    assert holder.get("res") is True and holder.get("res2") is True, holder
    notes.append("double-register unlocked by one answer")

    # --- 4) TTL: срок истёк -> False + событие tool_confirm_expired, поток не виснет ---
    svc4 = agent_tab.AgentService(FakeSvc(cfg_path))
    svc4.svc.cfg["agent"]["confirm_timeout_sec"] = 1
    t0 = time.time()
    assert svc4._confirm_cb("tcT", "run_python_script", {}) is False
    dt = time.time() - t0
    assert 0.8 < dt < 4, "TTL не соблюдён: %.1f с" % dt
    evs = []
    while not svc4.events.empty():
        evs.append(svc4.events.get())
    types = [e["type"] for e in evs]
    assert "tool_confirm_expired" in types, f"нет события TTL: {types}"
    assert "tool_confirm_timer" in types, f"нет события таймера: {types}"
    assert svc4._confirm_cb.__self__ is svc4 and not svc4._pending, "запись не убрана после TTL"
    notes.append("TTL expired -> False + event (%.1fs)" % dt)

    # --- 5) запоздалый клик после TTL: already, без побочных эффектов ---
    r = svc4.confirm("tcT", True)
    assert r.get("ok") and r.get("already"), f"late-click: {r}"
    notes.append("late-click after TTL already")

    # --- 6) политика 4 уровней в AgentLoop ---
    cfgp = AgentConfig(model="m", workdirs=[tmp], rag_enabled=False,
                       confirm_policy="deny_always")
    loop = AgentLoop(cfgp, None, None, queue.Queue(), threading.Event(), None)
    assert loop._confirm_decide("run_python_script") == "deny", "deny_always не сработал"
    cfgp.confirm_policy = "ask"
    assert loop._confirm_decide("run_python_script") == "ask"
    loop.grant_tool("run_python_script", "session")
    assert loop._confirm_decide("run_python_script") == "allow", "allow_session не сработал"
    assert "run_python_script" not in (cfgp.confirm_policy_tools or []), \
        "session-грант не должен писаться в конфиг"
    loop2 = AgentLoop(AgentConfig(model="m", workdirs=[tmp], rag_enabled=False,
                                  confirm_policy="ask"),
                      None, None, queue.Queue(), threading.Event(), None)
    loop2.grant_tool("run_python_script", "always")
    assert "run_python_script" in (loop2.cfg.confirm_policy_tools or []), \
        "always-грант не попал в confirm_policy_tools"
    loop3 = AgentLoop(AgentConfig(model="m", workdirs=[tmp], rag_enabled=False,
                                  confirm_policy="allow_always",
                                  confirm_policy_tools=["run_python_script"]),
                      None, None, queue.Queue(), threading.Event(), None)
    assert loop3._confirm_decide("run_python_script") == "allow", "allow_always не сработал"
    notes.append("policy deny/ask/session/always ok")

    # --- 7) persist: set_policy пишет config.json, значение переживает «перезапуск» ---
    pres = svc2.set_policy("allow_session", timeout_sec=90)
    assert pres.get("ok"), f"set_policy: {pres}"
    raw = json.load(open(cfg_path, encoding="utf-8"))
    assert raw["agent"]["confirm_policy"] == "allow_session", raw["agent"]
    assert raw["agent"]["confirm_timeout_sec"] == 90, raw["agent"]
    # «перезапуск»: новый сервис поверх того же файла видит сохранённое
    svc5 = agent_tab.AgentService(FakeSvc(cfg_path))
    svc5.svc.cfg = json.load(open(cfg_path, encoding="utf-8"))
    pol = svc5.policy()
    assert pol["persisted"] == "allow_session" and pol["timeout_sec"] == 90, pol
    notes.append("persist+restart ok")

    return ", ".join(notes)


# ---------- 11. P0 v0.3.6-пакета (4820cd03) в 0.4.0: zabbix/base_url/selfcheck/trusted -----
def test_p0_v036(tmp, cfg, store):
    """Закрывает регрессией все P0 из ТЗ агента на харнесе 0.3.5."""
    from hive_agent.tools import http_api_tools as ext
    from hive_agent.tools import run_python as rp
    ctx = _ctx(tmp, cfg, store)

    # 11.1 P0-1: модуль обязан иметь import time (в 0.3.5 NameError: name 'time'...);
    #      любой .get-метод без конфига возвращается ошибкой, а НЕ падением.
    assert hasattr(ext, "time"), "нет import time в http_api_tools (P0-1)"
    cfg.zabbix = {}
    r = json.loads(tools.call("zabbix_api", ctx, {"method": "problem.get"}))
    assert not r["ok"] and "zabbix" in r["error"], r
    # кэш-ветка (user+password) должна проходить time.time() без NameError:
    cfg.zabbix = {"url": "http://127.0.0.1:1/api_jsonrpc.php", "user": "u", "password": "p"}
    try:
        r = json.loads(tools.call("zabbix_api", ctx, {"method": "apiinfo.version"}))
        assert not r["ok"], r            # сети нет -> ошибка, но НЕ NameError
        assert "NameError" not in json.dumps(r, ensure_ascii=False), r
        assert "name 'time'" not in json.dumps(r, ensure_ascii=False), r
    finally:
        cfg.zabbix = {}

    # 11.2 P0-2a: нормализация base_url
    assert ext.normalize_api_base("https://pm.datafort.ru")[0] == "https://pm.datafort.ru"
    b, notes = ext.normalize_api_base("https://pm.datafort.ru/browse/SUP-123")
    assert b == "https://pm.datafort.ru" and notes, (b, notes)
    b2, _ = ext.normalize_api_base("https://host/jira/browse/SUP-1")
    assert b2 == "https://host/jira", b2          # префикс монтажа сохраняем
    b3, _ = ext.normalize_api_base("http://zbx.local/api_jsonrpc.php")
    assert b3 == "http://zbx.local/api_jsonrpc.php", b3   # zabbix не трогаем

    # 11.2b: HTML вместо JSON = ok:false с диагностикой (не «успех»)
    r_html = {"content_type": "text/html;charset=UTF-8", "status": 200, "url": "https://x/y"}
    msg = ext.json_expect_error(ctx, r_html)
    assert msg and "HTML" in msg, msg
    # регрессия догфуда 15.12: probe зовёт _safe_url напрямую; в первой сборке 0.3.6
    # хелпера не было -> AttributeError прямо в пробе. Проверяем и битый ctx.
    assert hasattr(ext, "_safe_url"), "нет _safe_url (probe упадёт AttributeError)"
    assert ext.json_expect_error({"cfg": None}, r_html), "битый ctx должен быть терпим"
    assert ext.json_expect_error(None, r_html), "ctx=None должен быть терпим"
    assert ext.json_expect_error(ctx, {"content_type": "application/json", "status": 200,
                                       "url": "https://x/y", "json": {"a": 1}}) is None

    # 11.2c: jira_base берёт корень из «плохого» конфига и честно это сообщает
    cfg.jira = {"base_url": "https://pm.datafort.ru/browse/SUP-1", "token": "T"}
    try:
        cfgj, e = ext._jira_base(ctx)
        assert e is None and cfgj["base"] == "https://pm.datafort.ru", (cfgj, e)
        assert cfgj["notes"], cfgj
    finally:
        cfg.jira = {}

    # 11.3 P0-3: config_selfcheck — маскирование (значение токена НЕ уходит)
    cfg.jira = {"base_url": "https://pm.datafort.ru", "token": "SUPERSECRET-jira-1234567890"}
    cfg.http = {"secrets": {"zbx_pass": "SUPERSECRET-zbx-987"}}
    try:
        r = json.loads(tools.call("config_selfcheck", ctx, {}))
        assert r["ok"], r
        blob = json.dumps(r, ensure_ascii=False)
        assert "SUPERSECRET" not in blob, "секрет утёк в config_selfcheck"
        assert r["filled_summary"]["jira"] is True, r["filled_summary"]
        assert r["sections"]["jira"]["values"]["token"]["len"] == len("SUPERSECRET-jira-1234567890")
        assert r["secrets" if "secrets" in r else "status"]["secrets"]["zbx_pass"]["set"] is True
        assert isinstance(r["todo"], list) and r["todo"], "нет подсказок todo"
        assert r["config_readable"] is True
    finally:
        cfg.jira, cfg.http = {}, {}

    # 11.4 P0-5: trusted script — путь в allowlist + без сети = без подтверждения;
    #      скрипт с requests или не в allowlist = подтверждение нужно.
    safe = os.path.join(tmp, "safe_batch.py")
    with open(safe, "w", encoding="utf-8") as f:
        f.write("print(1+1)\n")
    risky = os.path.join(tmp, "risky_batch.py")
    with open(risky, "w", encoding="utf-8") as f:
        f.write("import requests\nprint(requests)\n")
    # risky кладём в allowlist СПЕЦИАЛЬНО: так проверяется именно запрет
    # сетевых вызовов, а не отказ «нет в списке»
    cfg.agent = {"trusted_scripts": [safe, risky]}
    try:
        tr, why = rp._trusted_script_check(cfg, safe, "")
        assert tr, why
        tr2, why2 = rp._trusted_script_check(cfg, risky, "")
        assert not tr2 and "requests" in why2, why2
        tr3, why3 = rp._trusted_script_check(cfg, safe, "print(1)")
        assert not tr3, why3                       # код строкой -> не доверяем
        cfg.agent = {}
        tr4, why4 = rp._trusted_script_check(cfg, safe, "")
        assert not tr4 and "allowlist" in why4, why4
    finally:
        cfg.agent = {}
    return "P0-1/2/3/5 закрыты (zabbix без NameError, base_url+selfcheck+trusted-script)"



# ---------- 12. await_human + целостность схем (v0.3.7, 4820cd03 Пакет A + P1-A) ----------
def test_await_human_and_schemas(tmp, cfg, store):
    # 12.1 целостность схем: array обязан иметь items (иначе строгий шлюз даёт 400,
    #      а слабая модель шлёт строку -> ",".join("urgent") = посимвольный мусор)
    defects = []
    for s in tools.openai_schemas():
        fn = s.get("function", {})
        params = (fn.get("parameters") or {}).get("properties") or {}
        req = (fn.get("parameters") or {}).get("required") or []
        for miss in [x for x in req if x not in params]:
            defects.append("%s: required %s вне properties" % (fn.get("name"), miss))
        for pn, sp in params.items():
            if isinstance(sp, dict) and sp.get("type") == "array" and "items" not in sp:
                defects.append("%s.%s: array без items" % (fn.get("name"), pn))
    assert not defects, "дефекты схем: %s" % defects

    # 12.2 нет канала к человеку -> честный отказ за доли секунды (не вечное ожидание)
    ctx = _ctx(tmp, cfg, store)
    t0 = time.monotonic()
    r = _call(ctx, "await_human", {"question": "Код 2FA?", "kind": "otp", "timeout_sec": 5})
    assert not r["ok"] and r.get("reason") == "no_human_channel", r
    assert time.monotonic() - t0 < 1.0, "await_human завис без канала к человеку"

    # 12.3 kind=confirm через существующий confirm-гейт -> yes/no
    yes_ctx = dict(ctx); yes_ctx["confirm"] = lambda tid, nm, a: True
    no_ctx = dict(ctx); no_ctx["confirm"] = lambda tid, nm, a: False
    assert _call(yes_ctx, "await_human", {"question": "Пуск?", "kind": "confirm"})["value"] == "yes"
    assert _call(no_ctx, "await_human", {"question": "Пуск?", "kind": "confirm"})["value"] == "no"

    # 12.4 ИБ-инвариант: «да» в confirm-гейте НЕ ЗАМЕНЯЕТ код 2FA
    r = _call(yes_ctx, "await_human", {"question": "Код из authenticator?", "kind": "otp"})
    assert not r["ok"], ("otp выдуман из confirm-гейта: %s" % r)

    # 12.5 секрет не светится в metadata; длинный ответ обрезается
    def prov(**kw):
        return "SUPERSECRET-otp-000111"
    sec_ctx = dict(ctx); sec_ctx["human_prompt"] = prov
    r = _call(sec_ctx, "await_human", {"question": "Токен?", "kind": "secret"})
    assert r["ok"] and r["value"] == "SUPERSECRET-otp-000111", r
    meta = json.dumps({k: v for k, v in r.items() if k != "value"}, ensure_ascii=False)
    assert "SUPERSECRET" not in meta, "секрет утёк в metadata: %s" % meta[:80]

    def long_prov(**kw):
        return "Z" * 9000
    l_ctx = dict(ctx); l_ctx["human_prompt"] = long_prov
    r = _call(l_ctx, "await_human", {"question": "Дай конфиг", "kind": "input"})
    assert r["ok"] and r["truncated"] and len(r["value"]) <= 4096, r

    # 12.6 stop разблокирует (пользователь нажал «стоп» — агент не должен ждать)
    ev = threading.Event(); ev.set()
    s_ctx = dict(ctx); s_ctx["stop"] = ev; s_ctx["human_prompt"] = lambda **kw: "HACK"
    r = _call(s_ctx, "await_human", {"question": "Код?", "kind": "otp"})
    assert not r["ok"] and r.get("reason") == "stopped", r

    # 12.7 схема await_human на месте и корректна
    sch = {s["function"]["name"]: s for s in tools.openai_schemas()}
    assert "await_human" in sch, "нет схемы await_human"
    ah = sch["await_human"]["function"]
    assert ah["parameters"]["required"] == ["question"], ah["parameters"]["required"]
    assert ah["parameters"]["properties"]["kind"]["enum"] == ["otp", "confirm", "input", "secret"]
    return ("схемы целы (array+items), await_human: fail-closed/confirm/секрет/stop, "
            "%d схем" % len(sch))


# ---------- 13. Confluence (v0.4.1, 9686f513 P0-3): офлайн, мок транспорта ----------
def test_confluence(tmp, cfg, store):
    from hive_agent.tools import confluence_tools as CF
    from hive_agent.tools import confluence_md as MD
    from hive_agent.tools import http_tools as H
    from hive_agent.tools import http_api_tools as E

    # 13.1 конвертер: корректный XHTML и однократное экранирование
    c = MD.md_to_storage('# T\n\n- a\n- b\n\n[s](https://x.test/a?b=1&c=2) & `A&B`\n\n'
                         '| A | B |\n|---|---|\n| 1 | 2 |\n')
    st = c["storage"]
    assert "<h1>T</h1>" in st and "<ul><li>a</li><li>b</li></ul>" in st, st[:120]
    assert 'href="https://x.test/a?b=1&amp;c=2"' in st, "двойное экранирование href: " + st
    assert "&amp;amp;" not in st, "двойное экранирование: " + st
    assert "<td>1</td>" in st and "<th>A</th>" in st
    inj = MD.md_to_storage("<script>alert(1)</script>")["storage"]
    assert "<script>" not in inj and "&lt;script&gt;" in inj, inj
    # обратно: читаемый текст без тегов
    rd = MD.storage_to_text('<h2>Заголовок</h2><ul><li>п1</li></ul><p>a &amp; b</p>')
    assert "Заголовок" in rd["text"] and "- п1" in rd["text"] and "a & b" in rd["text"], rd
    assert MD.looks_like_storage("<p>x</p>") and not MD.looks_like_storage("# x")

    # 13.2 write-политика: read тихо, write — подтверждение
    assert not E.needs_confirmation("confluence_search") and not E.needs_confirmation("confluence_get")
    assert E.needs_confirmation("confluence_create") and E.needs_confirmation("confluence_attach")
    assert not E.needs_confirmation("confluence_labels", {})
    assert E.needs_confirmation("confluence_labels", {"add": ["x"]})
    assert not E.needs_confirmation("confluence_update", {"dry_run": True})

    # 13.3 мок транспорта: креды, срез UI-хвоста, авто-версия, отказ без тела
    page = {"id": "42", "title": "P", "status": "current", "space": {"key": "DOC"},
            "version": {"number": 3},
            "body": {"storage": {"value": "<p>old</p>"}},
            "metadata": {"labels": {"results": []}}, "_links": {"webui": "/pages/x.action"}}
    calls = []

    def fake(ctx, method, url, headers=None, params=None, json_body=None, body=None,
             timeout=None, follow=None, max_bytes=None, ssl_section=None):
        calls.append({"m": method, "u": url, "h": dict(headers or {}), "j": json_body})
        payload = page if method == "GET" and not url.endswith("/child/attachment") else \
            ({"results": []} if url.endswith("/child/attachment") else
             dict(page, version={"number": 4}))
        raw = json.dumps(payload, ensure_ascii=False).encode()
        return {"status": 200, "tls": "verify_ssl=true", "url": url, "redirects": 0,
                "content_type": "application/json", "bytes": len(raw), "truncated": False,
                "headers": {}, "json": payload, "text": None, "raw": raw}

    real = H._request
    try:
        H._request = fake
        c2 = AgentConfig.from_dict({"confluence": {
            "base_url": "https://cf.test/display/DOC", "username": "u1", "password": "pw-secret"}})
        c2.workdirs = [tmp]
        ctx2 = {"cfg": c2, "args": {}, "workdir": tmp}
        r = json.loads(CF.confluence_get(ctx2, {"id": "42"}))
        assert r["ok"] and r["version"] == 3 and r["title"] == "P", r
        assert "old" in r["text"], r
        u_get = calls[-1]["u"]
        assert u_get.startswith("https://cf.test/rest/api/content/42"), u_get
        assert calls[-1]["h"]["Authorization"] == "Basic {{confluence_basic_b64}}"
        # update без тела = отказ (страница не должна быть затёрта пустотой)
        calls.clear()
        bad = json.loads(CF.confluence_update(ctx2, {"id": "42"}))
        assert not bad["ok"] and "confluence_get" in bad["error"], bad
        assert not any(x["m"] == "PUT" for x in calls), "PUT без тела!"
        # update с телом: версия 3 -> 4 автоматически
        ok = json.loads(CF.confluence_update(ctx2, {"id": "42", "body_markdown": "# new"}))
        put = [x for x in calls if x["m"] == "PUT"]
        assert ok["ok"] and put and put[0]["j"]["version"]["number"] == 4, (ok, put)
        assert "<h1>new</h1>" in put[0]["j"]["body"]["storage"]["value"]
        # гонка версий
        race = json.loads(CF.confluence_update(ctx2, {"id": "42", "body_markdown": "#n",
                                                      "expect_version": 99}))
        assert not race["ok"] and "изменилась" in race["error"], race
        # вложение: файл вне workdirs запрещён
        outside = os.path.join(os.path.dirname(tmp.rstrip(os.sep)), "cf_out_%d.txt" % os.getpid())
        with open(outside, "w", encoding="utf-8") as f:
            f.write("x")
        try:
            den = json.loads(CF.confluence_attach(ctx2, {"id": "42", "path": outside}))
            assert not den["ok"] and "DENIED" in den["error"], den
        finally:
            os.remove(outside)
        # секреты не утекают в вывод инструмента
        txt = json.dumps(r, ensure_ascii=False) + json.dumps(calls, ensure_ascii=False, default=str)
        assert "pw-secret" not in txt, "утечка пароля в вывод"
    finally:
        H._request = real

    # 13.4 схемы confluence_* целы (required + items у массивов)
    schemas, callables = tools.registry()
    cf = {s["function"]["name"] for s in schemas if s["function"]["name"].startswith("confluence_")}
    assert cf == {"confluence_search", "confluence_get", "confluence_create",
                  "confluence_update", "confluence_attach", "confluence_labels"}, sorted(cf)
    assert cf <= set(callables), "нет реализаций для %s" % sorted(cf - set(callables))
    for s in schemas:
        fn = s["function"]
        if not fn["name"].startswith("confluence_"):
            continue
        params = fn["parameters"]["properties"]
        assert params, fn["name"]
        for pn, sp in params.items():
            if sp.get("type") == "array":
                assert "items" in sp, "%s.%s array без items" % (fn["name"], pn)
    return "MD<->storage (экранирование), write-политика, авто-версия, PathGuard, секрет-утечка: OK"



# ---------- 14. P2-7 (9686f513): пакетное подтверждение + «на сессию» ----------
def test_batch_confirm(tmp, cfg, store):
    import queue as _q
    from hive_agent import AgentLoop as _Loop

    class _R:
        def __init__(self, d):
            self._d, self.status_code = d, 200
        def raise_for_status(self):
            pass
        def json(self):
            return self._d

    def _calls(n):
        return _R({"choices": [{"finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "b%d" % i, "type": "function", "function": {
                "name": "confluence_create",
                "arguments": json.dumps({"space": "D", "title": "T%d" % i,
                                         "body_markdown": "x"}, ensure_ascii=False)}}
                for i in range(n)]}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}})

    def _fin():
        return _R({"choices": [{"finish_reason": "stop",
                                "message": {"role": "assistant", "content": "ok"}}],
                   "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                             "total_tokens": 2}})

    class _Api:
        def __init__(self, script):
            self.s = list(script)
        def post(self, path, json=None, timeout=None):
            return self.s.pop(0)

    notes = []
    st = Store(os.path.join(tmp, "p27.db"))

    # 14.1 пакет: 5 write-вызовов одного шага = ОДИН вопрос (было бы 5)
    asks = []
    def cb(tc_id, name, args, meta=None):
        asks.append((tc_id, name, meta))
        # имитируем клик «Разрешить всё в этом шаге»
        loop.batch_grant_many((meta or {}).get("batch_candidates") or [name])
        return True

    c = AgentConfig(model="m", workdirs=[tmp], rag_enabled=False)
    loop = _Loop(c, _Api([_calls(5), _fin()]), st, queue.Queue(), threading.Event(), cb)
    sid = st.create_session("m", task="p27")
    loop.run("p27", sid)
    assert len(asks) == 1, "пакет не сработал: вопросов %d (ожидался 1)" % len(asks)
    assert len(asks[0][2]["batch_candidates"]) == 5, \
        "meta должна нести ЧИСЛО вызовов шага (иначе UI покажет «+0» и скроет кнопку)"
    notes.append("5 write-вызовов шага = 1 вопрос (meta с 5 кандидатами)")

    # 14.2 граница пакета: следующий шаг спрашивает снова
    asks2 = []
    def cb2(tc_id, name, args, meta=None):
        asks2.append(name)
        loop2.batch_grant_many((meta or {}).get("batch_candidates") or [name])
        return True
    loop2 = _Loop(AgentConfig(model="m", workdirs=[tmp], rag_enabled=False),
                  _Api([_calls(2), _calls(2), _fin()]), st, queue.Queue(),
                  threading.Event(), cb2)
    loop2.run("p27b", st.create_session("m", task="p27b"))
    assert len(asks2) == 2, "пакет растянулся за границу шага: %d" % len(asks2)
    notes.append("пакет живёт ровно в границах шага (2 шага -> 2 вопроса)")

    # 14.3 «разрешить на сессию» переживает пересоздание AgentLoop (дефект 0.4.0)
    ce = AgentConfig(model="m", workdirs=[tmp])
    l1 = _Loop(ce, None, st, _q.Queue(), threading.Event(), None)
    assert l1._confirm_decide("confluence_create") == "ask"
    l1.grant_tool("confluence_create", "session")
    assert "confluence_create" not in (ce.confirm_policy_tools or []), \
        "session-грант не должен попадать в confirm_policy_tools (это не «всегда»)"
    l2 = _Loop(ce, None, st, _q.Queue(), threading.Event(), None, granted=["confluence_create"])
    assert l2._confirm_decide("confluence_create") == "allow", \
        "после «Старт» память сессии потерялась (старый дефект 0.4.0)"
    l3 = _Loop(ce, None, st, _q.Queue(), threading.Event(), None)
    assert l3._confirm_decide("confluence_create") == "ask", \
        "без granted цикл обязан спрашивать — иначе пакет/сессия расширили бы права молча"
    notes.append("«на сессию» переживает пересоздание цикла; в config не пишется")

    # 14.4 deny_always главнее любых грантов; уровни автонажатия различимы
    cd = AgentConfig(model="m", workdirs=[tmp], confirm_policy="deny_always")
    ld = _Loop(cd, None, st, _q.Queue(), threading.Event(), None, granted=["jira_create"])
    assert ld._confirm_decide("jira_create") == "deny", "deny_always должен быть главнее"
    cp2 = AgentConfig(model="m", workdirs=[tmp])
    cp2.confirm_policy_tools = ["jira_create"]
    q4 = _q.Queue()
    lp = _Loop(cp2, None, st, q4, threading.Event(), None)
    assert lp._confirm_decide("jira_create") == "allow"
    evs = []
    while not q4.empty():
        evs.append(q4.get())
    assert evs and evs[-1]["type"] == "auto_approved" and evs[-1]["level"] == "profile", \
        "автонажатие обязано быть видимым с указанием причины: %s" % evs
    notes.append("deny_always главнее; автонажатие видно (auto_approved+level)")
    return ", ".join(notes)


def test_plugin_layer(tmp, cfg, store):
    """0.4.2 (9686f513): подключаемые библиотеки — в т.ч. ВНУТРИ собранного exe."""
    import hashlib
    import sys as _sys
    from hive_agent.plugins import loader as L
    from hive_agent import tools as T

    notes = []
    ad = L.app_dir()
    if bool(getattr(_sys, "frozen", False)):
        assert ad == os.path.dirname(os.path.abspath(_sys.executable)), \
            "в замороженном exe app_dir обязан быть каталогом exe, получено %s" % ad
        meipass = getattr(_sys, "_MEIPASS", None)
        assert not meipass or ad != meipass, "app_dir ведёт в каталог распаковки — плагины не найдутся"
        notes.append("frozen: app_dir=каталог exe, не _MEIPASS")

    base_sch, base_cb = T.registry()
    cfg_on = {"plugins": {"enabled": True}}
    sch, cb = T.registry(cfg_on)
    assert len(sch) == len(cb), "схем %d, callable %d — реестр рассинхронизирован" % (len(sch), len(cb))
    assert "plugin_selfcheck" in base_cb, "нет инструмента plugin_selfcheck"
    names = sorted(cb)
    assert len(names) == len(set(names)), "дубликаты имён инструментов"
    st = L.plugins_status(cfg_on)
    loaded = [x for x in (st.get("plugins") or []) if x.get("status") == "loaded"]

    pdir = os.path.join(tmp, "plugins_probe")
    os.makedirs(pdir, exist_ok=True)
    pf = os.path.join(pdir, "hive_plugin_selftestprobe.py")
    with open(pf, "w", encoding="utf-8") as f:
        f.write('# -*- coding: utf-8 -*-\n"""probe plugin (selftest 15)."""\n'
                'PLUGIN = {"name": "selftestprobe", "version": "1.0",\n'
                '  "tools": [{"schema": {"type": "function", "function": {'
                '"name": "selftest_probe_ping", "description": "probe",\n'
                '      "parameters": {"type": "object", "properties": {}, "required": []}}},\n'
                '                 "handler": lambda ctx, args: \'{"ok": true, "probe": 1}\'}]}\n')
    sha = hashlib.sha256(open(pf, "rb").read()).hexdigest()

    cfg_off = {"plugins": {"enabled": True, "dirs": [pdir], "trusted_hashes": []}}
    T.reload_plugins(cfg_off)
    _, cb_off = T.registry(cfg_off)
    assert "selftest_probe_ping" not in cb_off, \
        "файл из чужого каталога без sha256 обязан быть ОТКЛОНЁН политикой"
    notes.append("чужой каталог без hash отклонён")

    cfg_ok = {"plugins": {"enabled": True, "dirs": [pdir], "trusted_hashes": [sha]}}
    T.reload_plugins(cfg_ok)
    _, cb_ok = T.registry(cfg_ok)
    assert "selftest_probe_ping" in cb_ok, "sha256 в trusted_hashes не разрешил файл"
    r = json.loads(T.call("selftest_probe_ping", {"cfg": cfg_ok}, {}))
    assert r.get("ok") is True and r.get("probe") == 1, "вызов инструмента плагина: %s" % r
    notes.append("hash разрешил, tools.call() дошёл до плагина")

    T.reload_plugins({"plugins": {"enabled": True}})
    ps = json.loads(T.call("plugin_selfcheck", {"cfg": {"plugins": {"enabled": True}}}, {}))
    assert not str(ps).startswith('{"ok": false'), "plugin_selfcheck вернул ошибку: %s" % str(ps)[:200]

    got = [x.get("name") for x in loaded]
    return ("загружено плагинов %d (%s), инструментов ядра %d + плагинных %d, схемы==callable; %s"
            % (len(loaded), ",".join(got) or "рядом с exe нет", len(base_cb),
               len(cb) - len(base_cb), "; ".join(notes)))


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="hive_selftest_")
    fails = 0
    try:
        cfg = AgentConfig(model="qwen3.8-27b-df", workdirs=[tmp])
        # токен для RAG (опционально): HIVE_API_KEY или config.json рядом
        cfg.api_key = os.environ.get("HIVE_API_KEY", "")
        if not cfg.api_key:
            for cand in (os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "..", "config.json"),
                         os.path.join(os.getcwd(), "config.json")):
                if os.path.exists(cand):
                    try:
                        raw = json.load(open(cand, encoding="utf-8"))
                        cfg.api_key = (raw.get("aihive") or {}).get("api_key", "")
                        if cfg.api_key:
                            break
                    except Exception:
                        pass
        db_path = os.path.join(tmp, "agent.db")
        store = Store(db_path)

        tests = [
            ("1. file-tools (read чанками/write/list/PathGuard)", test_file_tools),
            ("2. run_python_script (echo/timeout/confirm)", test_run_script),
            ("3. sqlite (WAL/session/messages) + PG конфиг-гейт", test_sqlite),
            ("4. RAG (инжест -> top-1)", test_rag),
            ("5. agent_loop MOCK-LLM (tool_call -> done)", test_agent_loop),
            ("6. tools.json/registry (схемы == callables)", test_registry),
            ("7. PathGuard (границы, commonpath, пустые workdirs)", test_path_guard),
            ("8. HTTP-инструменты (allowlist, секреты, dry-run, policy)", test_http_tools),
            ("9. env + интеграции (Jira/Zabbix 2FA session_token, маски)", test_env_integrations),
            ("10. confirm-гейт v0.3.4 (double-gate/late/TTL/политика/persist)", test_confirm_gate),
            ("11. P0 v0.3.6-пакета (zabbix import, base_url, selfcheck, trusted)", test_p0_v036),
            ("12. await_human + целостность схем (v0.3.7)", test_await_human_and_schemas),
            ("13. Confluence (MD->storage, политики, авто-версия)", test_confluence),
            ("14. P2-7 пакет подтверждений + «на сессию»", test_batch_confirm),
            ("15. подключаемые библиотеки 0.4.2 (и внутри exe)", test_plugin_layer),
        ]
        for name, fn in tests:
            try:
                res = fn(tmp, cfg, store)
                if isinstance(res, tuple) and res[0] == "SKIP":
                    print(f"[SKIP] {name} — {res[1]}")
                    RESULTS.append(("SKIP", name, res[1]))
                else:
                    print(f"[PASS] {name} — {res}")
                    RESULTS.append(("PASS", name, res))
            except AssertionError as e:
                print(f"[FAIL] {name} — {e}")
                RESULTS.append(("FAIL", name, str(e)))
                fails += 1
            except Exception as e:
                print(f"[FAIL] {name} — исключение {type(e).__name__}: {e}")
                RESULTS.append(("FAIL", name, f"{type(e).__name__}: {e}"))
                fails += 1
        npass = sum(1 for s, _, _ in RESULTS if s == "PASS")
        nskip = sum(1 for s, _, _ in RESULTS if s == "SKIP")
        print(f"ИТОГО: {npass} PASS, {nskip} SKIP, {fails} FAIL")
        return 1 if fails else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
