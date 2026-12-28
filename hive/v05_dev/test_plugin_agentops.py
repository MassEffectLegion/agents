"""Тест плагина hive_plugin_agentops (199251a8 п.4) БЕЗ сети: LLM подменён стабом.
Проверяет контракт PLUGIN, самодостаточность stdlib, работу 4 инструментов на реальной схеме v2,
гейт сна, обход уже проанализированных файлов (dedup), атомарный claim подзадач.
Запуск: python test_plugin_agentops.py"""
import importlib.util, json, os, shutil, sqlite3, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC1 = r"E:\df_agents\key_gemma\release\beechat_v0.4.4\beechat_agent\schema.sql"
SRC2 = os.path.join(HERE, "schema_v2.sql")

spec = importlib.util.spec_from_file_location("kg_agentops", os.path.join(HERE, "hive_plugin_agentops.py"))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

ok = fail = 0
def check(name, cond, extra=""):
    global ok, fail
    if cond: ok += 1; print(f"  PASS {name}")
    else: fail += 1; print(f"  FAIL {name} {extra}")

print("[1] контракт плагина (как требует plugins/loader.py)")
P = mod.PLUGIN
check("PLUGIN name/version/description", bool(P.get("name") and P.get("version") and P.get("description")))
check("requires список (stdlib -> пусто)", P.get("requires") == [], str(P.get("requires")))
check("4 инструмента", len(P["tools"]) == 4, str(len(P["tools"])))
for t in P["tools"]:
    fn = t["schema"]["function"]
    check(f"схема {fn['name']}: name/desc/params", bool(fn["name"] and fn["description"]
          and fn["parameters"]["type"] == "object"), json.dumps(fn)[:120])
    check(f"handler {fn['name']} вызываемый", callable(t["handler"]))
    check(f"required для {fn['name']} существуют в properties",
          all(r in fn["parameters"]["properties"] for r in fn["parameters"]["required"]),
          str(fn["parameters"]["required"]))
check("selfcheck хук есть", callable(getattr(mod, "selfcheck", None)))

# ---- окружение: БД v1->v2 + файлы логов
tmp = tempfile.mkdtemp(prefix="kg_plg_")
db = os.path.join(tmp, "agent.db")
con = sqlite3.connect(db)
con.executescript(open(SRC1, encoding="utf-8").read())
con.executescript(open(SRC2, encoding="utf-8").read())
con.commit(); con.close()
logdir = os.path.join(tmp, "logs"); os.makedirs(logdir)
open(os.path.join(logdir, "app1.log"), "w", encoding="utf-8").write(
    "2026-12-19T10:00:01 INFO start\n2026-12-19T10:00:05 ERROR TLS verify failed rc=20\n"
    "2026-12-19T10:00:09 WARN retry\n2026-12-19T10:00:12 ERROR TLS verify failed rc=20\n")
open(os.path.join(logdir, "app2.log"), "w", encoding="utf-8").write(
    "2026-12-19T11:00:01 INFO ok\n2026-12-19T11:02:01 ERROR disk full /var\n")
open(os.path.join(logdir, "notes.md"), "w", encoding="utf-8").write("# заметка\nчто-то важное\n")

ctx = {"store": type("S", (), {"path": db})(), "cfg": type("C", (), {
    "api_url": "http://127.0.0.1:9/v1", "token": "t", "chat_model": "stub", "workdirs": [tmp]})(),
    "workdir": tmp, "session_id": "s1", "guard": None}

calls = []
def stub_llm(c, system, user, max_tokens=1200, timeout=120):
    calls.append((system[:30], user[:200]))
    return ("ВЫВОД: ошибка TLS rc=20 повторяется 2 раза; причина — отсутствует корень CA.\n"
            "ПРОВЕРИТЬ: ca-bundle.pem"), None
mod._llm_call = stub_llm

print("[2] sleep_watch")
r = json.loads(mod.tool_sleep_watch(ctx, {"command": "--status"}))
check("status ok", r["ok"] and r["action"] == "status", json.dumps(r)[:150])
check("open_tasks посчитан (0)", r.get("open_tasks") == 0, str(r.get("open_tasks")))
r = json.loads(mod.tool_sleep_watch(ctx, {"command": "--sleep 30", "reason": "нет задач"}))
check("sleep allowed when empty", r["ok"] and r["wake_at"], json.dumps(r)[:150])
check("wake_at действительно записан", json.loads(mod.tool_sleep_watch(ctx, {"command": "--status"}))
      ["sleep"]["wake_at"] is not None, "bind-баг не починен!")
