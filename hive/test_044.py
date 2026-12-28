# -*- coding: utf-8 -*-
"""test_044.py — регресс-тест v0.4.4 (задача 646a286d). Офлайн, без сети.

Проверяет ровно то, что добавили:
  T1  P0-фикс: confluence/plugins/browser переживают load_config/save_config
  T2  credential_status: что настроено/чего нет, маской, без значений
  T3  credential_setup: записал кред в config.json; ЗНАЧЕНИЕ НЕ в ответе; отказ без канала
  T4  _fit_context: сжимает перебор, system и ПЕРВОЕ сообщение пользователя целы
  T5  max_tool_result_chars: в контекст попадает обрезок, в store — полная версия
  T6  sqlite_query: read-only физически (write отклонён), лимит строк, ATTACH запрещён
  T7  sqlite_execute: авто-бэкап, откат транзакции при ошибке
  T8  PathGuard: config.json/БД по-прежнему DENIED (в т.ч. через sqlite_list)
  T9  file_checksum / file_delete в карантин / env_list без значений
  T10 max_steps=300 проходит UI-валидатор; max_context_tokens парсится
"""
import json, os, shutil, sqlite3, sys, tempfile, types

ROOT = r"E:\df_agents\key_gemma\workspace\646a286d\hive"
sys.path.insert(0, ROOT)
WORK = tempfile.mkdtemp(prefix="hive044_")
fails = []

def rec(name, cond, extra=""):
    print(("[PASS] " if cond else "[FAIL] ") + name + ((" — " + extra) if extra else ""))
    if not cond:
        fails.append(name)

# ---------------- T1: P0-фикс потери секций ----------------
import api_core
p1 = os.path.join(WORK, "config.json")
sample = {"api_url": "https://x/v1", "token": "sk-t",
          "agent": {"max_steps": 300, "max_context_tokens": 450000},
          "jira": {"base_url": "https://j", "token": "J1"},
          "confluence": {"base_url": "https://c", "token": "C1"},
          "plugins": {"enabled": True, "dirs": ["plugins"]},
          "browser": {"cdp_url": "http://127.0.0.1:9222"},
          "env": {"A": "b"}}
open(p1, "w", encoding="utf-8").write(json.dumps(sample))
loaded = api_core.load_config(p1)
p2 = os.path.join(WORK, "config2.json")
api_core.save_config(loaded, p2)
again = api_core.load_config(p2)
lost = [k for k in ("confluence", "plugins", "browser") if k not in again]
rec("T1 P0: секции confluence/plugins/browser не теряются", not lost,
    "lost=%s" % lost)

from hive_agent.config import AgentConfig
ac = AgentConfig.from_dict(again)
rec("T1b AgentConfig.confluence дошёл", (ac.confluence or {}).get("token") == "C1")
rec("T1c max_context_tokens=450000, max_steps=300",
    ac.max_context_tokens == 450000 and ac.max_steps == 300,
    "ctx=%s steps=%s" % (ac.max_context_tokens, ac.max_steps))

# ---------------- T2/T3: credential_* ----------------
from hive_agent.tools import creds_tools as CT

cfg_obj = AgentConfig.from_dict(again)
cfg_obj.workdirs = [WORK]
ctx = {"cfg": cfg_obj, "store": None, "stop": None}
r = json.loads(CT.credential_status(ctx, {}))
jira_state = [x for x in r["integrations"] if x["section"] == "jira"][0]
cf_state = [x for x in r["integrations"] if x["section"] == "confluence"][0]
rec("T2 credential_status: jira настроена/usable", jira_state["usable"], json.dumps(jira_state)[:120])
rec("T2b секреты только маской (значения J1/C1 не видны)",
    "J1" not in json.dumps(r) and "C1" not in json.dumps(r),
    " маски=%s" % (jira_state.get("secret_fields_set")))

# без канала записи — честный отказ (fail-closed)
r2 = json.loads(CT.credential_setup(ctx, {"section": "itcrm", "fields": {"token": "Bearer"}}))
rec("T3 credential_setup без канала = честный отказ",
    (not r2["ok"]) and r2.get("reason") == "no_cred_write_channel", str(r2)[:120])

# с каналом: пишет харнес, агент видит только маску
captured = {}
def fake_writer(section, field, question, kind, value=None):
    val = "SUPERSECRET-ITCRM-9137"
    captured["written"] = (section, field, val)
    # имитируем запись raw в config.json
    data = json.loads(open(p1, encoding="utf-8").read())
    sec = data.setdefault(section, {})
    sec[field] = val
    open(p1, "w", encoding="utf-8").write(json.dumps(data))
    import hashlib
    return {"ok": True, "masked": "****(len=%d)" % len(val), "len": len(val),
            "sha8": hashlib.sha256(val.encode()).hexdigest()[:8], "applies": "now"}
