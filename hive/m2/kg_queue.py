"""kg_queue.py — планировщик/очередь задач для портативного агента hive (задача 199251a8, п.5 ТЗ).

Работает поверх sqlite-схемы v2 (schema_v2.sql) + аддитивной v3 (schema_v3.sql):
task_queue / task_runs / human_request / checkpoints / coordination / lives / sleep_state /
engine_events. Никаких внешних зависимостей (stdlib), никакого PostgreSQL — это портативная
версия (exe на машине пользователя).

Закрывает пункты ТЗ:
  * «накидывать задачи в очередь»  -> enqueue()
  * «с возможностью выбора уровня работы агента (п.7)» -> level='basic'|'mid'|'high' + level_opts
  * «посмотреть историю действий агента» -> history() (task_runs + tool_events по сессии)
  * «ответить на его вопрос (если задача не закрыта)» -> ask_human()/answer_human()
  * «подтвердить закрытие задачи» -> propose_close()/confirm_close()  (агент НЕ закрывает сам)
  * «нет задач -> агент уходит спать» -> should_sleep()/sleep_until()/wake()

Стадия M1 движка 0.6.0 (задача 4077ddd8, спека 4077ddd8_final.md, В.1 M1):
  * lease: claim_next(worker_id, lease_sec) / claim_task(task_id, worker_id, lease_sec)
           -> worker_id, lease_until, attempt+1 (RETURNING сохранён);
  * renew_lease(task_id, worker_id) — продление аренды (False = аренда утеряна);
  * reap_expired() — возврат in_progress с истёкшим lease в 'new' + task_runs(kind='error',
    {"event":"lease_expired"}); задачи с lease_until IS NULL (наследие 0.5.x) НЕ трогаются;
  * finish(task_id, status, result_tail, error, note) — ЕДИНАЯ точка технического финала
    (done|failed|canceled); НЕ трогает close_confirmed/human_request (это гейт человека);
  * cancel(task_id, reason) — через finish(..., 'canceled') + запись в coordination;
  * fail() — обёртка над finish(..., 'failed') (backward-compat 0.5.x).

Атомарность claiming: UPDATE ... WHERE id=(SELECT ... LIMIT 1) RETURNING — гонки исключены
(тот же принцип, что task_work_items в нашем рою).
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone

LEVELS = ("basic", "mid", "high")
OPEN_STATUSES = ("wait", "new", "in_progress", "waiting_human", "need_confirm_close",
                "paused")  # 0.9.1: paused — открыта, но диспетчер не берёт
TERMINAL = ("done", "failed", "canceled")
FINISH_STATUSES = TERMINAL  # допустимые status для finish()
DEFAULT_LEASE_SEC = 300


def _iso(dt: datetime | None = None) -> str:
    """ISO8601 UTC в том же формате, что now(): '%Y-%m-%dT%H:%M:%S+00:00'.

    Формат фиксированной ширины -> строки сравнимы лексикографически (lease_until < now()).
    """
    if dt is None:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def now() -> str:
    return _iso()


def _lease_deadline(lease_sec: int) -> str:
    """now() + lease_sec секунд в формате _iso()."""
    return _iso(datetime.now(timezone.utc) + timedelta(seconds=int(lease_sec)))


def _connect(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect(db_path, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=8000")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def _j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


class Queue:
    """Очередь задач + планировщик + контур «вопрос человеку / подтверждение закрытия»."""

    def __init__(self, db_path: str, agent: str = "main"):
        self.db_path = db_path
        self.agent = agent

    # ---------- очередь -------------------------------------------------
    def enqueue(self, title: str, prompt: str, level: str = "basic", priority: int = 5,
                scheduled_at: str | None = None, level_opts: dict | None = None,
                max_cost_rub: float | None = None, max_minutes: int | None = None) -> int:
        if level not in LEVELS:
            raise ValueError(f"level must be one of {LEVELS}")
        if not title.strip() or not prompt.strip():
            raise ValueError("title and prompt are required")
        with _connect(self.db_path) as con:
            cur = con.execute(
                "INSERT INTO task_queue(title,prompt,level,priority,scheduled_at,level_opts,"
                "max_cost_rub,max_minutes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (title.strip(), prompt.strip(), level, int(priority), scheduled_at,
                 _j(level_opts or {}), max_cost_rub, max_minutes, now(), now()))
            tid = int(cur.lastrowid)
            self._log(con, tid, "info", {"event": "enqueue", "level": level,
                                         "priority": priority, "scheduled_at": scheduled_at})
            con.commit()
            return tid

    def claim_next(self, worker_id: str | None = None,
                   lease_sec: int = DEFAULT_LEASE_SEC) -> dict | None:
        """Атомарно взять следующую готовую задачу (или None).

        M1: ставит worker_id, lease_until=now+lease_sec, attempt=COALESCE(attempt,0)+1.
        RETURNING * сохранён — возвращается полная строка (включая новые колонки).
        """
        ts = now()
        lease = _lease_deadline(lease_sec)
        with _connect(self.db_path) as con:
            row = con.execute(
                "UPDATE task_queue SET status='in_progress', started_at=COALESCE(started_at,?), "
                "updated_at=?, worker_id=?, lease_until=?, attempt=COALESCE(attempt,0)+1 "
                "WHERE id=(SELECT id FROM v_next_runnable LIMIT 1) RETURNING *",
                (ts, ts, worker_id, lease)).fetchone()
            if row is None:
                return None
            task = dict(row)
            self._log(con, task["id"], "start", {
                "event": "claim", "worker_id": worker_id, "lease_sec": int(lease_sec),
                "attempt": task.get("attempt"),
                "level": task["level"],
                "level_opts": json.loads(task["level_opts"] or "{}")})
            self._engine_event(con, task["id"], worker_id, "claim",
                               {"lease_until": lease, "attempt": task.get("attempt")})
            con.commit()
            return task

    def claim_task(self, task_id: int, worker_id: str | None = None,
                   lease_sec: int = DEFAULT_LEASE_SEC) -> dict | None:
        """M1 (сверх ТЗ, для стыка с UI-мостом): атомарный claim КОНКРЕТНОЙ задачи по id.

        Семантика lease/attempt та же, что у claim_next(); берутся только 'wait'/'new'.
        Возвращает dict строки либо None (задача уже взята/терминальна/не найдена).
        Примечание: scheduled_at здесь НЕ проверяется (окно готовности — забота диспетчера M2/M3).
        """
        ts = now()
        lease = _lease_deadline(lease_sec)
        with _connect(self.db_path) as con:
            row = con.execute(
                "UPDATE task_queue SET status='in_progress', started_at=COALESCE(started_at,?), "
                "updated_at=?, worker_id=?, lease_until=?, attempt=COALESCE(attempt,0)+1 "
                "WHERE id=? AND status IN ('wait','new') RETURNING *",
                (ts, ts, worker_id, lease, int(task_id))).fetchone()
            if row is None:
                return None
            task = dict(row)
            self._log(con, task["id"], "start", {
                "event": "claim", "worker_id": worker_id, "lease_sec": int(lease_sec),
                "attempt": task.get("attempt"), "by_id": True,
                "level": task["level"],
                "level_opts": json.loads(task["level_opts"] or "{}")})
            self._engine_event(con, task["id"], worker_id, "claim",
                               {"lease_until": lease, "attempt": task.get("attempt"), "by_id": True})
            con.commit()
            return task

    def renew_lease(self, task_id: int, worker_id: str | None = None,
                    lease_sec: int = DEFAULT_LEASE_SEC) -> bool:
        """Продлить аренду. True — аренда наша и продлена; False — аренда утеряна.

        UPDATE ... WHERE id=? AND worker_id=? AND status='in_progress' -> rowcount==1.
        worker_id=None трактуется как «аренда без владельца» (worker_id IS NULL).
        """
        lease = _lease_deadline(lease_sec)
        with _connect(self.db_path) as con:
            if worker_id is None:
                cur = con.execute(
                    "UPDATE task_queue SET lease_until=?, updated_at=? "
                    "WHERE id=? AND worker_id IS NULL AND status='in_progress'",
                    (lease, now(), int(task_id)))
            else:
                cur = con.execute(
                    "UPDATE task_queue SET lease_until=?, updated_at=? "
                    "WHERE id=? AND worker_id=? AND status='in_progress'",
                    (lease, now(), int(task_id), worker_id))
            ok = (cur.rowcount == 1)
            if ok:
                self._engine_event(con, int(task_id), worker_id, "renew_lease",
                                   {"lease_until": lease})
            con.commit()
            return ok

    def reap_expired(self, now_iso: str | None = None) -> list[dict]:
        """M1: вернуть в 'new' задачи in_progress с истёкшим lease (упавший процесс/поток).

        Берутся ТОЛЬКО status='in_progress' AND lease_until IS NOT NULL AND lease_until < now.
        Задачи с lease_until IS NULL (наследие 0.5.x) НЕ трогаются.
        Возвращает список снятых задач (dict — состояние ДО сброса: worker_id/lease_until/attempt).
        """
        ts = now_iso or now()
        reaped: list[dict] = []
        with _connect(self.db_path) as con:
            rows = con.execute(
                "SELECT * FROM task_queue WHERE status='in_progress' "
                "AND lease_until IS NOT NULL AND lease_until < ? ORDER BY id", (ts,)).fetchall()
            for r in rows:
                t = dict(r)
                cur = con.execute(
                    "UPDATE task_queue SET status='new', worker_id=NULL, lease_until=NULL, "
                    "updated_at=? WHERE id=? AND status='in_progress'", (ts, t["id"]))
                if cur.rowcount != 1:
                    continue
                self._log(con, t["id"], "error", {
                    "event": "lease_expired", "worker_id": t.get("worker_id"),
                    "lease_until": t.get("lease_until"), "attempt": t.get("attempt")})
                self._engine_event(con, t["id"], t.get("worker_id"), "lease_expired",
                                   {"lease_until": t.get("lease_until"),
                                    "attempt": t.get("attempt")})
                t["reaped_at"] = ts
                reaped.append(t)
            con.commit()
        return reaped

    def finish(self, task_id: int, status: str, result_tail: str | None = None,
               error: str | None = None, note: dict | None = None) -> bool:
        """M1: ЕДИНАЯ точка технического финала задачи (done|failed|canceled).

        Ставит finished_at, result_tail (COALESCE — не затирает уже записанный итог),
        error, lease_until=NULL, worker_id=NULL. Пишет task_runs(kind='finish'|'error').
        НЕ трогает close_confirmed и human_request — это гейт человека (propose_close/confirm_close).
        Идемпотентность: если задача уже терминальная (или не найдена) -> False, ничего не меняет.
        """
        if status not in FINISH_STATUSES:
            raise ValueError(f"status must be one of {FINISH_STATUSES}")
        ts = now()
        with _connect(self.db_path) as con:
            cur = con.execute(
                "UPDATE task_queue SET status=?, finished_at=?, "
                "result_tail=COALESCE(?, result_tail), error=?, "
                "lease_until=NULL, worker_id=NULL, updated_at=? "
                "WHERE id=? AND status NOT IN ('done','failed','canceled')",
                (status, ts, result_tail, error, ts, int(task_id)))
            if cur.rowcount != 1:
                con.commit()
                return False
            kind = "finish" if status == "done" else "error"
            payload = {"event": "finish", "status": status,
                       "result_tail": (result_tail or "")[:500],
                       "error": (error or "")[:500]}
            if note:
                payload["note"] = note
            self._log(con, int(task_id), kind, payload)
            self._engine_event(con, int(task_id), None, "finish",
                               {"status": status, "error": (error or "")[:300]})
            con.commit()
            return True

    def pause(self, task_id: int, pause: bool = True) -> bool:
        """0.9.1 (HR 2deffcc6): пауза задачи человеком.

        pause=True  : wait/new -> 'paused' (статус вне v_next_runnable: диспетчер не берёт).
        pause=False : 'paused' -> 'new' (возобновление; приоритет/расписание не трогаем).
        Терминальные (done/failed/canceled) и чужие статусы не трогаем -> False.
        """
        try:
            tid = int(task_id)
        except (TypeError, ValueError):
            return False
        with _connect(self.db_path) as con:
            if pause:
                cur = con.execute(
                    "UPDATE task_queue SET status='paused', updated_at=? "
                    "WHERE id=? AND status IN ('wait','new')",
                    (now(), tid))
            else:
                cur = con.execute(
                    "UPDATE task_queue SET status='new', updated_at=? "
                    "WHERE id=? AND status='paused'",
                    (now(), tid))
            ok = (cur.rowcount == 1)
            if ok:
                self._log(con, tid, "info",
                          {"event": "paused" if pause else "resumed", "by": "user"})
                con.commit()
            return ok

    def cancel(self, task_id: int, reason: str = "") -> bool:
        """M1: отмена задачи. Через finish(..., 'canceled') + заметка в coordination.

        Терминальные задачи не отменяются (вернёт False).
        """
        ok = self.finish(task_id, "canceled", error=(reason or None),
                         note={"event": "cancel", "reason": (reason or "")[:300]})
        if not ok:
            return False
        with _connect(self.db_path) as con:
            con.execute(
                "INSERT INTO coordination(agent,topic,action,payload,ts) VALUES(?,?,?,?,?)",
                (self.agent, f"task:{int(task_id)}", "cancel",
                 _j({"reason": (reason or "")[:300]}), now()))
            con.commit()
        return True

    def fail(self, task_id: int, error: str) -> None:
        """Backward-compat 0.5.x: технический провал задачи. Обёртка над finish(...,'failed')."""
        self.finish(task_id, "failed", error=(error or "")[:1000], note={"event": "fail"})

    def heartbeat(self, task_id: int, cost_rub: float = 0.0, elapsed_sec: int = 0) -> None:
        with _connect(self.db_path) as con:
            con.execute("UPDATE task_queue SET cost_rub=cost_rub+?, elapsed_sec=elapsed_sec+?, updated_at=? "
                        "WHERE id=?", (float(cost_rub), int(elapsed_sec), now(), task_id))
            con.commit()

    def budget_exceeded(self, task_id: int) -> str | None:
        with _connect(self.db_path) as con:
            r = con.execute("SELECT max_cost_rub,max_minutes,cost_rub,elapsed_sec FROM task_queue "
                            "WHERE id=?", (task_id,)).fetchone()
        if r is None:
            return "task_not_found"
        if r["max_cost_rub"] is not None and r["cost_rub"] >= r["max_cost_rub"]:
            return f"cost {r['cost_rub']:.2f} >= limit {r['max_cost_rub']:.2f}"
        if r["max_minutes"] is not None and r["elapsed_sec"] >= r["max_minutes"] * 60:
            return f"elapsed {r['elapsed_sec']}s >= limit {r['max_minutes']}min"
        return None

    # ---------- закрытие только человеком ------------------------------
    def propose_close(self, task_id: int, summary: str) -> int:
        """Агент предлагает закрыть задачу. done наступит ТОЛЬКО после confirm_close()."""
        with _connect(self.db_path) as con:
            cur = con.execute(
                "INSERT INTO human_request(task_id,status,quest,kind,created_at) "
                "VALUES(?,'wait',?,'confirm_close',?)", (task_id, summary, now()))
            rid = int(cur.lastrowid)
            con.execute("UPDATE task_queue SET status='need_confirm_close', result_tail=?, updated_at=? "
                        "WHERE id=?", (summary, now(), task_id))
            self._log(con, task_id, "info", {"event": "propose_close", "request_id": rid})
            con.commit()
            return rid

    def confirm_close(self, task_id: int, decided_by: str = "user", ok: bool = True,
                      note: str = "") -> bool:
        with _connect(self.db_path) as con:
            r = con.execute("SELECT status FROM task_queue WHERE id=?", (task_id,)).fetchone()
            if r is None:
                return False
            status = "done" if ok else "in_progress"
            con.execute("UPDATE task_queue SET status=?, close_confirmed=1, finished_at=?, updated_at=? "
                        "WHERE id=?", (status, now() if ok else None, now(), task_id))
            con.execute("UPDATE human_request SET status='answered', human_response=?, answered_at=? "
                        "WHERE task_id=? AND kind='confirm_close' AND status='wait'", (note, now(), task_id))
            self._log(con, task_id, "finish", {"event": "confirmed", "ok": ok, "by": decided_by})
            con.commit()
            return True

    # ---------- вопросы человеку ---------------------------------------
    def ask_human(self, task_id: int, question: str, kind: str = "question") -> int:
        with _connect(self.db_path) as con:
            cur = con.execute("INSERT INTO human_request(task_id,status,quest,kind,created_at) "
                              "VALUES(?,'wait',?,?,?)", (task_id, question, kind, now()))
            rid = int(cur.lastrowid)
            con.execute("UPDATE task_queue SET status='waiting_human', updated_at=? WHERE id=?",
                        (now(), task_id))
            self._log(con, task_id, "question", {"request_id": rid, "q": question[:300]})
            con.commit()
            return rid

    def answer_human(self, request_id: int, answer: str) -> bool:
        with _connect(self.db_path) as con:
            r = con.execute("SELECT task_id,status FROM human_request WHERE id=?", (request_id,)).fetchone()
            if r is None or r["status"] not in ("wait", "new"):
                return False
            con.execute("UPDATE human_request SET status='answered', human_response=?, answered_at=? "
                        "WHERE id=?", (answer, now(), request_id))
            if r["task_id"]:
                con.execute("UPDATE task_queue SET status='in_progress', updated_at=? "
                            "WHERE id=? AND status='waiting_human'", (now(), r["task_id"]))
                self._log(con, r["task_id"], "answer", {"request_id": request_id, "a": answer[:300]})
            con.commit()
            return True

    def pending_questions(self) -> list[dict]:
        with _connect(self.db_path) as con:
            return [dict(r) for r in con.execute(
                "SELECT id,task_id,quest,kind,created_at FROM human_request "
                "WHERE status IN ('wait','new') ORDER BY id")]

    # ---------- история ------------------------------------------------
    def history(self, task_id: int, limit: int = 200) -> list[dict]:
        with _connect(self.db_path) as con:
            return [dict(r) for r in con.execute(
                "SELECT kind,payload,ts,session_id FROM task_runs WHERE task_id=? "
                "ORDER BY id LIMIT ?", (task_id, int(limit)))]

    def record_event(self, task_id: int, name: str, ok: bool, detail: str = "") -> None:
        with _connect(self.db_path) as con:
            self._log(con, task_id, "tool", {"name": name, "ok": bool(ok), "detail": detail[:300]})
            con.commit()

    def board(self) -> list[dict]:
        with _connect(self.db_path) as con:
            return [dict(r) for r in con.execute("SELECT * FROM v_task_board ORDER BY id DESC")]

    # ---------- сон / живость (п.6) ------------------------------------
    def has_open_work(self) -> bool:
        with _connect(self.db_path) as con:
            n = con.execute("SELECT COUNT(*) c FROM task_queue WHERE status IN "
                            "('wait','new','in_progress','waiting_human','need_confirm_close')").fetchone()["c"]
            q = con.execute("SELECT COUNT(*) c FROM human_request WHERE status IN ('wait','new')").fetchone()["c"]
        return bool(n or q)

    def sleep_until(self, minutes: int, reason: str = "") -> dict:
        """Уйти в сон. ПУСТОТА — единственное основание (иначе refuse, как sleep.py в рою)."""
        if self.has_open_work():
            return {"ok": False, "reason": "open_work_exists"}
        wake = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + minutes * 60))
        with _connect(self.db_path) as con:
            con.execute("UPDATE sleep_state SET sleeping=1, wake_at=?, need_work=0, reason=?, updated_at=? "
                        "WHERE id=1", (wake, reason[:300], now()))
            con.execute("INSERT INTO lives(agent_name,last_heartbeat_at,note) VALUES(?,?,?) "
                        "ON CONFLICT(agent_name) DO UPDATE SET last_heartbeat_at=excluded.last_heartbeat_at, "
                        "note=excluded.note", (self.agent, now(), f"sleep until {wake}"))
            con.commit()
        return {"ok": True, "wake_at": wake}

    def wake(self, need_work: bool = True) -> dict:
        with _connect(self.db_path) as con:
            con.execute("UPDATE sleep_state SET sleeping=0, wake_at=NULL, need_work=?, updated_at=? WHERE id=1",
                        (1 if need_work else 0, now()))
            con.commit()
        return {"ok": True, "need_work": need_work}

    def should_sleep(self) -> bool:
        with _connect(self.db_path) as con:
            s = con.execute("SELECT sleeping,wake_at,need_work FROM sleep_state WHERE id=1").fetchone()
        if s is None:
            return not self.has_open_work()
        if s["need_work"]:
            return False
        if s["sleeping"] and s["wake_at"]:
            return s["wake_at"] > now()
        return not self.has_open_work()

    def heartbeat_alive(self) -> None:
        with _connect(self.db_path) as con:
            con.execute("INSERT INTO lives(agent_name,last_heartbeat_at,note) VALUES(?,?,?) "
                        "ON CONFLICT(agent_name) DO UPDATE SET last_heartbeat_at=excluded.last_heartbeat_at, "
                        "restart_count=lives.restart_count", (self.agent, now(), "alive"))
            con.commit()

    # ---------- внутренний ---------------------------------------------
    def _log(self, con: sqlite3.Connection, task_id: int, kind: str, payload: dict) -> None:
        con.execute("INSERT INTO task_runs(task_id,kind,payload,ts) VALUES(?,?,?,?)",
                    (task_id, kind, _j(payload), now()))

    def _engine_event(self, con: sqlite3.Connection, task_id: int | None, worker_id: str | None,
                      kind: str, payload: dict) -> None:
        """M1: журнал движка (таблица engine_events из schema_v3.sql).

        Best-effort: если БД ещё не мигрирована на v3 (таблицы нет) — молча пропускаем,
        чтобы kg_queue.py оставался работоспособен на схеме v2.
        """
        try:
            con.execute("INSERT INTO engine_events(ts,task_id,worker_id,kind,payload) "
                        "VALUES(?,?,?,?,?)", (now(), task_id, worker_id, kind, _j(payload)))
        except sqlite3.OperationalError:
            pass