# добавляем открытую работу -> сон запрещён
con = sqlite3.connect(db)
con.execute("INSERT INTO task_queue(title,prompt,level,status) VALUES('t','p','basic','wait')")
con.commit(); con.close()
r = json.loads(mod.tool_sleep_watch(ctx, {"command": "--sleep 30"}))
check("sleep REFUSED while open work", r["ok"] is False and "open_tasks" in r, json.dumps(r)[:150])
r = json.loads(mod.tool_sleep_watch(ctx, {"command": "--wake"}))
check("wake ok", r["ok"] is True)

print("[3] log_chunk_analyzer")
outd = os.path.join(tmp, "out1")
r = json.loads(mod.tool_log_chunk_analyzer(ctx, {"dir": logdir, "out": outd,
                                                 "ext": [".log"], "focus": "ошибки TLS"}))
check("отчёт создан", r["ok"] and os.path.isfile(r["report"]), json.dumps(r)[:200])
check("проанализировано 2 файла", r["analyzed"] == 2, str(r))
check("final_report содержит вывод модели", "TLS" in open(r["report"], encoding="utf-8").read())
check("LLM вызван ровно 2 раза", len(calls) == 2, str(len(calls)))
check("prompt содержит focus", any("ошибки TLS" in u for _, u in calls), "focus не попал в промпт")
r2 = json.loads(mod.tool_log_chunk_analyzer(ctx, {"dir": logdir, "out": outd, "ext": [".log"]}))
check("dedup: повторный прогон ничего не анализирует", r2["analyzed"] == 0 and r2["skipped"] == 2, str(r2))
r3 = json.loads(mod.tool_log_chunk_analyzer(ctx, {"dir": "Z:/нет-такого", "out": outd}))
check("ошибка: каталог не найден", r3["ok"] is False)

print("[4] batch_file_analyzer")
outd2 = os.path.join(tmp, "out2")
before = len(calls)
r = json.loads(mod.tool_batch_file_analyzer(
    ctx, {"dir": tmp, "out": outd2, "ext": [".md"], "proj": "kg", "instruction": "дай суть"}))
check("батч вернул флаг ok=True (не затёрт числом)", r.get("ok") is True, json.dumps(r)[:200])
check("поле analyzed >= 1", int(r.get("analyzed", 0)) >= 1, str(r))
check("failed == 0", int(r.get("failed", -1)) == 0, str(r))
check("вызовов LLM добавилось", len(calls) > before, f"{before}->{len(calls)}")

print("[5] agent_work_items (атомарный claim)")
r = json.loads(mod.tool_agent_work_items(ctx, {"action": "add", "title": "подзадача 1", "task_id": 1}))
check("add ok", r["ok"] and r["id"] > 0, str(r))
mod.tool_agent_work_items(ctx, {"action": "add", "title": "подзадача 2", "task_id": 1})
a = json.loads(mod.tool_agent_work_items(ctx, {"action": "claim", "agent": "A"}))
b = json.loads(mod.tool_agent_work_items(ctx, {"action": "claim", "agent": "B"}))
check("claim вернул подзадачу", a["ok"] and a["claimed"], str(a)[:150])
check("второй claim — ДРУГАЯ подзадача", b["claimed"] and b["claimed"]["id"] != a["claimed"]["id"],
      f"A={a['claimed']} B={b['claimed']}")
c = json.loads(mod.tool_agent_work_items(ctx, {"action": "claim", "agent": "C"}))
check("третий claim — пусто", c["ok"] and c["claimed"] is None, str(c))
r = json.loads(mod.tool_agent_work_items(ctx, {"action": "complete", "id": a["claimed"]["id"],
                                               "agent": "A", "result": "сделано"}))
check("complete ok", r["ok"], str(r))
r = json.loads(mod.tool_agent_work_items(ctx, {"action": "list"}))
check("list видит 2 items", r["ok"] and r["n"] == 2, str(r)[:200])
done = [i for i in r["items"] if i["status"] == "done"]
check("закрыта ровно 1 (только своя)", len(done) == 1 and done[0]["claimed_by"] == "A", str(done))

print("[6] selfcheck")
sc = mod.selfcheck(ctx)
check("selfcheck ok + db_exists", sc["ok"] and sc["db_exists"], str(sc))
check("selfcheck не врёт про токен", sc["token_set"] is True, str(sc))

shutil.rmtree(tmp, ignore_errors=True)
print(f"\nRESULT: PASS={ok} FAIL={fail}")
sys.exit(1 if fail else 0)