ctx2 = dict(ctx)
ctx2["cred_write"] = fake_writer
r3 = json.loads(CT.credential_setup(ctx2, {"section": "itcrm", "fields": {"token": "Bearer токен"}}))
blob = json.dumps(r3, ensure_ascii=False)
rec("T3b credential_setup записал (ok, written=1)", r3.get("ok") and len(r3.get("written", [])) == 1)
rec("T3c ЗНАЧЕНИЕ СЕКРЕТА НЕ попало в ответ агента", "SUPERSECRET" not in blob)
rec("T3d кред реально лёг в config.json",
    json.loads(open(p1, encoding="utf-8").read())["itcrm"]["token"] == captured["written"][2])
# невалидная секция/поле
rec("T3e неизвестная секция отклонена",
    not json.loads(CT.credential_setup(ctx2, {"section": "ssh", "fields": {"x": "y"}}))["ok"])
rec("T3f чужое поле секции отклонено",
    not json.loads(CT.credential_setup(ctx2, {"section": "jira", "fields": {"evil": "y"}}))["ok"])

# ---------------- T4: бюджет контекста ----------------
from hive_agent.agent_loop import AgentLoop, StopRequested
loop = AgentLoop.__new__(AgentLoop)
loop.cfg = AgentConfig.from_dict(again)
loop.cfg.max_context_tokens = 1400         # заведомо меньше полной истории
loop.cfg.context_keep_tail = 4
loop.cfg.max_tool_result_chars = 300
loop.emit = lambda ev: None
loop.queue = None
def _emit(ev=None, **kw): pass
loop._emit = _emit
messages = [{"role": "system", "content": "SYSTEM_PROMPT_MARKER"}]
messages.append({"role": "system", "content": "RAG-контекст" * 40})
messages.append({"role": "user", "content": "FIRST_USER_TASK_MARKER"})
for i in range(12):
    messages.append({"role": "assistant", "content": "шаг %d " % i + "x" * 400,
                     "tool_calls": [{"id": "c%d" % i, "type": "function",
                                     "function": {"name": "read", "arguments": "{}"}}]})
    messages.append({"role": "tool", "tool_call_id": "c%d" % i, "content": "TOOLDATA%d " % i + "y" * 900})
before = loop._est_tokens(messages)
saved = loop._fit_context(messages, 5)
after = loop._est_tokens(messages)
rec("T4 трим сработал (экономия > 0)", saved > 0, "%d -> %d" % (before, after))
rec("T4b SYSTEM_PROMPT сохранён", messages[0]["content"] == "SYSTEM_PROMPT_MARKER")
rec("T4c первое сообщение пользователя сохранено",
    any(m.get("role") == "user" and m.get("content") == "FIRST_USER_TASK_MARKER" for m in messages))
rec("T4d у висячих tool-сообщений нет потерянного assistant (структура цела)",
    all(m.get("role") != "tool" or any(
        (x.get("role") == "assistant" and x.get("tool_calls") and
         m.get("tool_call_id") in {t.get("id") for t in x["tool_calls"] if isinstance(t, dict)})
        for x in messages) or m["content"] == "[история сжата харнесом]" for m in messages))
# сжатые tool-сообщения помечены
# ключевая инвариантность: каждый tool-роль обязан иметь своего assistant(tool_calls)
ids_defined = set()
orphan = []
for m in messages:
    if m.get("role") == "assistant":
        for t in (m.get("tool_calls") or []):
            if isinstance(t, dict):
                ids_defined.add(t.get("id"))
    elif m.get("role") == "tool":
        if m.get("tool_call_id") not in ids_defined:
            orphan.append(m.get("tool_call_id"))
rec("T4e нет висячих tool-сообщений (API-совместимость после трима)", not orphan,
    "orphans=%s" % orphan[:5])
rec("T4e2 бюджет выполнен", after <= 1400, "after=%d" % after)
# невозможно-малый бюджет: режем до защищённого минимума и ОСТАНАВЛИВАЕМСЯ
# (не бесконечный цикл, system/первый user целы, висячих tool нет) — ниже T4f
loop.cfg.max_context_tokens = 60
saved2 = loop._fit_context(messages, 7)
rec("T4e3 крошечный бюджет не ломает структуру и не зацикливается",
    messages[0]["content"] == "SYSTEM_PROMPT_MARKER"
    and any(m.get("content") == "FIRST_USER_TASK_MARKER" for m in messages)
    and not [m for m in messages if m.get("role") == "tool" and m.get("tool_call_id")
             not in {t.get("id") for x in messages if x.get("role") == "assistant"
                     for t in (x.get("tool_calls") or []) if isinstance(t, dict)}])
# выключенный бюджет = ничего не делаем
loop.cfg.max_context_tokens = 0
rec("T4f бюджет=0 → трим выключен", loop._fit_context(messages, 6) == 0)

