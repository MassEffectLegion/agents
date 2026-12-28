"""Тест миграции v1->v2 (199251a8, п.1) на синтетической копии схемы v1.
Проверяет: dry-run; миграция; идемпотентность (2-й прогон); сохранение данных v1;
новые таблицы/вьюхи; приоритетная очередь с scheduled_at; вьюха v_next_runnable.
Запуск: python test_migration_v1_to_v2.py   (PYTHONDONTWRITEBYTECODE=1)"""
import os, sqlite3, sys, tempfile, time, shutil
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import migrate_v1_to_v2 as mig

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_SCHEMA = r"E:\df_agents\key_gemma\release\beechat_v0.4.4\beechat_agent\schema.sql"

def build_v1(path):
    sql = open(SRC_SCHEMA, encoding="utf-8").read()
    con = sqlite3.connect(path)
    con.executescript(sql)
    now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    con.execute("INSERT INTO sessions(id,created_at,updated_at,task,model) VALUES('s1',?,?,'old task','m1')", (now, now))
    con.execute("INSERT INTO messages(session_id,role,content,created_at) VALUES('s1','user','hello','2025-01-01T00:00:00+00:00')")
    con.execute("INSERT INTO tool_events(session_id,name,ok,ts) VALUES('s1','read_local_file_chunked',1,?)", (now,))
    con.execute("INSERT INTO usage(session_id,model,prompt_tokens,completion_tokens,total_tokens,ts) VALUES('s1','m1',10,5,15,?)", (now,))
    con.execute("INSERT INTO notes(kind,title,content,created_at) VALUES('checkpoint','cp1','body',?)", (now,))
    con.commit(); con.close()

ok = fail = 0
def check(name, cond, extra=""):
    global ok, fail
    if cond: ok += 1; print(f"  PASS {name}")
    else: fail += 1; print(f"  FAIL {name} {extra}")

tmp = tempfile.mkdtemp(prefix="kg_mig_")
db = os.path.join(tmp, "hive.db")
build_v1(db)

print("[1] dry-run")
r = mig.migrate(db, dry_run=True)
check("dry_run ok+skipped=False", r.get("ok") and not r.get("skipped"))
check("dry_run will_create 12", len(r.get("will_create", [])) == 12, str(r))
check("dry_run file untouched", mig._version(sqlite3.connect(db)) == 1)

print("[2] real migration")
r = mig.migrate(db)
check("ok", r["ok"], str(r))
check("version 1->2", r["version_before"] == 1 and r["version_after"] == 2, str(r))
check("created 12 tables", len(r["created"]) == 12, str(r["created"]))
check("kept all v1 tables", len(r["kept"]) == 8)
check("backup exists", r["backup"] and os.path.isfile(r["backup"]))
check("v1 data: sessions", sqlite3.connect(db).execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1)
check("v1 data: messages", sqlite3.connect(db).execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1)
check("v1 data: notes kind ok", sqlite3.connect(db).execute("SELECT title FROM notes WHERE kind='checkpoint'").fetchone()[0] == "cp1")

print("[3] idempotency (second run)")
r2 = mig.migrate(db)
check("skipped second run", r2.get("skipped") is True, str(r2))
# форсируем повторный executescript при version=2 (защита от «случайно уронит базу»)
con = sqlite3.connect(db); con.executescript(open(os.path.join(HERE, "schema_v2.sql"), encoding="utf-8").read()); con.commit(); con.close()
check("schema_v2.sql re-run safe", mig._version(sqlite3.connect(db)) == 2)

print("[4] scheduler queue semantics")
con = sqlite3.connect(db)
now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
future = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 3600))
con.execute("INSERT INTO task_queue(title,prompt,level,priority,scheduled_at) VALUES('now1','p1','basic',5,NULL)")
con.execute("INSERT INTO task_queue(title,prompt,level,priority,scheduled_at) VALUES('soon','p2','mid',1,NULL)")
con.execute("INSERT INTO task_queue(title,prompt,level,priority,scheduled_at) VALUES('future','p3','high',1,?)", (future,))
ids = [r[0] for r in con.execute("SELECT id FROM v_next_runnable")]
check("next_runnable skips future", len(ids) == 2, str(ids))
titles = [r[0] for r in con.execute("SELECT title FROM v_next_runnable")]
check("priority order soon first", titles == ["soon", "now1"], str(titles))
con.execute("INSERT INTO human_request(task_id,quest) VALUES((SELECT id FROM task_queue WHERE title='soon'),'?')")
row = con.execute("SELECT n_questions FROM v_task_board WHERE title='soon'").fetchone()
check("board counts questions", row[0] == 1, str(row))
con.execute("INSERT INTO tools_pending(name,file,sha256,purpose) VALUES('kg_tool','tools/kg_tool.py','ab12','test')")
row = con.execute("SELECT needs_human FROM v_tool_pending_view WHERE name='kg_tool'").fetchone()
check("pending view needs_human=1", row[0] == 1)
# CHECK-гейты
try:
    con.execute("INSERT INTO task_queue(title,prompt,level,status) VALUES('x','x','ultra','wait')")
    check("level CHECK gate", False)
except sqlite3.IntegrityError:
    check("level CHECK gate", True)
try:
    con.execute("INSERT INTO human_request(quest,kind) VALUES('q','hack')")
    check("kind CHECK gate", False)
except sqlite3.IntegrityError:
    check("kind CHECK gate", True)
con.close()

print("[5] not-a-hive-db guard")
bogus = os.path.join(tmp, "bogus.db")
c = sqlite3.connect(bogus); c.execute("CREATE TABLE something(x)"); c.commit(); c.close()
try:
    mig.migrate(bogus)
    check("guard rejects foreign db", False)
except RuntimeError as e:
    check("guard rejects foreign db", "not_a_hive_db" in str(e), str(e)[:80])

shutil.rmtree(tmp, ignore_errors=True)
print(f"\nRESULT: PASS={ok} FAIL={fail}")
sys.exit(1 if fail else 0)
