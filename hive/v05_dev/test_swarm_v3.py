# -*- coding: utf-8 -*-
"""test_swarm_v3.py — таблицы взаимодействия агентов (v0.5.2, 1f2e9eab, п.1 приёмки 199251a8).

Человек требовал не «все таблицы как в postgres», а минимум, без которого агенты не
смогут договариваться и писать чекпоинты: task_plans, task_work_items, task_reviews,
task_participants, agent_mailbox, tools_registry, agent_operations_log. Тест проверяет
не наличие файлов, а поведение — то, за что обычно платят переделкой:

  1. Store поднимает все 7 таблиц сам (bootstrap), на чистой БД, без ручных SQL;
  2. идемпотентность: повторное открытие клиента НЕ меняет число таблиц
     (иначе test_store_v2_bootstrap.second_store_idempotent — мой же сосед — упадёт);
  3. версии живут раздельно: schema_v3_version='3' и ЧУЖОЙ schema_version остаётся '2';
  4. план: шаги добавляются/обновляются, прогресс считается (для списка задач);
  5. конвейер: claim атомарен — два подряд взятых пункта разные, а после finish
     свободных нет (иначе два агента сделают одну работу дважды);
  6. отзыв пишется в СВОЮ строку (два агента не затирают друг друга);
  7. почта: inbox видит только своё и только непрочитанное, после прочтения — пусто;
  8. реестр инструментов: повторная регистрация НЕ создаёт дубль, одобрение снимает
     задачу с человека (v_tools_needs_human пустеет);
  9. журнал пишет и неуспех (ok=0): журнал только об успехе бесполезен для анализа;
 10. FK-каскад: удаление задачи чистит её план и work items (мусор в БД клиента
     копится годами, если его не предусмотреть);
 11. вьюха v_task_board осталась ЖИВОЙ: мы сознательно не приплели в неё usage.task_id
     (колонка появляется только после apply_s4) — этот чек и есть страховка от того,
     чтобы «красивая фича» не обвалила экран «Задачи» на старых базах.

Запуск: python v05_dev/test_swarm_v3.py [path\\to\\repo_root]
Ожидание: PASS=N FAIL=0, rc=0. На HEAD без schema_v3 — краснеет (это и есть доказательство).
"""
import io
import os
import subprocess
import sys
import tempfile
import sqlite3

REPO = os.path.abspath(sys.argv[1] if len(sys.argv) > 1
                       else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "v05_dev"))

PASS, FAIL = [], []


def chk(label, cond, extra=""):
    (PASS if cond else FAIL).append("%s%s" % (label, (" " + str(extra)[:120]) if extra else ""))
    print("  %s %s%s" % ("PASS" if cond else "FAIL", label,
                         (" " + str(extra)[:120]) if extra else ""))