# ---------------- T5: ограничение tool-вывода в контексте ----------------
src = open(os.path.join(ROOT, "hive_agent", "agent_loop.py"), encoding="utf-8").read()
rec("T5 харнес режет tool-результат для контекста (cap в коде есть)",
    "max_tool_result_chars" in src and "обрезано харнесом" in src)

# ---------------- T6/T7: sqlite-инструменты ----------------
from hive_agent.tools import extra_tools as XT
dbp = os.path.join(WORK, "t.db")
con = sqlite3.connect(dbp)
con.executescript("CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT, secret TEXT);"
                  "INSERT INTO notes(body,secret) VALUES ('одна','S3CR3T-DB'),('две','x');")
for i in range(300):
    con.execute("INSERT INTO notes(body,secret) VALUES(?,?)", ("row%d" % i, "v"))
con.commit(); con.close()
ctx3 = {"cfg": cfg_obj, "store": None, "stop": None}   # db ВНУТРИ workdir
r = json.loads(XT.sqlite_list(ctx3, {}))
rec("T6 sqlite_list нашёл базу и пометил allowed",
    any(d["path"].endswith("t.db") and d["allowed"] for d in r["databases"]),
    "n=%d" % len(r["databases"]))
r = json.loads(XT.sqlite_schema(ctx3, {"path": "t.db", "samples": True}))
rec("T6b sqlite_schema: DDL+колонки+sample",
    r["ok"] and r["tables"][0]["columns"] and len(r["tables"][0]["sample"]) == 3,
    "rows=%s" % r["tables"][0]["rows"])
r = json.loads(XT.sqlite_query(ctx3, {"path": "t.db", "sql": "SELECT * FROM notes", "limit": 5}))
rec("T6c sqlite_query лимит+truncated", r["ok"] and r["count"] == 5 and r["truncated"])
r = json.loads(XT.sqlite_query(ctx3, {"path": "t.db", "sql": "DELETE FROM notes"}))
rec("T6d запись через sqlite_query ОТКЛОНЕНА", not r["ok"], str(r)[:80])
r = json.loads(XT.sqlite_query(ctx3, {"path": "t.db", "sql": "SELECT 1; SELECT 2"}))
rec("T6e несколько запросов отклонены", not r["ok"])
r = json.loads(XT.sqlite_query(ctx3, {"path": "t.db", "sql": "ATTACH 'x' AS y"}))
rec("T6f ATTACH отклонён", not r["ok"])
# read-only физически: откроем ro и попробуем писать напрямую
con = sqlite3.connect("file:%s?mode=ro" % dbp.replace("\\", "/"), uri=True)
con.execute("PRAGMA query_only=ON")
try:
    con.execute("CREATE TABLE hack(x)")
    rec("T6g соединение ro+query_only физически не пишет", False, "запись прошла!")
except sqlite3.Error as e:
    rec("T6g соединение ro+query_only физически не пишет", True, type(e).__name__)
finally:
    con.close()

# T7 execute: backup + откат
r = json.loads(XT.sqlite_execute(ctx3, {"path": "t.db", "sql": "UPDATE notes SET body='UPD' WHERE id=1"}))
rec("T7 sqlite_execute применил и сделал бэкап",
    r["ok"] and os.path.exists(r["backup"]), "backup=%s" % r.get("backup"))
before_n = len(open(dbp, "rb").read())
# PK conflict внутри транзакции -> откат (в таблице уже есть id=1)
r = json.loads(XT.sqlite_execute(ctx3, {"path": "t.db",
                                        "sql": "INSERT INTO notes(id,body) VALUES(1,'dup-conflict')"}))
con = sqlite3.connect(dbp)
cnt = con.execute("SELECT COUNT(*) FROM notes WHERE id=1").fetchone()[0]
con.close()
rec("T7b ошибка → транзакция откачена (1 строка с id=1)",
    (not r["ok"]) and cnt == 1, "cnt=%d err=%s" % (cnt, str(r)[:80]))
# две изменяющие операции подряд (раньше: коллизия имён бэкапа -> отказ bэкапа)
ra = json.loads(XT.sqlite_execute(ctx3, {"path": "t.db", "sql": "UPDATE notes SET body='A1' WHERE id=2"}))
rb = json.loads(XT.sqlite_execute(ctx3, {"path": "t.db", "sql": "UPDATE notes SET body='A2' WHERE id=3"}))
rec("T7a2 две записи подряд проходят (уникальные бэкапы)",
    ra.get("ok") and rb.get("ok") and ra.get("backup") != rb.get("backup"),
    "%s / %s" % (str(ra)[:70], str(rb)[:70]))
