"""Тест планировщика/очереди kg_queue.py (199251a8, п.5+п.6 ТЗ) на реальной схеме v1+v2.
Проверяет: enqueue/атомарный claim, приоритеты, future-задачи, закрытие ТОЛЬКО человеком,
вопрос/ответ, история, бюджеты, сон-гейт, CHECK level.  Запуск: python test_queue_v2.py"""
import os, sqlite3, sys, tempfile, time, shutil
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import kg_queue as Q

SRC1 = r"E:\df_agents\key_gemma\release\beechat_v0.4.4\beechat_agent\schema.sql"
SRC2 = os.path.join(HERE, "schema_v2.sql")

ok = fail = 0
def check(name, cond, extra=""):
    global ok, fail
    if cond: ok += 1; print(f"  PASS {name}")
    else: fail += 1; print(f"  FAIL {name} {extra}")

tmp = tempfile.mkdtemp(prefix="kg_q_")
db = os.path.join(tmp, "agent.db")
con = sqlite3.connect(db)
con.executescript(open(SRC1, encoding="utf-8").read())
con.executescript(open(SRC2, encoding="utf-8").read())
con.commit(); con.close()

q = Q.Queue(db)

print("[1] enqueue + приоритеты")
t_low = q.enqueue("low prio", "p", level="basic", priority=9)
t_hi = q.enqueue("high prio", "p", level="mid", priority=1,
                 level_opts={"model_a": "qwen3.8-27b-df", "model_b": "kimi", "workers": 2, "mode": "parallel"})
t_fut = q.enqueue("future", "p", level="high", priority=0,
                  scheduled_at=time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time()+7200)))
check("3 tasks created", all(isinstance(i, int) and i > 0 for i in (t_low, t_hi, t_fut)))
try:
    q.enqueue("bad", "p", level="ultra"); check("level gate", False)
except ValueError:
    check("level gate", True)
try:
    q.enqueue("", "p"); check("empty title gate", False)
except ValueError:
    check("empty title gate", True)

print("[2] claim_next: приоритет и обход future")
first = q.claim_next()
check("first = high prio (priority 1)", first and first["title"] == "high prio", str(first and first["title"]))
check("level_opts parsed", isinstance(first["level_opts"], str))
second = q.claim_next()
check("second = low prio", second and second["title"] == "low prio", str(second and second["title"]))
third = q.claim_next()
check("future NOT claimed", third is None, str(third))

print("[3] закрытие только человеком")
rid = q.propose_close(t_hi, "сделал X, проверь")
brd = [b for b in q.board() if b["id"] == t_hi][0]
check("status need_confirm_close", brd["status"] == "need_confirm_close", brd["status"])
check("close_confirmed still 0", brd["close_confirmed"] == 0)
check("not done before human", brd["status"] != "done")
qs = q.pending_questions()
check("pending question present", any(x["id"] == rid and x["kind"] == "confirm_close" for x in qs), str(qs))
check("confirm_close sets done", q.confirm_close(t_hi, ok=True, note="ок") is True)
brd = [b for b in q.board() if b["id"] == t_hi][0]
check("status done after human", brd["status"] == "done" and brd["close_confirmed"] == 1, brd["status"])
check("finished_at set", brd["finished_at"] is not None)

print("[4] вопрос/ответ вне закрытия")
qid = q.ask_human(t_low, "какой каталог использовать?")
brd = [b for b in q.board() if b["id"] == t_low][0]
check("task waiting_human", brd["status"] == "waiting_human", brd["status"])
check("answer returns task to in_progress", q.answer_human(qid, "вот этот") is True)
brd = [b for b in q.board() if b["id"] == t_low][0]
check("back to in_progress", brd["status"] == "in_progress", brd["status"])
check("double answer refused", q.answer_human(qid, "ещё") is False)

print("[5] история действий")
q.record_event(t_low, "write_local_file", True, "ok 120 строк")
q.record_event(t_low, "run_python_script", False, "rc=1")
import json as _json
hist = q.history(t_low)
kinds = [h["kind"] for h in hist]
evs = []
for h in hist:
    try:
        evs.append(_json.loads(h["payload"]).get("event"))
    except Exception:
        evs.append(None)
# task_runs.kind не содержит 'enqueue' (CHECK: start|tool|question|answer|info|error|finish|sleep|wakeup|budget),
# enqueue пишется как kind='info' + payload.event='enqueue' -> проверяем оба уровня.
check("history kinds cover start/question/answer/tool", {"start", "question", "answer", "tool"} <= set(kinds), str(kinds))
check("history records enqueue event (payload.event)", "enqueue" in evs, str(evs))
hi_evs = [_json.loads(x["payload"]).get("event") for x in q.history(t_hi)]
check("history records propose_close/confirmed", {"propose_close", "confirmed"} <= set(hi_evs), str(hi_evs))
check("history chronological", hist == sorted(hist, key=lambda h: h["ts"]))

print("[6] бюджеты (п.7 риск стоимости)")
t_b = q.enqueue("budgeted", "p", level="mid", max_cost_rub=10.0, max_minutes=5)
check("no breach initially", q.budget_exceeded(t_b) is None)
q.heartbeat(t_b, cost_rub=10.5, elapsed_sec=10)
check("cost breach detected", (q.budget_exceeded(t_b) or "").startswith("cost"), str(q.budget_exceeded(t_b)))
t_c = q.enqueue("timebox", "p", max_minutes=1)
q.heartbeat(t_c, elapsed_sec=61)
check("time breach detected", (q.budget_exceeded(t_c) or "").startswith("elapsed"))

print("[7] сон: пустота — единственное основание")
q.fail(t_c, "тестовый сбой")
check("sleep refused while work open", q.sleep_until(30, "try")["ok"] is False)
q.confirm_close(t_low, ok=True, note="ок")
q.confirm_close(t_fut, ok=True, note="ок")
q.confirm_close(t_b, ok=True, note="ок")
res = q.sleep_until(30, "no tasks")
check("sleep allowed when empty", res["ok"] is True, str(res))
check("should_sleep true", q.should_sleep() is True)
check("wake works", q.wake(need_work=True)["ok"] is True)
check("should_sleep false after wake+need_work", q.should_sleep() is False)
q.enqueue("new work appeared", "p")
check("has_open_work after new enqueue", q.has_open_work() is True)
q.heartbeat_alive()
con = sqlite3.connect(db); con.row_factory = sqlite3.Row
lv = con.execute("SELECT * FROM lives WHERE agent_name='main'").fetchone()
check("lives heartbeat written", lv is not None and lv["last_heartbeat_at"], str(dict(lv) if lv else None))
con.close()

print("[8] board (UI) и атомарность claim при 2 конкурентах")
q2 = Q.Queue(db, agent="worker2")
q.enqueue("race-1", "p", priority=1)
a = q.claim_next(); b = q2.claim_next()
check("only one claim of the same task", (a is None) != (b is None) or (a and b and a["id"] != b["id"]),
      f"a={a and a['title']} b={b and b['title']}")
board = q.board()
check("board returns rows with counters", len(board) > 0 and "n_events" in board[0], str(board[:1]))

shutil.rmtree(tmp, ignore_errors=True)
print(f"\nRESULT: PASS={ok} FAIL={fail}")
sys.exit(1 if fail else 0)