def main():
    print("== test_swarm_v3: repo=%s" % REPO)
    #DDL лежит рядом с тестом: если файла нет — сразу красным, а не «тихо не доделано»
    ddl = os.path.join(REPO, "v05_dev", "schema_v3.sql")
    chk("schema_v3_file_exists", os.path.isfile(ddl))
    if not os.path.isfile(ddl):
        print("== test_swarm_v3: PASS=%d FAIL=%d" % (len(PASS), len(FAIL)))
        return 1

    from hive_agent.store import Store          # noqa: E402
    from kg_swarm_v3 import SwarmV3, V3_TABLES     # noqa: E402

    tmp = tempfile.mkdtemp(prefix="kg_v3_")
    db = os.path.join(tmp, "v3.db")

    # 1) bootstrap поднимает таблицы сам -------------------------------
    st = Store(db)
    sw = SwarmV3(db)
    missing = sw.missing_tables()
    chk("bootstrap_creates_all_v3_tables", not missing, "нет: %s" % missing)

    # 2) идемпотентность -----------------------------------------------
    n1 = len(sw.tables())
    Store(db)
    n2 = len(sw.tables())
    chk("second_store_idempotent", n1 == n2, "%d -> %d" % (n1, n2))

    # 3) версии раздельно ----------------------------------------------
    con = sqlite3.connect(db)
    ver = dict(con.execute("SELECT key,value FROM schema_meta").fetchall())
    con.close()
    chk("v3_version_recorded", ver.get("schema_v3_version") == "3", ver)
    chk("v2_version_untouched", ver.get("schema_version") == "2", ver)

    # 4) план -----------------------------------------------------------
    con = sqlite3.connect(db)
    con.execute("PRAGMA foreign_keys=ON")
    cur = con.execute(
        "INSERT INTO task_queue(title,prompt,level,status,created_at) "
        "VALUES('т1','p1','basic','wait',?)", ("2026-01-01T00:00:00+00:00",))
    task_id = int(cur.lastrowid)
    con.commit()
    con.close()
    sw.add_step(task_id, "s1", 1, prompt_agents="key_gemma", milestone="М1")
    sw.add_step(task_id, "s2", 2, prompt_agents="key_gemma,alfa")
    sw.add_step(task_id, "s2", 2, prompt_agents="key_gemma")   # upsert, не дубль
    steps = sw.steps_for_task(task_id)
    chk("plan_no_duplicate_steps", len(steps) == 2, len(steps))
    chk("plan_upsert_updated_agents",
        [s for s in steps if s["step_id"] == "s2"][0]["prompt_agents"] == "key_gemma")
    sw.set_step(task_id, "s1", "done", short_result="ok")
    prog = sw.plan_progress(task_id)
    chk("plan_progress_counts", prog["n_steps"] == 2 and prog["n_steps_done"] == 1, prog)
    chk("set_step_unknown_returns_false",
        sw.set_step(task_id, "нет-такого", "done") is False)

    # 5) конвейер -------------------------------------------------------
    a = sw.add_work_item("собрать отчёт", task_id)
    b = sw.add_work_item("проверить отчёт", task_id)
    c1 = sw.claim_work_item("alfa", task_id)
    c2 = sw.claim_work_item("bravo", task_id)
    chk("claim_returns_items", bool(c1) and bool(c2), (c1, c2))
    chk("claim_is_atomic_distinct", c1 and c2 and c1["id"] != c2["id"], (c1, c2))
    chk("claim_filters_by_task", sw.claim_work_item("x", 999999) is None)
    sw.finish_work_item(a, ok=True)
    sw.finish_work_item(b, ok=False)
    chk("claim_empty_after_all_taken", sw.claim_work_item("gsm") is None)
    ops_failed = sw.finish_work_item(999999, ok=True)
    chk("finish_unknown_returns_false", ops_failed is False)

    # 6) отзывы ----------------------------------------------------------
    sw.add_review(task_id, "alfa", "ok", note="без замечаний", file="plan/x_alfa.md")
    sw.add_review(task_id, "bravo", "comments", note="п.3 спорный")
    rv = sw.reviews_for_task(task_id)
    chk("reviews_both_kept", len(rv) == 2 and {r["agent"] for r in rv} == {"alfa", "bravo"}, rv)

    # 7) почта -----------------------------------------------------------
    m1 = sw.send_mail("alfa", "key_gemma", "HEAD=v3", topic="sha")
    sw.send_mail("bravo", "key_gemma", "тебе не надо читать")
    box = sw.inbox("alfa")
    chk("inbox_only_own_unread", len(box) == 1 and box[0]["id"] == m1, box)
    sw.mark_mail(m1)
    chk("inbox_empty_after_read", sw.inbox("alfa") == [])
    chk("mark_unknown_false", sw.mark_mail(424242) is False)

    # 8) реестр инструментов --------------------------------------------
    toolpath = os.path.join(tmp, "my_tool.py")
    io.open(toolpath, "w", encoding="utf-8").write("def run():\n    return 1\n")
    r1 = sw.register_tool("my_tool", toolpath, "workspace", task_id, "key_gemma", "тест")
    chk("tool_registered_pending", r1["ok"] and r1["status"] == "pending", r1)
    chk("tool_sha_recorded", len(r1.get("sha16", "")) == 16, r1)
    r2 = sw.register_tool("my_tool", toolpath, "workspace", task_id, "alfa", "дубль")
    chk("tool_no_duplicate", (not r2["ok"]) and r2.get("reason") == "already_exists", r2)
    pend = [t["name"] for t in sw.needs_human()]
    chk("tool_pending_visible_to_human", "my_tool" in pend, pend)
    chk("tool_decide_ok", sw.decide_tool("my_tool", True, "human") is True)
    chk("tool_pending_cleared", "my_tool" not in [t["name"] for t in sw.needs_human()])
    chk("tool_decide_twice_false", sw.decide_tool("my_tool", True, "human") is False)

    # 9) журнал ----------------------------------------------------------
    sw.log_op("key_gemma", "tool:write_local_file", "a.md", ok=True)
    sw.log_op("key_gemma", "tool:run_script", "b.py", ok=False, detail="rc=1")
    ops = sw.ops("key_gemma")
    chk("op_log_records_failure", any(o["ok"] == 0 for o in ops), ops[:1])
    chk("op_log_order_new_first", ops and "b.py" in (ops[0]["target"] or ""), ops[:1])

    # 10) FK-каскад -------------------------------------------------------
    con = sqlite3.connect(db)
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("DELETE FROM task_queue WHERE id=?", (task_id,))
    con.commit()
    left_plan = con.execute("SELECT COUNT(*) FROM task_plans WHERE task_id=?",
                            (task_id,)).fetchone()[0]
    left_items = con.execute("SELECT COUNT(*) FROM task_work_items WHERE task_id=?",
                             (task_id,)).fetchone()[0]
    # 11) вьюха доски жива (мы НЕ добавляли в неё usage.task_id/cost_rub)
    board_ok = True
    try:
        con.execute("SELECT id,title,status FROM v_task_board LIMIT 1").fetchall()
    except sqlite3.Error as e:
        board_ok = False
        print("   board err:", e)
    con.close()
    chk("cascade_clears_plan", left_plan == 0, left_plan)
    chk("cascade_clears_work_items", left_items == 0, left_items)
    chk("v_task_board_still_works", board_ok)

    print("== test_swarm_v3: PASS=%d FAIL=%d" % (len(PASS), len(FAIL)))
    for f in FAIL:
        print("  FAIL:", f)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