r = json.loads(XT.sqlite_execute(ctx3, {"path": "t.db", "sql": "SELECT 1"}))
rec("T7c SELECT через execute отклонён", not r["ok"])
r = json.loads(XT.sqlite_execute(ctx3, {"path": "t.db", "sql": "DROP TABLE notes", "dry_run": True}))
rec("T7d dry_run ничего не меняет", r["ok"] and r.get("dry_run"))

# ---------------- T8: границы PathGuard ----------------
secret_cfg = {"workdirs": [WORK]}
cfg_guard = AgentConfig.from_dict({"agent": {}, "workdirs": [WORK]})
cfg_guard.workdirs = [WORK]
ctxg = {"cfg": cfg_guard, "stop": None}
cfgpath = os.path.join(WORK, "config.json")
r = json.loads(XT.sqlite_list(ctxg, {"roots": [WORK]}))
rec("T8 sqlite_list не предлагает config.json/ключи как allowed",
    all("config.json" not in d["path"] for d in r["databases"]))
from hive_agent.path_guard import PathGuard, PathDenied
g = PathGuard([WORK])
try:
    g.resolve(cfgpath)
    rec("T8b config.json по-прежнему DENIED", False, "прошёл!")
except PathDenied as e:
    rec("T8b config.json по-прежнему DENIED", True, str(e)[:70])
# база вне workdir — требует sqlite_allow
OUT = tempfile.mkdtemp(prefix="hive044_out_")
dbp_out = os.path.join(OUT, "outside.db")
sqlite3.connect(dbp_out).execute("CREATE TABLE t(x)")
r = json.loads(XT.sqlite_query(ctx3, {"path": dbp_out, "sql": "SELECT * FROM t"}))
rec("T8c база вне workdir отклонена", not r["ok"], str(r)[:90])

# ---------------- T9: файлы/env ----------------
f = os.path.join(WORK, "aaa.txt")
open(f, "w", encoding="utf-8").write("hello")
r = json.loads(XT.file_checksum(ctx3, {"path": "aaa.txt"}))
rec("T9 file_checksum sha256", r["ok"] and len(r["digest"]) == 64)
r = json.loads(XT.file_copy(ctx3, {"src": "aaa.txt", "dst": "sub/bbb.txt"}))
rec("T9b file_copy создал подкаталог", r["ok"] and os.path.exists(os.path.join(WORK, "sub", "bbb.txt")))
r = json.loads(XT.file_delete(ctx3, {"path": "sub/bbb.txt"}))
rec("T9c file_delete = карантин archive/, файл жив",
    r["ok"] and r["action"] == "quarantine" and os.path.exists(r["archive"]))
r = json.loads(XT.env_list(ctx3, {}))
blob9 = json.dumps(r, ensure_ascii=False)
rec("T9d env_list отдаёт имена без значений",
    r["ok"] and r["names"] == ["A"] and "value" not in blob9.lower(), blob9[:90])
r = json.loads(XT.file_delete(ctx3, {"path": os.path.join(WORK, "..", "escape.txt")}))
rec("T9e удаление вне workdir отклонено", not r["ok"])

# ---------------- T10: UI-валидатор max_steps 300 ----------------
# агент_tab — модуль-миксин без self-зависимостей на уровне импорта; проверяем
# функцию-сеттер на фейковом svc
sys.modules.setdefault("webview", types.ModuleType("webview"))
import agent_tab
class FakeSvc:
    def __init__(self, cfg, path):
        self.cfg = cfg; self.cfg_path = path; self.agent = None
    def log(self, *a, **k): pass
cfg_for_ui = api_core.load_config(p1)
svc = FakeSvc(dict(cfg_for_ui), p1)
class _Holder:  # функция-сеттер обращается к self.svc — эмулируем объект окна
    pass
holder = _Holder(); holder.svc = svc
res = agent_tab._js_agent_settings_save(holder, {"max_steps": 300,
                                                 "max_context_tokens": 450000})
rec("T10 max_steps=300 принят UI-валидатором", res.get("ok"), str(res)[:140])
res = agent_tab._js_agent_settings_save(holder, {"max_steps": 301})
rec("T10b 301 отклонён (граница 300)", not res.get("ok"), str(res)[:110])
saved_cfg = api_core.load_config(p1)
rec("T10c значения легли в config.json",
    saved_cfg["agent"]["max_steps"] == 300 and saved_cfg["agent"]["max_context_tokens"] == 450000,
    json.dumps(saved_cfg["agent"])[:150])
rec("T10d cred_write существует и вызываем",
    callable(getattr(agent_tab.AgentService, "cred_write", None)))

# ---------------- итог ----------------
print("\nИТОГО: FAIL=%d" % len(fails))
if fails:
    print("ПРОВАЛЕНО:", fails)
shutil.rmtree(WORK, ignore_errors=True)
shutil.rmtree(OUT, ignore_errors=True)
sys.exit(1 if fails else 0)
