# -*- coding: utf-8 -*-
"""kg_swarm_v3.py — жизнь таблиц взаимодействия (schema_v3.sql), v0.5.2, задача 1f2e9eab s7.

Таблицы без точечного API бесполезны: агент будет писать в них «как получится», и
первым же запросом человек увидит кашу. Здесь — ровно те операции, ради которых
человек и просил эти таблицы:

  план задачи      add_step / set_step / steps_for_task
  конвейер работ   add_work_item / claim_work_item (атомарно) / finish_work_item
  отзывы           add_review (в СВОЮ строку, не в чужой jsonb)
  почта            send_mail / inbox / mark_mail
  реестр инструментов  register_tool / decide_tool / needs_human
  журнал операций  log_op (пишется и на неуспех: ok=0 иначе журнал врет)

Почему claim без RETURNING: sqlite RETURNING требует 3.35+, а portable-сборка может
лежать на системном python старше; берём строку тем же соединением в той же
транзакции — UPDATE с WHERE claimed_by IS NULL + LIMIT 1 даёт тот же гонко-безопасный
результат (sqlite пишущую блокировку держит на уровне соединения).

Никаких window-зависимостей: чистый stdlib + sqlite3, работает и в frozen-сборке.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone

__all__ = ["SwarmV3"]

V3_TABLES = ("task_plans", "task_work_items", "task_reviews", "task_participants",
             "agent_mailbox", "tools_registry", "agent_operations_log")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SwarmV3:
    """Тонкий слой над schema_v3.sql (своё соединение; Store не трогаем)."""

    def __init__(self, db_path: str):
        self.db_path = db_path

    def _con(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, timeout=5.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")   # без него ON DELETE CASCADE молчит
        return con

    # ---------- план ----------
    def add_step(self, task_id: int, step_id: str, step_order: int = 0,
                 prompt_agents: str = "", roles: str = "", milestone: str = "") -> None:
        ts = now_iso()
        with self._con() as con:
            con.execute(
                "INSERT INTO task_plans(task_id,step_id,step_order,prompt_agents,roles,"
                "milestone,status,created_at,updated_at) VALUES(?,?,?,?,?,?, 'new',?,?) "
                "ON CONFLICT(task_id,step_id) DO UPDATE SET step_order=excluded.step_order,"
                "prompt_agents=excluded.prompt_agents,roles=excluded.roles,"
                "milestone=excluded.milestone,updated_at=excluded.updated_at",
                (int(task_id), step_id, int(step_order), prompt_agents, roles, milestone, ts, ts))

    def set_step(self, task_id: int, step_id: str, status: str,
                 file_result: str = "", short_result: str = "") -> bool:
        with self._con() as con:
            cur = con.execute(
                "UPDATE task_plans SET status=?, file_result=COALESCE(NULLIF(?,''),file_result),"
                "file_short_result=COALESCE(NULLIF(?,''),file_short_result), updated_at=? "
                "WHERE task_id=? AND step_id=?",
                (status, file_result, short_result, now_iso(), int(task_id), step_id))
            return cur.rowcount > 0

    def steps_for_task(self, task_id: int) -> list:
        with self._con() as con:
            return [dict(r) for r in con.execute(
                "SELECT step_id,step_order,prompt_agents,roles,milestone,status,"
                "file_short_result FROM task_plans WHERE task_id=? ORDER BY step_order,step_id",
                (int(task_id),))]

    def plan_progress(self, task_id: int) -> dict:
        with self._con() as con:
            r = con.execute("SELECT n_steps,n_steps_done,n_steps_blocked FROM v_task_steps "
                            "WHERE task_id=?", (int(task_id),)).fetchone()
            return dict(r) if r else {"n_steps": 0, "n_steps_done": 0, "n_steps_blocked": 0}

    # ---------- конвейер работ ----------
    def add_work_item(self, item: str, task_id: int = None, payload: dict = None) -> int:
        with self._con() as con:
            cur = con.execute(
                "INSERT INTO task_work_items(task_id,item,status,payload,created_at) "
                "VALUES(?,?, 'open', ?,?)",
                (task_id, item, json.dumps(payload or {}, ensure_ascii=False), now_iso()))
            return int(cur.lastrowid)

    def claim_work_item(self, agent: str, task_id: int = None) -> dict | None:
        """Атомарно взять первый свободный пункт. None — свободных нет."""
        with self._con() as con:
            sql = ("SELECT id, task_id, item FROM task_work_items WHERE status='open' "
                   "AND claimed_by IS NULL")
            args: list = []
            if task_id is not None:
                sql += " AND task_id=?"
                args.append(int(task_id))
            sql += " ORDER BY id LIMIT 1"
            row = con.execute(sql, args).fetchone()
            if row is None:
                return None
            cur = con.execute(
                "UPDATE task_work_items SET claimed_by=?, status='claimed', claimed_at=? "
                "WHERE id=? AND claimed_by IS NULL AND status='open'",
                (agent, now_iso(), row["id"]))
            if cur.rowcount != 1:          # кто-то успел раньше (другое соединение)
                return None
            return dict(row)

    def finish_work_item(self, item_id: int, ok: bool = True) -> bool:
        with self._con() as con:
            cur = con.execute("UPDATE task_work_items SET status=?, done_at=? WHERE id=?",
                              ("done" if ok else "failed", now_iso(), int(item_id)))
            return cur.rowcount > 0

    # ---------- отзывы ----------
    def add_review(self, task_id: int, agent: str, verdict: str = "ok",
                   note: str = "", file: str = "", step_id: str = "") -> int:
        with self._con() as con:
            cur = con.execute(
                "INSERT INTO task_reviews(task_id,step_id,agent,verdict,note,file,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (int(task_id), step_id, agent, verdict, note, file, now_iso()))
            return int(cur.lastrowid)

    def reviews_for_task(self, task_id: int) -> list:
        with self._con() as con:
            return [dict(r) for r in con.execute(
                "SELECT step_id,agent,verdict,note,file,created_at FROM task_reviews "
                "WHERE task_id=? ORDER BY id", (int(task_id),))]

    # ---------- участники ----------
    def join(self, task_id: int, agent: str, role: str = "peer", note: str = "") -> None:
        with self._con() as con:
            con.execute("INSERT INTO task_participants(task_id,agent,role,joined_at,note) "
                        "VALUES(?,?,?,?,?) ON CONFLICT(task_id,agent) DO UPDATE SET "
                        "role=excluded.role, note=COALESCE(NULLIF(excluded.note,''),"
                        "task_participants.note)",
                        (int(task_id), agent, role, now_iso(), note))

    # ---------- почта ----------
    def send_mail(self, to_agent: str, from_agent: str, body: str, topic: str = "") -> int:
        with self._con() as con:
            cur = con.execute(
                "INSERT INTO agent_mailbox(to_agent,from_agent,topic,body,status,created_at) "
                "VALUES(?,?,?,?, 'unread',?)", (to_agent, from_agent, topic, body, now_iso()))
            return int(cur.lastrowid)

    def inbox(self, to_agent: str, only_unread: bool = True) -> list:
        sql = ("SELECT id,to_agent,from_agent,topic,body,status,created_at FROM agent_mailbox "
               "WHERE to_agent=?")
        if only_unread:
            sql += " AND status='unread'"
        with self._con() as con:
            return [dict(r) for r in con.execute(sql + " ORDER BY id", (to_agent,))]

    def mark_mail(self, mail_id: int, status: str = "read") -> bool:
        with self._con() as con:
            cur = con.execute("UPDATE agent_mailbox SET status=?, read_at=? WHERE id=?",
                              (status, now_iso(), int(mail_id)))
            return cur.rowcount > 0

    # ---------- реестр инструментов ----------
    @staticmethod
    def sha256_of(path: str) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    def register_tool(self, name: str, path: str = "", category: str = "workspace",
                      task_id: int = None, agent_name: str = "", purpose: str = "",
                      docstring: str = "") -> dict:
        """Зарегистрировать инструмент. already_exists — сигнал «не плоди дубль»."""
        ts = now_iso()
        sha = ""
        if path and os.path.isfile(path):
            sha = self.sha256_of(path)
        with self._con() as con:
            exists = con.execute("SELECT name,status FROM tools_registry WHERE name=?",
                                 (name,)).fetchone()
            if exists is not None:
                return {"ok": False, "reason": "already_exists",
                        "status": exists["status"], "name": name}
            con.execute(
                "INSERT INTO tools_registry(name,category,path,sha256,task_id,agent_name,"
                "docstring,purpose,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?, 'pending',?,?)",
                (name, category, path, sha, task_id, agent_name, docstring, purpose, ts, ts))
            return {"ok": True, "name": name, "status": "pending", "sha16": sha[:16]}

    def decide_tool(self, name: str, approve: bool, decided_by: str, note: str = "") -> bool:
        with self._con() as con:
            cur = con.execute("UPDATE tools_registry SET status=?, decided_by=?, note=?, "
                              "updated_at=? WHERE name=? AND status='pending'",
                              ("approved" if approve else "rejected", decided_by, note,
                               now_iso(), name))
            return cur.rowcount > 0

    def needs_human(self) -> list:
        with self._con() as con:
            return [dict(r) for r in con.execute("SELECT * FROM v_tools_needs_human")]

    # ---------- журнал ----------
    def log_op(self, agent: str, action: str, target: str = "", ok: bool = True,
               detail: str = "", task_id: int = None) -> int:
        with self._con() as con:
            cur = con.execute(
                "INSERT INTO agent_operations_log(ts,agent,action,target,ok,detail,task_id) "
                "VALUES(?,?,?,?,?,?,?)",
                (now_iso(), agent, action, target, 1 if ok else 0, (detail or "")[:500], task_id))
            return int(cur.lastrowid)

    def ops(self, agent: str = "", limit: int = 50) -> list:
        sql = "SELECT ts,agent,action,target,ok,detail FROM agent_operations_log"
        args: list = []
        if agent:
            sql += " WHERE agent=?"
            args.append(agent)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(int(limit))
        with self._con() as con:
            return [dict(r) for r in con.execute(sql, args)]

    # ---------- диагностика ----------
    def tables(self) -> list:
        with self._con() as con:
            return [r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]

    def missing_tables(self) -> list:
        have = set(self.tables())
        return [t for t in V3_TABLES if t not in have]


# S5B_APPLIED_2
# -*- coding: utf-8 -*-
"""s5b — блок суб-команды высокого уровня (0.9.0, bravo).

