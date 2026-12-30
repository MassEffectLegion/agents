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
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone

LEVELS = ("basic", "mid", "high")
OPEN_STATUSES = ("wait", "new", "in_progress", "waiting_human", "need_confirm_close")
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
        # M4 (0.8.0, f32c37c9): self-heal схемы движка — идемпотентные ADD COLUMN
        # (worker_id/lease_until/attempt/max_attempts/role/logic/depends_on/retry_after),
        # таблицы engine_events/worker_jobs/sleep_state и вьюха v_next_runnable_v5.
        # Best-effort: любая ошибка DDL НЕ валит очередь (read-only база и т.п.).
        self._ensure_engine_schema()


    # ================= M4 (0.8.0, f32c37c9): self-heal + M3-retry ============
    _HEALED: set = set()   # db_path, где self-heal уже прошёл в этом процессе

    @staticmethod
    def _int_or(v, default: int) -> int:
        try:
            return int(v)
        except (TypeError, ValueError):
            return int(default)

    def _has_col(self, con, col: str) -> bool:
        try:
            rows = con.execute("PRAGMA table_info(task_queue)").fetchall()
        except sqlite3.Error:
            return False
        return any(r[1] == col for r in rows)

    def _ensure_engine_schema(self) -> None:
        """Идемпотентное приведение схемы task_queue к v6 (M4). Без DROP чужих объектов.

        Создаёт только: аддитивные колонки, engine_events/worker_jobs/sleep_state
        (IF NOT EXISTS, DDL как schema_v2/v3), СВОЮ вьюху v_next_runnable_v5
        (v_next_runnable из v2 не трогается) и маркер schema_meta.engine_schema='6'.
        0.9.21 fix6 (D): +таблица task_claims (кто прочитал / кто взял задачу,
        «кто на задаче» — как в HTQ readers/claimed_by) + колонка task_queue.min_agents
        (1..5). Маркер '6': БД с маркером '5' докатываются аддитивно (таблица+колонка).
        """
        if self.db_path in Queue._HEALED:
            return
        con = None
        try:
            con = _connect(self.db_path)
            # быстрый выход: маркер уже стоит
            # 0.9.21 fix6 (D): v6 — маркер '6'; маркер '5' докатывается, если
            # task_claims уже создан (частичный прогон v6); иначе — полный DDL ниже.
            try:
                r = con.execute(
                    "SELECT value FROM schema_meta WHERE key='engine_schema'").fetchone()
                if r is not None and str(r[0]) == "6":
                    Queue._HEALED.add(self.db_path)
                    return
                if r is not None and str(r[0]) == "5":
                    has_tc = con.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='task_claims'").fetchone()
                    if has_tc is not None:
                        # v5-БД с task_claims = v6 фактически (частичный докат)
                        Queue._HEALED.add(self.db_path)
                        return
            except sqlite3.Error:
                pass  # schema_meta может не существовать (база v1) — продолжаем
            cols = {r[1] for r in con.execute("PRAGMA table_info(task_queue)").fetchall()}
            if not cols:
                return  # task_queue ещё нет (Store-бутстрап поднимет позже; не кэшируем)
            ADD = (
                ("worker_id", "TEXT"),
                ("lease_until", "TEXT"),
                ("attempt", "INTEGER NOT NULL DEFAULT 0"),
                ("max_attempts", "INTEGER NOT NULL DEFAULT 3"),
                ("role", "TEXT"),
                ("logic", "TEXT"),
                ("depends_on", "TEXT"),
                ("retry_after", "TEXT"),
                # 0.9.17 P8-бэк: навык задачи (skills/<name>/SKILL.md | legacy yaml)
                ("skill", "TEXT"),
                # 0.9.21 fix6 (D): минимум агентов на задачу (1..5; UI select)
                ("min_agents", "INTEGER NOT NULL DEFAULT 1"),
            )
            for name, decl in ADD:
                if name not in cols:
                    try:
                        con.execute("ALTER TABLE task_queue ADD COLUMN %s %s"
                                    % (name, decl))
                    except sqlite3.OperationalError:
                        pass  # колонку добавил параллельный процесс/старая миграция
            for ddl in (
                """CREATE TABLE IF NOT EXISTS engine_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
                        task_id INTEGER,
                        worker_id TEXT,
                        kind TEXT NOT NULL,
                        payload TEXT NOT NULL DEFAULT '{}'
                   )""",
                """CREATE TABLE IF NOT EXISTS sleep_state (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        sleeping INTEGER NOT NULL DEFAULT 0,
                        wake_at TEXT,
                        need_work INTEGER NOT NULL DEFAULT 0,
                        reason TEXT,
                        updated_at TEXT NOT NULL DEFAULT
                            (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
                   )""",
                "CREATE INDEX IF NOT EXISTS idx_tq_lease ON task_queue (status, lease_until)",
                "CREATE INDEX IF NOT EXISTS idx_tq_worker ON task_queue (worker_id, status)",
                "CREATE INDEX IF NOT EXISTS idx_ee_task ON engine_events (task_id, id)",
                "CREATE INDEX IF NOT EXISTS idx_ee_kind ON engine_events (kind, id DESC)",
                # 0.9.21 fix6 (D): «кто на задаче» — пометки агентов (аналог
                # HTQ readers/claimed_by): read_at = увидел, claimed_at = работает.
                """CREATE TABLE IF NOT EXISTS task_claims (
                        task_id INTEGER NOT NULL,
                        agent TEXT NOT NULL,
                        read_at TEXT,
                        claimed_at TEXT,
                        PRIMARY KEY (task_id, agent))""",
                "CREATE INDEX IF NOT EXISTS idx_tcl_task ON task_claims (task_id)",
                "INSERT OR IGNORE INTO sleep_state (id) VALUES (1)",
            ):
                try:
                    con.execute(ddl)
                except sqlite3.OperationalError:
                    pass
            # вьюха v5: retry_after-окно + depends_on-гейт (дети ждут done родителей)
            if {"retry_after", "depends_on"} <= {
                    r[1] for r in con.execute("PRAGMA table_info(task_queue)").fetchall()}:
                con.execute("DROP VIEW IF EXISTS v_next_runnable_v5")
                con.execute(
                    "CREATE VIEW v_next_runnable_v5 AS "
                    "SELECT t.id, t.title, t.level, t.priority, t.scheduled_at, "
                    "       t.session_id, t.level_opts "
                    "FROM task_queue t "
                    "WHERE t.status IN ('wait','new') "
                    "AND (t.scheduled_at IS NULL OR t.scheduled_at <= "
                    "     strftime('%Y-%m-%dT%H:%M:%f+00:00','now')) "
                    "AND (t.retry_after IS NULL OR t.retry_after <= "
                    "     strftime('%Y-%m-%dT%H:%M:%f+00:00','now')) "
                    "AND (t.depends_on IS NULL OR NOT EXISTS ("
                    "     SELECT 1 FROM task_queue d "
                    "     WHERE instr(t.depends_on, '\"' || d.id || '\"') > 0 "
                    "     AND d.status NOT IN ('done'))) "
                    "ORDER BY t.priority ASC, t.scheduled_at ASC NULLS FIRST, t.id ASC")
                try:
                    con.execute(
                        "INSERT INTO schema_meta(key,value) VALUES('engine_schema','6') "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
                except sqlite3.Error:
                    try:
                        con.execute("INSERT INTO schema_meta(key,value) "
                                    "VALUES('engine_schema','6')")
                    except sqlite3.Error:
                        pass
            con.commit()
            Queue._HEALED.add(self.db_path)
        except Exception:  # noqa: BLE001 — self-heal никогда не валит очередь
            try:
                if con is not None:
                    con.rollback()
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                if con is not None:
                    con.close()
            except Exception:  # noqa: BLE001
                pass

    def _claim_view(self, con) -> str:
        """M4: вьюха claim-фильтра — v5 (retry_after+depends_on), если self-heal создал."""
        try:
            r = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='view' "
                "AND name='v_next_runnable_v5'").fetchone()
            if r is not None:
                return "v_next_runnable_v5"
        except sqlite3.Error:
            pass
        return "v_next_runnable"

    def mark_failed(self, task_id: int, error: str = "",
                    backoff_base: float = 5.0) -> dict:
        """M3: провал ПОПЫТКИ (не задачи).

        attempt < max_attempts -> статус 'new' + retry_after = now + base*2^(attempt-1)
        (экспоненциальный backoff, потолок 120с); задача вернётся в работу сама
        (вьюха v5 пропускает задачи с истёкшим retry_after).
        attempt >= max_attempts -> финальный failed (как finish('failed')).
        """
        ts = now()
        try:
            con = _connect(self.db_path)
            r = con.execute(
                "SELECT attempt, max_attempts FROM task_queue "
                "WHERE id=? AND status='in_progress'", (int(task_id),)).fetchone()
            if r is None:
                con.commit()
                return {"ok": False, "reason": "not_in_progress"}
            attempt = self._int_or(r["attempt"], 0)
            max_a = self._int_or(r["max_attempts"], 3)
            if max_a <= 0 or attempt < max_a:
                delay = min(120.0, float(backoff_base or 5.0)
                            * (2 ** max(0, attempt - 1))) if max_a > 0 else 0.0
                ra = _iso(datetime.now(timezone.utc) + timedelta(seconds=delay))
                cur = con.execute(
                    "UPDATE task_queue SET status='new', worker_id=NULL, lease_until=NULL, "
                    "retry_after=?, updated_at=? WHERE id=? AND status='in_progress'",
                    (ra, ts, int(task_id)))
                if cur.rowcount == 1:
                    self._log(con, int(task_id), "error",
                              {"event": "retry_scheduled", "attempt": attempt,
                               "max_attempts": max_a, "retry_after": ra,
                               "error": (error or "")[:300]})
                    self._engine_event(con, int(task_id), None, "retry_scheduled",
                                       {"attempt": attempt, "max_attempts": max_a,
                                        "retry_after": ra})
                    con.commit()
                    return {"ok": True, "retried": True,
                            "next_attempt": attempt + 1, "retry_after": ra,
                            "delay_sec": delay}
                con.commit()
                return {"ok": False, "reason": "claim_race"}
            cur = con.execute(
                "UPDATE task_queue SET status='failed', finished_at=?, error=?, "
                "worker_id=NULL, lease_until=NULL, updated_at=? "
                "WHERE id=? AND status='in_progress'",
                (ts, (error or "")[:1000], ts, int(task_id)))
            if cur.rowcount == 1:
                self._log(con, int(task_id), "error",
                          {"event": "finish", "status": "failed", "exhausted": True,
                           "error": (error or "")[:500]})
                self._engine_event(con, int(task_id), None, "finish",
                                   {"status": "failed", "exhausted": True,
                                    "error": (error or "")[:300]})
                con.commit()
                return {"ok": True, "retried": False, "final": True}
            con.commit()
            return {"ok": False, "reason": "claim_race"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": "%s: %s" % (type(exc).__name__, exc)}
    # ================= /M4 ===================================================

    # ---------- очередь -------------------------------------------------
    def enqueue(self, title: str, prompt: str, level: str = "basic", priority: int = 5,
                scheduled_at: str | None = None, level_opts: dict | None = None,
                max_cost_rub: float | None = None, max_minutes: int | None = None,
                role: str | None = None, logic: str | None = None,
                skill: str | None = None, min_agents: int | None = None) -> int:
        """0.6.1 (079a96cf): +role/logic (R5/R6).
        0.9.21 fix6 (D): +min_agents (1..5) — минимум агентов на задачу:
        старт-гейт диспетчера + «кто на задаче» на доске. None = не менять.

        ВКЛЮЧАЕТСЯ в INSERT только при не-None — на схеме v3 (колонок нет)
        поведение прежнее (t22: test_dispatcher_m2 не ломается).
        """
        if level not in LEVELS:
            raise ValueError(f"level must be one of {LEVELS}")
        # 0.9.14 п.7 (HR 2ad4c479): название задачи опционально — заполняет агент
        # при старте (первая строка prompt). Обязателен только prompt.
        if not prompt.strip():
            raise ValueError("prompt is required")
        _title = title.strip()
        if not _title:
            _title = (prompt.strip().split("\n")[0][:60]).strip() or "задача без названия"
        with _connect(self.db_path) as con:
            cols = ["title", "prompt", "level", "priority", "scheduled_at",
                    "level_opts", "max_cost_rub", "max_minutes", "created_at",
                    "updated_at"]
            vals: list = [_title, prompt.strip(), level, int(priority),
                          scheduled_at, _j(level_opts or {}), max_cost_rub,
                          max_minutes, now(), now()]
            if role is not None:
                cols.append("role"); vals.append(str(role))
            if logic is not None:
                cols.append("logic"); vals.append(str(logic))
            # 0.9.17 P8-бэк: навык задачи — только при не-None (старая схема
            # без колонки skill: поведение прежнее, как у role/logic).
            if skill is not None and str(skill).strip():
                cols.append("skill"); vals.append(str(skill).strip())
            # 0.9.21 fix6 (D): min_agents 1..5 (мусор/вне диапазона -> 1)
            if min_agents is not None:
                try:
                    _n = int(min_agents)
                except (TypeError, ValueError):
                    _n = 1
                cols.append("min_agents"); vals.append(_n if _n in (1, 2, 3, 4, 5) else 1)
            cur = con.execute(
                "INSERT INTO task_queue(%s) VALUES(%s)"
                % (",".join(cols), ",".join("?" for _ in cols)), vals)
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
                "WHERE id=(SELECT id FROM %s LIMIT 1) RETURNING *"
                % self._claim_view(con),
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
                # M3/M4: задачи, исчерпавшие попытки (attempt >= max_attempts > 0),
                # НЕ возвращаются в 'new' (иначе бесконечный retry) — финал 'failed'.
                if (self._has_col(con, "attempt") and self._has_col(con, "max_attempts")
                        and self._int_or(t.get("max_attempts"), 3) > 0
                        and self._int_or(t.get("attempt"), 0)
                        >= self._int_or(t.get("max_attempts"), 3)):
                    cur = con.execute(
                        "UPDATE task_queue SET status='failed', finished_at=?, error=?, "
                        "worker_id=NULL, lease_until=NULL, updated_at=? "
                        "WHERE id=? AND status='in_progress'",
                        (ts, "lease_expired_max_attempts", ts, t["id"]))
                    if cur.rowcount == 1:
                        self._log(con, t["id"], "error",
                                  {"event": "finish", "status": "failed",
                                   "error": "lease_expired_max_attempts",
                                   "attempt": t.get("attempt")})
                        self._engine_event(con, t["id"], t.get("worker_id"), "finish",
                                           {"status": "failed",
                                            "reason": "lease_expired_max_attempts"})
                        t["finalized"] = "failed"
                        t["reaped_at"] = ts
                        reaped.append(t)
                    continue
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

    def lease_expired(self) -> list[dict]:
        """0.9.19 FIX-4 (c): read-only — задачи in_progress с истёкшим lease.

        Для UI-маркера (agent_tab._js_task_view): человек видит «⚠ lease истёк»
        до того, как reaper вернёт задачу в очередь (следующий тик).
        """
        ts = now()
        with _connect(self.db_path) as con:
            rows = con.execute(
                "SELECT id, title, worker_id, lease_until, attempt "
                "FROM task_queue WHERE status='in_progress' "
                "AND lease_until IS NOT NULL AND lease_until < ? ORDER BY id",
                (ts,)).fetchall()
        return [dict(r) for r in rows]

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
    # ---------- 0.6.1: расход задачи (R6, read-only «потрачено») ----------
    def add_usage(self, task_id, steps: int = 0, tokens: int = 0,
                  cost_rub: float = 0.0, elapsed_sec: int = 0) -> None:
        """Инкремент task_usage (best-effort; ON CONFLICT, sqlite >= 3.24)."""
        try:
            with _connect(self.db_path) as con:
                con.execute(
                    "INSERT INTO task_usage(task_id, steps_used, tokens_used, "
                    "cost_rub, elapsed_sec, updated_at) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(task_id) DO UPDATE SET "
                    "steps_used=steps_used+excluded.steps_used, "
                    "tokens_used=tokens_used+excluded.tokens_used, "
                    "cost_rub=cost_rub+excluded.cost_rub, "
                    "elapsed_sec=elapsed_sec+excluded.elapsed_sec, "
                    "updated_at=excluded.updated_at",
                    (int(task_id), int(steps or 0), int(tokens or 0),
                     float(cost_rub or 0.0), int(elapsed_sec or 0), now()))
                con.commit()
        except Exception:  # noqa: BLE001 — расход не ломает исполнение
            pass

    def usage_of(self, task_id) -> dict:
        """-> {'steps_used': n, 'tokens_used': n} (0.6.1; при отсутствии таблицы -> zeros)."""
        try:
            with _connect(self.db_path) as con:
                r = con.execute(
                    "SELECT steps_used, tokens_used FROM task_usage WHERE task_id=?",
                    (int(task_id),)).fetchone()
                if r is None:
                    return {"steps_used": 0, "tokens_used": 0}
                return {"steps_used": int(r["steps_used"] or 0),
                        "tokens_used": int(r["tokens_used"] or 0)}
        except Exception:  # noqa: BLE001
            return {"steps_used": 0, "tokens_used": 0}

    # ---------- 0.9.21 fix6 (D): «кто на задаче» (task_claims) ----------

    def _claims_all(self) -> dict:

        """{task_id: [{agent, read_at, claimed_at}, ...]} (толерантно: {})."""

        out: dict = {}

        try:

            with _connect(self.db_path) as con:

                rows = con.execute(

                    "SELECT task_id, agent, read_at, claimed_at FROM task_claims "

                    "ORDER BY COALESCE(claimed_at, read_at) ASC, agent ASC").fetchall()

            for r in rows:

                out.setdefault(int(r["task_id"]), []).append(dict(r))

        except Exception:  # noqa: BLE001 — нет таблицы (до v6) -> пусто

            pass

        return out


    def _claims_of(self, task_id) -> list:

        """Пометки одной задачи: [{agent, read_at, claimed_at}, ...]."""

        try:

            with _connect(self.db_path) as con:

                rows = con.execute(

                    "SELECT agent, read_at, claimed_at FROM task_claims WHERE task_id=? "

                    "ORDER BY COALESCE(claimed_at, read_at) ASC, agent ASC",

                    (int(task_id),)).fetchall()

            return [dict(r) for r in rows]

        except Exception:  # noqa: BLE001

            return []


    def _min_agents_of_task(self, task_id) -> int:

        """min_agents задачи (1..5) из task_queue.min_agents (иначе 1)."""

        try:

            with _connect(self.db_path) as con:

                r = con.execute("SELECT min_agents FROM task_queue WHERE id=?",

                               (int(task_id),)).fetchone()

            n = int(r[0]) if r is not None else 1

        except Exception:  # noqa: BLE001

            return 1

        return n if n in (1, 2, 3, 4, 5) else 1


    def task_claims_mark(self, task_id: int, agent: str,

                       claimed: bool = False) -> bool:

        """0.9.21 fix6 (D): пометка «прочитал» (+опц. «взял») агента по задаче.


        Идемпотентно (upsert). claimed=True ставит claimed_at, если не стоит.

        Время — now() этой БД (UTC ISO, сравнимые строки).

        """

        try:

            ag = str(agent or "").strip()[:64]

            if not ag:

                return False

            with _connect(self.db_path) as con:

                con.execute(

                    "INSERT INTO task_claims(task_id, agent, read_at) VALUES(?,?,?) "

                    "ON CONFLICT(task_id, agent) DO UPDATE SET read_at=MAX("

                    "COALESCE(task_claims.read_at, excluded.read_at), "

                    "excluded.read_at)", (int(task_id), ag, now()))

                if claimed:

                    con.execute(

                        "UPDATE task_claims SET claimed_at=COALESCE(claimed_at, ?) "

                        "WHERE task_id=? AND agent=?", (now(), int(task_id), ag))

                con.commit()

            return True

        except Exception:  # noqa: BLE001 — пометка не должна валить вызывающего

            return False


    def board_v3(self, limit: int = 200) -> list:
        """Доска из v_task_usage_board (все статусы + расход; v4). Фолбэк: board()."""
        try:
            with _connect(self.db_path) as con:
                rows = con.execute(
                    "SELECT * FROM v_task_usage_board ORDER BY priority ASC, id ASC "
                    "LIMIT ?", (int(limit or 200),)).fetchall()
                rows = [dict(r) for r in rows]
                # 0.9.12 A2 (22ab0636): вьюха v4 у существующих пользователей поднята
                # БЕЗ q.prompt -> tooltip «текста задачи» пустой. Пересоздаём СВОЮ вьюху
                # (ДДЛ идентичен v05_dev/kg/schema_v4.sql) и перечитываем.
                if rows and "prompt" not in rows[0]:
                    try:
                        con.execute("DROP VIEW IF EXISTS v_task_usage_board")
                        con.execute(
                            "CREATE VIEW v_task_usage_board AS "
                            "SELECT q.id, q.title, q.prompt, q.level, q.status, q.priority, "
                            "       q.min_agents, "
                            "       q.role, q.logic, q.worker_id, q.lease_until, q.attempt, "
                            "       q.created_at, q.started_at, q.finished_at, q.result_tail, "
                            "       q.error, "
                            "       COALESCE(u.steps_used, 0) AS steps_used, "
                            "       COALESCE(u.tokens_used, 0) AS tokens_used, "
                            "       COALESCE(u.cost_rub, q.cost_rub, 0.0) AS cost_rub, "
                            "       COALESCE(u.elapsed_sec, q.elapsed_sec, 0) AS elapsed_sec, "
                            "       (SELECT COUNT(*) FROM worker_jobs w "
                            "          WHERE w.task_id = q.id AND w.status = 'running') "
                            "         AS n_workers, "
                            "       (SELECT COUNT(*) FROM human_request h "
                            "          WHERE h.task_id = q.id AND h.status IN ('wait','new')) "
                            "         AS n_questions "
                            "FROM task_queue q LEFT JOIN task_usage u ON u.task_id = q.id")
                        con.commit()
                        rows = [dict(x) for x in con.execute(
                            "SELECT * FROM v_task_usage_board ORDER BY priority ASC, id ASC "
                            "LIMIT ?", (int(limit or 200),)).fetchall()]
                    except Exception:  # noqa: BLE001 — доска не должна падать из-за вьюхи
                        pass
                # 0.9.21 fix6 (D): «кто на задаче» + min_agents — аддитивный
                # enrichment поверх строк доски (даже если вьюха старая).
                for _r in rows:
                    try:
                        _r["min_agents"] = self._min_agents_of_task(_r["id"])
                    except Exception:  # noqa: BLE001
                        _r["min_agents"] = 1
                    try:
                        _r["claims"] = self._claims_of(_r["id"])
                    except Exception:  # noqa: BLE001
                        _r["claims"] = []
                return rows
        except Exception:  # noqa: BLE001 — нет вьюхи v4 -> обычная доска
            # 0.8.4 (70278415 R2): board() НЕ принимает limit — прежний вызов
            # self.board(limit) падал TypeError, и доска молча возвращала []
            # («очередь пуста») при живых задачах. Фолбэк без аргумента.
            try:
                return self.board()
            except Exception:  # noqa: BLE001
                return []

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
            con.execute("UPDATE task_queue SET status=?, close_confirmed=1, finished_at=?, updated_at=?, "
                        "lease_until=NULL, worker_id=NULL WHERE id=?",
                        (status, now() if ok else None, now(), task_id))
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

    # 0.9.14 п.2 (HR 2ad4c479): дополнение/вопрос к ДЕЙСТВУЮЩЕЙ задаче —
    # человек пишет прямо в сессию работающего агента (без создания новой задачи).
    # Сообщение попадает в messages(session_id, role='user', step=999); движок
    # (agent_loop._run_inner) дренчит такие сообщения перед каждым запросом к
    # модели и подмешивает их в контекст. Если сессии ещё нет — задача не
    # запущена: ok=False, reason='no_session'.
    def inject(self, task_id: int, text: str) -> dict:
        with _connect(self.db_path) as con:
            r = con.execute("SELECT id,status,session_id FROM task_queue WHERE id=?",
                            (int(task_id),)).fetchone()
            if r is None:
                return {"ok": False, "reason": "no_task"}
            sid = r["session_id"]
            if not sid:
                # fallback: последняя сессия задачи (запущена, но session_id
                # в task_queue ещё не проставлен)
                r2 = con.execute(
                    "SELECT session_id FROM task_runs WHERE task_id=? "
                    "AND session_id IS NOT NULL ORDER BY id DESC LIMIT 1",
                    (int(task_id),)).fetchone()
                sid = (r2[0] if r2 is not None else None)
            if not sid:
                return {"ok": False, "reason": "no_session",
                        "hint": "задача не запущена — сессии ещё нет"}
            t = str(text or "").strip()
            if not t:
                return {"ok": False, "reason": "empty"}
            cur = con.execute(
                "INSERT INTO messages (session_id, step, role, content, tool_calls, created_at) "
                "VALUES (?,?,?,?,'[]',?)",
                (sid, 999, "user", t, now()))
            msg_id = int(cur.lastrowid)
            self._log(con, int(task_id), "info", {"event": "inject", "msg_id": msg_id, "t": t[:300]})
            con.commit()
            return {"ok": True, "msg_id": msg_id, "session_id": sid,
                    "task_status": r["status"]}

    # 0.9.14 п.5 (HR 2ad4c479): участники задачи + роли (task_participants,
    # schema_v3.sql) — видимость «кто работает/ревью/координация» на доске.
    # UPSERT: повторный вызов обновляет роль того же агента. Best-effort:
    # схема v3 ещё не применена -> молча пропускаем (доска работает).
    def participants(self, task_id: int, agent: str, role: str, note: str = "") -> None:
        try:
            with _connect(self.db_path) as con:
                con.execute(
                    "INSERT INTO task_participants(task_id,agent,role,joined_at,note) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(task_id,agent) DO UPDATE SET "
                    "role=excluded.role, note=COALESCE(NULLIF(excluded.note,''),"
                    "task_participants.note)",
                    (int(task_id), str(agent or "agent")[:60],
                     str(role or "executor")[:20], now(), (note or "")[:200] or None))
                con.commit()
        except sqlite3.Error:
            pass  # нет таблицы task_participants (схема < v3) — роли не критичны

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

    # 0.9.12 A3 (22ab0636): лента сессии — «чат с агентом в рамках задачи».
    # Контракт C1 для UI: messages:[{role,content,step,created_at}],
    #                     tool_events:[{name,ok,result,latency_ms,ts}].
    # Толерантно: на схеме без messages/tool_events -> пустые списки, экран не падает.
    def session_feed(self, task_id: int, limit: int = 200) -> dict:
        out = {"session_id": None, "messages": [], "tool_events": []}
        try:
            with _connect(self.db_path) as con:
                r = con.execute("SELECT session_id FROM task_queue WHERE id=?",
                                (int(task_id),)).fetchone()
                sid = (r[0] if r is not None else None)
                if not sid:
                    r2 = con.execute(
                        "SELECT session_id FROM task_runs WHERE task_id=? "
                        "AND session_id IS NOT NULL ORDER BY id DESC LIMIT 1",
                        (int(task_id),)).fetchone()
                    sid = (r2[0] if r2 is not None else None)
                out["session_id"] = sid
                if not sid:
                    return out
                out["messages"] = [dict(x) for x in con.execute(
                    "SELECT role,content,step,created_at FROM messages "
                    "WHERE session_id=? AND role IN ('user','assistant') "
                    "ORDER BY id LIMIT ?", (sid, int(limit)))]
                out["tool_events"] = [dict(x) for x in con.execute(
                    "SELECT name,ok,result,latency_ms,ts FROM tool_events "
                    "WHERE session_id=? ORDER BY id LIMIT ?", (sid, int(limit)))]
        except Exception:  # noqa: BLE001
            pass
        return out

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

    # ================= 0.9.0 s5a_backlog_archive (key_alfa, GO 27.12 71aa00f8) ====
    BACKLOG_STATUS = "backlog"
    BACKLOG_STATUSES = ("backlog",)
    BOARD_MODEL_STATUSES = ("wait", "new", "in_progress", "waiting_human",
                            "need_confirm_close", "done", "failed", "canceled")

    # ---------- 0.9.0: přidavné колонки backlog/source (schema v5.1, self-heal) ----
    def _ensure_backlog_schema(self, con) -> None:
        """Идемпотентно добавляет колонки backlog/source в task_queue (аддитивно).

        istoriya: t22-совместимость — старые процессы игнорируют колонки.
        """
        cols = {r[1] for r in con.execute("PRAGMA table_info(task_queue)").fetchall()}
        for name, decl in (("backlog_created_at", "TEXT"), ("backlog_source", "TEXT"),
                           ("moved_from_backlog", "INTEGER DEFAULT 0")):
            if name not in cols:
                try:
                    con.execute("ALTER TABLE task_queue ADD COLUMN %s %s" % (name, decl))
                except sqlite3.OperationalError:
                    pass

    def backlog_pool(self, limit: int = 200) -> list:
        """Беклог: общий пул задач (накинутых агентами и человеком), ready к переводу в доску."""
        with _connect(self.db_path) as con:
            self._ensure_backlog_schema(con)
            cols = {r[1] for r in con.execute("PRAGMA table_info(task_queue)").fetchall()}
            sel = "id,title,level,priority,status,created_at,updated_at"
            if "backlog_source" in cols:
                sel += ",backlog_source,backlog_created_at"
            else:
                sel += ",NULL AS backlog_source,NULL AS backlog_created_at"
            rows = con.execute(
                "SELECT %s FROM task_queue WHERE status='backlog' "
                "ORDER BY priority ASC, id ASC LIMIT ?" % sel,
                (int(limit),)).fetchall()
            return [dict(r) for r in rows]

    def backlog_add(self, title: str, prompt: str, source: str = "human",
                    level: str = "basic", priority: int = 5,
                    level_opts: dict | None = None) -> int:
        """Закинуть задачу в БЕКЛОГ (общий пул: source='human'|'agent:<имя>').

        Задача создаётся со status='backlog' — НЕ попадает в доску и НЕ claim-ится
        воркерами, пока человек/агент не переведёт её в работу (backlog_to_board).
        """
        if level not in LEVELS:
            raise ValueError(f"level must be one of {LEVELS}")
        if not title.strip() or not prompt.strip():
            raise ValueError("title and prompt are required")
        tid = self.enqueue(title, prompt, level=level, priority=priority,
                           level_opts=level_opts)
        with _connect(self.db_path) as con:
            cols = {r[1] for r in con.execute("PRAGMA table_info(task_queue)").fetchall()}
            sets = ["status='backlog'", "updated_at=?"]
            vals: list = [now()]
            if "backlog_source" in cols:
                sets.append("backlog_source=?")
                vals.append(str(source or "human")[:64])
                sets.append("backlog_created_at=?")
                vals.append(now())
            elif "backlog_created_at" not in cols:
                # старый task_queue без колонок — помечаем через task_runs (best-effort)
                pass
            vals.append(int(tid))
            con.execute("UPDATE task_queue SET %s WHERE id=?" % ",".join(sets), vals)
            self._log(con, int(tid), "info",
                      {"event": "backlog_add", "source": str(source or "human")[:64]})
            con.commit()
        return tid

    def backlog_to_board(self, task_id: int) -> bool:
        """Перевести задачу из беклога в ДОСКУ (status='new' -> доступна claim_next)."""
        tid = int(task_id)
        with _connect(self.db_path) as con:
            cols = {r[1] for r in con.execute("PRAGMA table_info(task_queue)").fetchall()}
            sets = ["status='new'", "updated_at=?", "scheduled_at=NULL"]
            vals: list = [now()]
            if "moved_from_backlog" in cols:
                sets.append("moved_from_backlog=1")
            vals.append(tid)
            cur = con.execute(
                "UPDATE task_queue SET %s WHERE id=? AND status='backlog'" % ",".join(sets),
                vals)
            if cur.rowcount != 1:
                con.commit()
                return False
            self._log(con, tid, "info", {"event": "backlog_to_board"})
            con.commit()
            return True

    def archive_list(self, limit: int = 200, period: str | None = None) -> list:
        """Архив: выполненные/отменённые задачи + human_request старше суток (вид истории «что сделано за период»).

        period: 'YYYY-MM' — фильтр по finished_at/created_at. Ничего не МОВИТ fizически —
        это представление (терминальные задачи + просроченные HR), как и решено owner'ом 70278415.
        """
        cutoff = None
        if period:
            m = re.match(r"^(\d{4})-(\d{2})$", str(period))
            if m:
                cutoff = "%s-%s" % (m.group(1), m.group(2))
        out: list = []
        with _connect(self.db_path) as con:
            self._ensure_backlog_schema(con)
            try:
                sql = ("SELECT id,title,level,priority,status,created_at,updated_at,finished_at,"
                       "error,result_tail FROM task_queue "
                       "WHERE status IN ('done','failed','canceled')")
                vals: list = []
                if cutoff:
                    sql += " AND finished_at IS NOT NULL AND substr(finished_at,1,7)=?"
                    vals.append(cutoff)
                sql += " ORDER BY finished_at DESC, id DESC LIMIT ?"
                vals.append(int(limit))
                rows = con.execute(sql, tuple(vals)).fetchall()
                for r in rows:
                    d = dict(r)
                    d["kind"] = "task"
                    out.append(d)
            except sqlite3.Error:
                pass
            try:
                # 0.9.0: схема sqlite v2/v3 (quest/answered_at) или postgres-образные
                # колонки — берём SELECT * и маппим в python (без «no such column»).
                rows = con.execute(
                    "SELECT * FROM human_request WHERE status IN ('wait','new') "
                    "AND created_at < strftime('%Y-%m-%dT%H:%M:%f+00:00','now','-24 hours') "
                    "ORDER BY created_at DESC LIMIT ?", (int(limit),)).fetchall()
                for r in rows:
                    d = dict(r)
                    d["title"] = (d.get("agent_task") or d.get("quest")
                                  or d.get("agent_quest") or "HR")[:120]
                    d["finished_at"] = d.get("finished_at") or d.get("answered_at")
                    d["kind"] = "hr_stale"
                    out.append(d)
            except sqlite3.Error:
                pass
        return out

    def archive_hr(self, limit: int = 200) -> list:
        """Архив HR: выполненные/старше-суточных human_request (для вкладки «Архив»)."""
        with _connect(self.db_path) as con:
            rows = con.execute(
                "SELECT id,agent_task AS title,agent_quest,status,created_at,finished_at "
                "FROM human_request "
                "WHERE status='done' OR finished_at IS NOT NULL "
                "   OR created_at < strftime('%Y-%m-%dT%H:%M:%f+00:00','now','-24 hours') "
                "ORDER BY COALESCE(finished_at,created_at) DESC LIMIT ?",
                (int(limit),)).fetchall()
            return [dict(r) for r in rows]

    def task_view_v2(self) -> dict:
        """Единый срез экрана «Задачи» 0.9.0: board + backlog + archive-stale + вопросы/сон."""
        return {
            "board": self.board_v3(),
            "backlog": self.backlog_pool(),
            "archive_stale": self.archive_list(limit=100),
            "questions": self.pending_questions(),
            "has_open_work": self.has_open_work(),
        }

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