Модульные функции (принимают явный экземпляр SwarmV3) — добавляются в конец
kg_swarm_v3.py. Суб-команда (high: 3 или 5) живёт в СУБ-БД (P1 s4: subagents.db)
— role-строки в колонке role, parent_task_id на основную задачу (main-БД).
worker_jobs НЕ трогаем (остаются в main-БД, вьюха доски v_task_usage_board).
АДДИТИВНО, stdlib+sqlite3, идемпотентно. Транзакции через `with con:` (auto-commit
на успех — канон SwarmV3).

GO (71aa00f8): high — доп-команда 3 (координатор+исполнитель+ревьювер/критик)
или 5 (3 исполнителя + 1 ревьювер + 1 координатор).
"""

# ----------------------------------------------------------------- s5b subteam
S5B_TEAM_3 = (("coordinator", 1), ("executor", 1), ("reviewer", 1))
S5B_TEAM_5 = (("coordinator", 1), ("executor", 3), ("reviewer", 1))
S5B_TEAM_ROLES = {3: S5B_TEAM_3, 5: S5B_TEAM_5}

_S5B_ROLE_DIRECTIVE = {
    "coordinator": ("Ты — координатор суб-команды высокого уровня. Разбей исходную "
                    "задачу на атомарные шаги, выдай их исполнителям, прими результаты "
                    "по артефактам и напиши единый итог в основную задачу."),
    "executor": ("Ты — исполнитель суб-команды высокого уровня. Веди СВОИ шаги, результат "
                 "= артефакты в своём конфликт-free файле; в ответ короткий итог и путь."),
    "reviewer": ("Ты — ревьювер/критик суб-команды высокого уровня. Проверяй полноту, "
                 "достоверность фактов и путей, наличие артефактов, отсутствие секретов. "
                 "Сначала вердикт PASS или FIX, потом список замечаний."),
}


def _s5b_team_roles(size):
    try:
        n = int(size)
    except (TypeError, ValueError):
        n = 3
    return list(S5B_TEAM_ROLES.get(n, S5B_TEAM_3))


def _s5b_ensure_subteam_schema(sw):
    """Best-effort: в СУБ-БД есть task_queue + колонка parent_task_id. Идемпотентно."""
    with sw._con() as con:
        has = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_queue'"
        ).fetchone()
        if has is None:
            con.execute(
                "CREATE TABLE task_queue ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " title TEXT NOT NULL, prompt TEXT NOT NULL,"
                " level TEXT NOT NULL DEFAULT 'high',"
                " status TEXT NOT NULL DEFAULT 'new',"
                " priority INTEGER NOT NULL DEFAULT 5,"
                " role TEXT, logic TEXT, parent_task_id INTEGER,"
                " created_at TEXT, updated_at TEXT)")
        cols = {r[1] for r in con.execute("PRAGMA table_info(task_queue)").fetchall()}
        if "parent_task_id" not in cols:
            con.execute("ALTER TABLE task_queue ADD COLUMN parent_task_id INTEGER")
        if "role" not in cols:
            con.execute("ALTER TABLE task_queue ADD COLUMN role TEXT")
        if "logic" not in cols:
            con.execute("ALTER TABLE task_queue ADD COLUMN logic TEXT")
        # 0.9.6 (d7152571 NEW-T12, key_alfa #1884): ALTER наружу из if — extra-БД
        # создаётся фабрикой с v2-схемой (logic/level_opts ЕСТЬ, model НЕТ) ->
        # старая вложенность пропускала ADD model и спавн доп-роя падал
        # 'no column named model'.
        if "model" not in cols:
            con.execute("ALTER TABLE task_queue ADD COLUMN model TEXT")          # 0.9.1: копия модели
        if "level_opts" not in cols:
            con.execute("ALTER TABLE task_queue ADD COLUMN level_opts TEXT")    # 0.9.1: копия моделей/режима


NATO_BY_ROLE = {"coordinator": ["ALPHA"], "executor": ["BRAVO", "CHARLIE", "DELTA"],
               "reviewer": ["ECHO"]}   # 0.9.1 (HR 2deffcc6): имена агентов по терминам НАТО


def _s5b_nato_name(role: str, k: int = 0) -> str:
    """0.9.1: НАТО-имя по роли (coordinator=ALPHA, executor=BRAVO.., reviewer=ECHO)."""
    names = NATO_BY_ROLE.get(str(role or "").lower(), []) or []
    return names[k] if 0 <= k < len(names) else ("AGENT-%s-%d" % (role or "?", k))


def _s5b_sub_json(models, mode) -> str:
    """0.9.1: level_opts для саб-строки — копия моделей осн. агентов + режим команды."""
    import json as _json
    m = models if isinstance(models, dict) else {}
    return _json.dumps({"models": m, "sub_team_mode": mode or "parallel",
                        "sub_team_copied_models": True}, ensure_ascii=False)


def subteam_spawn(sw, main_task_id: int, size=3, prompt: str = "",
                  parent_result: str = "", models: dict = None,
                  mode: str = "parallel", custom_names: dict = None) -> list:
    """Спавнит суб-команду (role-строки) в СУБ-БД. Идемпотентно по parent_task_id.

    Возвращает список id подстрок. Если для main_task_id суб-строки уже есть —
    не плодит дубль (возвращает существующие id).
    """
    models = models or {}
    ts = now_iso()
    _s5b_ensure_subteam_schema(sw)
    with sw._con() as con:
        row = con.execute(
            "SELECT id FROM task_queue WHERE parent_task_id=? ORDER BY id",
            (int(main_task_id),)).fetchall()
        if row:
            return [int(r[0]) for r in row]
        ids = []
        for role, cnt in _s5b_team_roles(size):
            for k in range(int(cnt)):
                label = role if cnt == 1 else "%s_%d" % (role, k + 1)
                model = str(models.get(role) or models.get("agent") or "")
                # 0.9.7 R3 / 0.9.7.1 R4 (d7152571, HR 0134cbcb): модель
                # суб-строки ПО РОЛИ = КОПИЯ из ролей основной модели
                # (никаких жёстко прибитых моделей, требований человека 0.9.4
                # здесь нет): reviewer->agent_b (проверка), coordinator->coordinator,
                # executor->agent; fallback-цепочкой до agent.
                _r3_slot = {"reviewer": "agent_b",
                            "coordinator": "coordinator"}.get(str(role).lower(), "agent")
                _r3_model = str(models.get(_r3_slot)
                                or models.get(role) or models.get("agent") or "")
                directive = _S5B_ROLE_DIRECTIVE.get(role, "")
                p = (("[%s] %s\n\n" % (label, directive))
                     + "Исходная задача:\n" + (prompt or "")[:4000]
                     + ("\n\nКонтекст основной задачи:\n" + (parent_result or "")[:2000]
                        if parent_result else "")
                     + ("\n\nМодель: %s" % _r3_model if _r3_model else ""))
                # 0.9.1 (HR 2deffcc6): НАТО-имена по роли: координатор ALPHA,
                # исполнитель BRAVO/CHARLIE/DELTA, ревьювер ECHO (+ понятный title)
                # 0.9.8 S5 (0b330c39): ручное имя агента (пусто = НАТО).
                # custom_names: {role|agent: имя}; executor/agent — имя
                # основного исполнителя. По одному имени на роль;
                # не задано -> НАТО, как раньше (HR 2deffcc6).
                _cnm = custom_names if isinstance(custom_names, dict) else {}
                _cust = (_cnm.get(str(role).lower())
                         or (_cnm.get("agent") if str(role).lower() == "executor" else None)
                         or (_cnm.get("coordinator") if str(role).lower() == "coordinator" else None)
                         or (_cnm.get("reviewer") if str(role).lower() == "reviewer" else None))
                n_name = (str(_cust).strip() if _cust else "") or _s5b_nato_name(role, k if cnt > 1 else 0)
                cur = con.execute(
                    "INSERT INTO task_queue(title, prompt, level, status, priority,"
                    " role, logic, parent_task_id, model, level_opts, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?, ?,?,?,?,?)",
                    ("%s (%s)" % (n_name, role), p, "high",
                     "new", 5, role, "longlive", int(main_task_id),
                     _r3_model if isinstance(models, dict) else None,   # 0.9.7 R3: per-role
                     _s5b_sub_json(models, mode), ts, ts))   # 0.9.0 GO e4cb84dd: доп-команда = longlive
                ids.append(int(cur.lastrowid))
        return ids


def subteam_status(sw, main_task_id: int) -> list:
    """Строки суб-команды (id, role, status, level, title, parent_task_id) по parent."""
    _s5b_ensure_subteam_schema(sw)
    with sw._con() as con:
        rows = con.execute(
            "SELECT id, role, status, level, title, parent_task_id FROM task_queue "
            "WHERE parent_task_id=? ORDER BY id", (int(main_task_id),)).fetchall()
        return [dict(r) for r in rows]


def subteam_cancel(sw, main_task_id: int) -> int:
    """Отмена суб-команды (status='canceled'). Возвращает число затронутых строк."""
    _s5b_ensure_subteam_schema(sw)
    with sw._con() as con:
        cur = con.execute(
            "UPDATE task_queue SET status='canceled', updated_at=? "
            "WHERE parent_task_id=? AND status IN ('new','wait','in_progress')",
            (now_iso(), int(main_task_id)))
        return int(cur.rowcount or 0)
