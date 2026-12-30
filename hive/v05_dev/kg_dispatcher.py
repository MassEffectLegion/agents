# -*- coding: utf-8 -*-
"""kg_dispatcher.py — диспетчер задач движка hive 0.6.0 (стадия M2, задача 4077ddd8).

Назначение (спека 4077ddd8_final.md, В.1 M2 + Б engine_spec):
  * поток-тик (1-2 с): reap_expired() -> renew аренд -> дренаж событий ->
    while running < max_parallel: claim_next() -> Thread(_run_task, daemon=True);
  * max_parallel берётся из S7 (kg_settings.MODE_MAX[level][0] = 1/2/3) —
    это ПЕРВАЯ компонента (число параллельных ЗАДАЧ), вторая (0/2/4) — потолок
    worker_jobs ВНУТРИ задачи, к параллелизму задач отношения не имеет;
  * heartbeat/renew_lease — ИЗ ТАЙМЕРА ДИСПЕТЧЕРА (не из LLM-цикла): renew=False
    означает «аренда потеряна» -> stop.set(), finish НЕ пишется (задачу уже забрал reaper);
  * один общий Store на процесс (M4 — per-thread соединения — ещё не сделана):
    записи из N потоков сериализуются на Store._lock (RLock) + WAL. Это
    serialize-on-lock, а НЕ параллельная запись;
  * события всех задач дренажатся в общий кольцевой журнал (потолок max_events=2000)
    и КАЖДОЕ событие получает task_id владельца очереди — даже если сам цикл его
    не проставил (патч agent_loop_m2.patch — только для полноты).

Публичный контракт (по нему пишет UI-мост agent_api_m2.py, менять нельзя):
    Dispatcher(queue, store, api_factory, cfg=None, max_parallel=1, worker_id=None,
               lease_sec=300, tick_sec=1.0, level="basic", loop_factory=None,
               confirm_cb=None, materialize_worker_jobs=True, budget_factory=None)
    start() / stop(grace_sec=5.0) / submit(...) / cancel(task_id, reason="") /
    running_count() / snapshot() / poll(task_id=None, since_id=0, limit=500) /
    wait_idle(timeout=10.0)

Импорты: только stdlib на уровне модуля. requests/tkinter/AgentLoop — ЛЕНИВО
внутри функций (иначе тесты и headless-режим потребуют сеть/UI).
"""
from __future__ import annotations

import json
import queue as _q
import threading
import time
from datetime import datetime, timezone

__all__ = ["Dispatcher", "TaskCtx", "max_parallel_for", "MAX_EVENTS",
           "subagents_mode_for", "subagents_team_size", "team_composition",
           "subagents_plan"]

MAX_EVENTS = 2000          # потолок кольцевого журнала событий (спека Б.1.3)
DEFAULT_LEASE_SEC = 300
DEFAULT_TICK_SEC = 1.0

# --- S7: единственный источник лимитов (kg_settings), импорт ТОЛЕРАНТНЫЙ -----
try:  # pragma: no cover - зависит от раскладки пакета
    import kg_settings as _kg_settings
except Exception:  # ImportError и любые поломки модуля настроек
    _kg_settings = None

_FALLBACK_ALIASES = {"basic": "basic", "mid": "mid", "medium": "mid", "high": "high"}
_FALLBACK_MAX = {"basic": 1, "mid": 2, "high": 3}   # 1-я компонента MODE_MAX

# 0.9.20 (HTQ 19676504): мультиагентность — лимиты от СПИСКА АГЕНТОВ, не от level.
_MIN_AGENTS_CHOICES = (1, 2, 3, 4, 5)
_WORKERS_ENABLED_DEFAULT = False        # гейт воркеров (код НЕ удалён)


def _workers_enabled_gate() -> bool:
    """0.9.20: гейт воркеров. Дефолт False -> параллельные воркеры не спавним."""
    if _kg_settings is not None:
        try:
            return bool(getattr(_kg_settings, "WORKERS_ENABLED_DEFAULT", False))
        except Exception:  # noqa: BLE001
            pass
    return _WORKERS_ENABLED_DEFAULT


def _min_agents_of(row) -> int:
    """0.9.20: min_agents задачи = 1..5 (иначе 1). Никогда не бросает."""
    try:
        v = (row or {}).get("min_agents")
        n = int(v)
    except (TypeError, ValueError):
        return 1
    return n if n in _MIN_AGENTS_CHOICES else 1


def _main_agents_count() -> int:
    """0.9.20: число ВКЛЮЧЁННЫХ основных агентов (источник — agents[])."""
    if _kg_settings is not None:
        try:
            fn = getattr(_kg_settings, "max_parallel_from_agents", None)
            if callable(fn):
                return max(1, int(fn(getattr(_kg_settings, "AGENTS", None) or [])))
        except Exception:  # noqa: BLE001
            pass
    return 1


# 0.9.21 fix6 (D/d2): старт-гейт min_agents — имена агентов (enabled) + ожидание.
DEFAULT_AGENT_NAMES = ["agent-1", "agent-2", "agent-3", "agent-4", "agent-5"]
# сколько ждать остальных агентов; потом старт деградированный (как _degraded).
WAIT_TIMEOUT_SEC = 30.0

# --- 0.6.1 (079a96cf): нормализация level_opts (толерантный импорт) -----------
try:  # pragma: no cover
    import kg_level_opts as _klo
    _LEVEL_OPTS_AVAILABLE = True
except Exception:  # ImportError
    _klo = None
    _LEVEL_OPTS_AVAILABLE = False


def _norm_level_opts(level, raw):
    """-> dict ({} = legacy 0.5.3). Толерантно: модуль может отсутствовать."""
    if _LEVEL_OPTS_AVAILABLE:
        try:
            return _klo.norm_level_opts(level, raw) or {}
        except Exception:
            return {}
    return {}


def _norm_level(level) -> str:
    """'medium' -> 'mid'; неизвестное -> 'basic' (MODE_DEFAULT)."""
    lv = str(level or "").strip().lower()
    if _kg_settings is not None:
        try:
            aliases = getattr(_kg_settings, "MODE_ALIASES", None) or _FALLBACK_ALIASES
            lv = aliases.get(lv, lv)
            if lv in getattr(_kg_settings, "MODE_MAX", {}):
                return lv
        except Exception:
            pass
    lv = _FALLBACK_ALIASES.get(lv, lv)
    return lv if lv in _FALLBACK_MAX else "basic"


def max_parallel_for(level) -> int:
    """Число параллельных ЗАДАЧ для уровня: MODE_MAX[level][0] -> 1/2/3.

    Вторая компонента MODE_MAX (0/2/4) — потолок worker_jobs внутри задачи,
    НЕ число параллельных задач (спека Б.7, решение В.7 координатора).
    """
    lv = _norm_level(level)
    # 0.9.20 (HTQ 19676504): max_parallel основных = count(agents where enabled),
    # а НЕ компонента MODE_MAX уровня. level остаётся только fallback.
    if _kg_settings is not None:
        try:
            fn = getattr(_kg_settings, "max_parallel_from_agents", None)
            if callable(fn):
                return max(1, int(fn(getattr(_kg_settings, "AGENTS", None) or [])))
        except Exception:
            pass
    if _kg_settings is not None:
        try:
            mm = getattr(_kg_settings, "MODE_MAX", None) or {}
            if lv in mm:
                return max(1, int(mm[lv][0]))
        except Exception:
            pass
    return max(1, int(_FALLBACK_MAX.get(lv, 1)))


def _now_iso() -> str:
    """ISO8601 UTC фиксированной ширины — как kg_queue._iso() (сравним лексикографически)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _tail(text, limit: int = 500) -> str | None:
    if text is None:
        return None
    s = str(text)
    return s[-limit:] if len(s) > limit else s


def _is_stop_requested(exc: BaseException) -> bool:
    """StopRequested из agent_loop — без импорта модуля (ленивый контракт)."""
    return type(exc).__name__ == "StopRequested"


# виды событий, дублируемые в таблицу engine_events (журнал движка, schema_v3)
_ENGINE_KINDS = frozenset({
    "task_started", "task_finished", "task_abandoned", "lease_expired",
    "lease_lost", "cancel_requested", "engine_error", "agent_named",
})


class TaskCtx:
    """Состояние ОДНОГО запуска задачи (run), живёт в self._active[run_id].

    Ключ словаря — run_id (монотонный), а НЕ task_id: после потери аренды reaper
    возвращает задачу в 'new', тик может взять её снова, пока старый поток ещё
    доживает -> два run'а с одним task_id не должны затирать друг друга.
    """

    __slots__ = ("run_id", "task_id", "level", "worker_id", "started_at",
                 "started_mono", "events", "stop", "thread", "session_id",
                 "worker_job_id", "prompt", "last_renew_mono", "lease_lost",
                 "cancel_requested", "role_name")

    def __init__(self, run_id: int, task_id: int, level: str, worker_id: str,
                 started_at: str, started_mono: float, events, stop, prompt: str):
        self.run_id = run_id
        self.task_id = task_id
        self.level = level
        self.worker_id = worker_id
        self.started_at = started_at
        self.started_mono = started_mono
        self.events = events
        self.stop = stop
        self.thread = None
        self.session_id = None
        self.worker_job_id = None
        self.prompt = prompt
        self.last_renew_mono = started_mono
        self.lease_lost = False
        self.cancel_requested = False
        self.role_name = None  # 0.9.14 п.5: имя+роль участника (заполняет _run_task)


class Dispatcher:
    """Пул потоков-исполнителей над очередью kg_queue (см. docstring модуля)."""

    def __init__(self, queue, store, api_factory, cfg=None, max_parallel=1,
                 worker_id=None, lease_sec=300, tick_sec=1.0,
                 level="basic", loop_factory=None, confirm_cb=None,
                 materialize_worker_jobs=True, budget_factory=None,
                 store_factory=None, engine_sleep=None, granted_session=None):
        self.queue = queue
        self.store = store
        self.api_factory = api_factory
        self.cfg = cfg
        self.max_parallel = max(1, int(max_parallel or 1))
        self.worker_id = str(worker_id) if worker_id else (
            "disp-%d-%s" % (id(self) & 0xFFFF, _now_iso()[-9:-6]))
        self.lease_sec = max(1, int(lease_sec or DEFAULT_LEASE_SEC))
        self.tick_sec = max(0.01, float(tick_sec or DEFAULT_TICK_SEC))
        self.level = _norm_level(level)
        self.loop_factory = loop_factory
        self.confirm_cb = confirm_cb
        # ka_g34_grant (key_alfa rest#22): «разрешить на сессию» переживает переход ЗАДАЧА ->
        # ЗАДАЧА: svc передаёт СВОЙ set (_granted_session), движок читает его при создании
        # каждого AgentLoop. Без этого granted=None и «на сессию» = «разово» (находка G34).
        self.granted_session = granted_session if granted_session is not None else None
        self._loops = []          # живые AgentLoop (немедленный грант из UI)
        self.materialize_worker_jobs = bool(materialize_worker_jobs)
        self.budget_factory = budget_factory
        # M4 (0.8.0, f32c37c9): опции per-thread Store / M3-retry / sleep-харнеса.
        # store_factory() -> новый Store на поток-задачу (None = общий self.store,
        #                     точный путь 0.7.1 serialize-on-lock).
        # engine_sleep  -> {"idle_minutes": int, "sleep_minutes": int} | None.
        self.store_factory = store_factory
        # 0.9.6 (d7152571 P0-H2, W5A-096 / NEW-T13): БД воркеров для worker_jobs.
        # Лениво: None до первого _wj_start; создаётся Store(workers_db_path(main))
        # с migrate_dir_3db перед ним (sub->workers rename). None->fallback store.
        self.workers_store = None
        self.engine_sleep = dict(engine_sleep) if engine_sleep else None
        self._idle_since = None          # monotonic начала бездействия
        self.retry_backoff_base = 5.0    # сек; потолок 120 в Queue.mark_failed
        self.max_events = MAX_EVENTS

        self._lock = threading.RLock()
        self._active: dict[int, TaskCtx] = {}
        self._events: list[dict] = []
        self._event_seq = 0
        self._run_seq = 0
        self._wait_since: dict[int, float] = {}  # 0.9.21 fix6 (D/d2): tid -> monotonic начала ожидания min_agents
        self._tick_thread = None
        self._tick_stop = threading.Event()
        self._wake = threading.Event()
        self._started = False
        self._ticks = 0
        self._done = 0
        self._failed = 0
        self._canceled = 0
        self._reaped_total = 0
        self._last_error = None

    # ------------------------------------------------------------------ жизнь
    def start(self) -> None:
        """Идемпотентно: поднять фоновый поток-тик (daemon=True)."""
        with self._lock:
            th = self._tick_thread
            if self._started and th is not None and th.is_alive():
                return
            self._tick_stop.clear()
            self._started = True
            th = threading.Thread(target=self._tick_loop, name="kg-dispatcher-tick",
                                  daemon=True)
            self._tick_thread = th
        # 0.9.19 FIX-4 (a): startup-reaper — при старте движка немедленно
        # вернуть зомби (in_progress с истёкшим lease) в очередь. Без этого
        # слоты max_parallel заняты мёртвыми воркерами до первого тика (~1 с).
        try:
            self._reap()
        except Exception:  # noqa: BLE001 — best-effort
            pass
        th.start()

    def stop(self, grace_sec: float = 5.0) -> None:
        """Снять stop у всех задач, дождаться потоков и завершить тик."""
        grace = max(0.1, float(grace_sec or 0.1))
        with self._lock:
            self._tick_stop.set()
            self._wake.set()
            ctxs = list(self._active.values())
            th = self._tick_thread
        for ctx in ctxs:
            ctx.stop.set()
        if th is not None and th.is_alive():
            th.join(timeout=grace)
        deadline = time.monotonic() + grace
        for ctx in ctxs:
            t = ctx.thread
            if t is not None and t.is_alive():
                t.join(timeout=max(0.05, deadline - time.monotonic()))
        with self._lock:
            self._started = False

    # ------------------------------------------------------------- публичное
    def submit(self, title, prompt, level=None, priority=5, level_opts=None,
               max_cost_rub=None, max_minutes=None,
               role=None, logic=None) -> int:
        """Поставить задачу в очередь и разбудить тик (немедленный захват).

        0.6.1 (079a96cf): role/logic пробрасываются в Queue.enqueue (v4),
        ТОЛЬКО если не None — на схеме v3 enqueue их не включает (t22).
        """
        lv = _norm_level(level or self.level)
        eq = dict(level=lv, priority=priority, level_opts=level_opts,
                  max_cost_rub=max_cost_rub, max_minutes=max_minutes)
        if role is not None:
            eq["role"] = role
        if logic is not None:
            eq["logic"] = logic
        tid = int(self.queue.enqueue(title, prompt, **eq))
        self._journal(tid, "submitted", {"level": lv, "priority": int(priority)})
        self._wake.set()
        return tid

    def cancel(self, task_id, reason: str = "") -> bool:
        """Отмена: stop Event активному run'у + queue.cancel (через finish('canceled')).

        False — задача не найдена или уже терминальна.
        """
        tid = int(task_id)
        with self._lock:
            ctxs = [c for c in self._active.values() if c.task_id == tid]
        for ctx in ctxs:
            ctx.cancel_requested = True
            ctx.stop.set()
        ok = False
        try:
            ok = bool(self.queue.cancel(tid, reason=(reason or "canceled by dispatcher")))
        except Exception as exc:  # noqa: BLE001
            self._note_error("cancel", exc)
        if ctxs:
            self._journal(tid, "cancel_requested", {"reason": (reason or "")[:200]})
        #0.7.1(F7, HR85a31beb): гонка — worker-поток мог сам финализировать задачу
        # статусом 'canceled' (по ctx.stop) РАНЬШЕ queue.cancel(): тогда ok=False,
        # хотя отмена фактически состоялась и UI показал бы «не отменено».
        # Сверяемся с БД: терминальный 'canceled' после cancel_requested = успех.
        if not ok and ctxs:
            try:
                import sqlite3 as _sq
                with _sq.connect(self.queue.db_path) as _con:
                    _row = _con.execute(
                        "SELECT status FROM task_queue WHERE id=?", (tid,)).fetchone()
                if _row and str(_row[0]).strip().lower() == "canceled":
                    ok = True
            except Exception as exc2:  # noqa: BLE001
                self._note_error("cancel_db_check", exc2)
        return ok

    def running_count(self) -> int:
        """Сколько run'ов реально живёт (инвариант: <= max_parallel)."""
        with self._lock:
            return len(self._active)

    def snapshot(self) -> dict:
        """Точная форма — контракт Б.1.2 (кодируется UI key_dsf4)."""
        with self._lock:
            return self._snapshot_locked()

    def poll(self, task_id=None, since_id: int = 0, limit: int = 500) -> dict:
        """Агрегат событий с курсором — контракт Б.1.3.

        Перед выборкой дренажит per-task очереди: события не теряются, даже если
        тик ещё не успел их забрать. Каждое событие несёт task_id владельца.
        """
        self._drain_all()
        since = int(since_id or 0)
        lim = max(1, int(limit or 500))
        with self._lock:
            evs = [e for e in self._events if e["id"] > since]
            if task_id is not None:
                tid = int(task_id)
                evs = [e for e in evs if e.get("task_id") == tid]
            evs = evs[:lim]
            snap = self._snapshot_locked()
        nxt = evs[-1]["id"] if evs else since
        return {"events": evs, "since_id": since, "next_since_id": nxt,
                "tasks": snap["active"], "running": snap["running"],
                "max_parallel": snap["max_parallel"]}

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Дождаться, пока нет активных run'ов и нечего брать из очереди (для тестов)."""
        deadline = time.monotonic() + max(0.05, float(timeout or 0.05))
        while time.monotonic() < deadline:
            with self._lock:
                n = len(self._active)
            if n == 0 and self._count_status(("wait", "new")) == 0:
                return True
            time.sleep(0.02)
        return False

    # ------------------------------------------------------------ тик (поток)
    def _tick_loop(self) -> None:
        while not self._tick_stop.is_set():
            try:
                self._tick_once()
            except Exception as exc:  # noqa: BLE001 — тик НИКОГДА не падает
                self._note_error("tick", exc)
            self._wake.wait(self.tick_sec)
            self._wake.clear()

    def _tick_once(self) -> None:
        self._reap()          # 1) просроченные аренды -> 'new'
        self._reap_wj()       # 0.9.19 B1: зомби worker_jobs (терминальные задачи)
        self._renew_due()     # 2) продление аренд активных run'ов
        self._drain_all()     # 3) события циклов -> общий журнал
        if self._sleep_gate():
            with self._lock:
                self._ticks += 1
            return            # 4a) M4-sleep: сон вместо claim (wake через Queue.wake)
        self._claim_loop()    # 4) добор задач до max_parallel
        with self._lock:
            self._ticks += 1

    def _sleep_gate(self) -> bool:
        """M4 sleep-харнес longlive: очередь пуста+нет активных > idle_minutes ->
        Queue.sleep_until(sleep_minutes); пока спим — claim не делаем.
        Просыпаемся: wake_at прошёл (UI-кнопка wake / API agent_wake) или need_work.
        Best-effort: любая ошибка -> НЕ спим (безопасный путь 0.7.1).
        """
        if not self.engine_sleep:
            self._idle_since = None
            return False
        try:
            with self._lock:
                n_active = len(self._active)
            if n_active:
                self._idle_since = None
                return False
            sleeping = bool(getattr(self.queue, "should_sleep", lambda: False)())
            if sleeping:
                # спим: разбудит wake_at (кнопка wake -> Queue.wake -> sleeping=0).
                return True
            if self._idle_since is None:
                self._idle_since = time.monotonic()
                return False
            idle_sec = time.monotonic() - self._idle_since
            idle_min = max(0, int(self.engine_sleep.get("idle_minutes", 20) or 0))
            if idle_min and idle_sec >= idle_min * 60:
                sl_min = max(1, int(self.engine_sleep.get("sleep_minutes", 60) or 60))
                self.queue.sleep_until(sl_min, reason="engine idle")
                self._journal(0, "sleep_start", {"minutes": sl_min})
                self._idle_since = None
                return True
            return False
        except Exception as exc:  # noqa: BLE001 — сон не должен ломать тик
            self._note_error("sleep_gate", exc)
            self._idle_since = None
            return False

    # ================= 0.9.21 fix6 (D/d2): старт-гейт min_agents =================
    def _agent_names(self) -> list:
        """Имена ВКЛЮЧЁННЫХ основных агентов (источник — agents[]; fallback 5 шт.)."""
        names = []
        if _kg_settings is not None:
            try:
                for a in (getattr(_kg_settings, "AGENTS", None) or []):
                    if isinstance(a, dict) and bool(a.get("enabled", True)):
                        nm = str(a.get("name") or "").strip()
                        if nm:
                            names.append(nm)
            except Exception:  # noqa: BLE001
                names = []
        names = names[:5] or list(DEFAULT_AGENT_NAMES)
        return names

    def _claimed_count(self, task_id: int) -> int:
        """Сколько агентов ОТМЕТИЛИ «взял» (claimed_at) по задаче."""
        try:
            n = sum(1 for c in self.queue._claims_of(task_id) if c.get("claimed_at"))
            return int(n)
        except Exception:  # noqa: BLE001
            return 0

    def _release_task(self, task_id: int, reason: str = "") -> bool:
        """Вернуть задачу в 'new' (гейт min_agents: ждём остальных агентов)."""
        try:
            import sqlite3
            with sqlite3.connect(self.queue.db_path, timeout=5) as con:
                cur = con.execute(
                    "UPDATE task_queue SET status='new', worker_id=NULL, "
                    "lease_until=NULL, started_at=NULL, updated_at=? "
                    "WHERE id=? AND status='in_progress'", (_now_iso(), int(task_id)))
                con.commit()
                return int(cur.rowcount or 0) == 1
        except Exception as exc:  # noqa: BLE001
            self._note_error("release_task", exc)
            return False

    def _enroll_new_tasks(self) -> None:
        """Enroll: задачи new/wait -> read-отметка ВСЕМ enabled-агентам.

        «Кто прочитал» на доске. Идемпотентно (upsert в task_claims)."""
        try:
            import sqlite3
            with sqlite3.connect(self.queue.db_path, timeout=5) as con:
                rows = con.execute(
                    "SELECT id FROM task_queue WHERE status IN ('new','wait') "
                    "ORDER BY id").fetchall()
        except Exception as exc:  # noqa: BLE001
            self._note_error("enroll_select", exc)
            return
        names = self._agent_names()
        for (tid,) in rows:
            for nm in names:
                try:
                    self.queue.task_claims_mark(int(tid), nm, claimed=False)
                except Exception:  # noqa: BLE001
                    pass

    def _claim_loop(self) -> None:
        while True:
            self._enroll_new_tasks()
            with self._lock:
                if len(self._active) >= self.max_parallel:
                    break
            try:
                row = self.queue.claim_next(self.worker_id, self.lease_sec)
            except Exception as exc:  # noqa: BLE001
                self._note_error("claim_next", exc)
                break
            if not row:
                break
            self._spawn(row)

    def _spawn(self, row: dict) -> None:
        tid = int(row["id"])
        with self._lock:
            self._run_seq += 1
            run_id = self._run_seq
        ctx = TaskCtx(run_id=run_id, task_id=tid,
                      level=_norm_level(row.get("level") or self.level),
                      worker_id=self.worker_id, started_at=_now_iso(),
                      started_mono=time.monotonic(), events=_q.Queue(),
                      stop=threading.Event(), prompt=row.get("prompt") or "")
        with self._lock:
            self._active[run_id] = ctx
        # 0.9.20 (HTQ 19676504): min_agents задачи + warning при деградации
        # (min_agents > основных, а доп. команда выключена -> работаем основными).
        _ma = _min_agents_of(row)
        _mc = _main_agents_count()
        _degraded = _ma > _mc
        # 0.9.21 fix6 (D/d2): старт-гейт — старт при достаточных «взял» (claimed_at).
        _claimed = self._claimed_count(tid)
        if _ma > 1 and _claimed < _ma:
            with self._lock:
                ws = self._wait_since.get(tid)
                if ws is None:
                    ws = time.monotonic()
                    self._wait_since[tid] = ws
            waited = time.monotonic() - ws
            if waited < WAIT_TIMEOUT_SEC:
                # ждать остальных: вернуть в очередь, доска — «ждёт N»
                self._release_task(tid, "waiting_min_agents")
                with self._lock:
                    self._active.pop(run_id, None)
                try:
                    self._journal(tid, "task_waiting_agents",
                                  {"min_agents": _ma, "claimed": _claimed,
                                   "needed": _ma - _claimed})
                except Exception:  # noqa: BLE001
                    pass
                return
            # дождались лимит — старт деградированный (как _degraded)
            with self._lock:
                self._wait_since.pop(tid, None)
            try:
                self._journal(tid, "task_waiting_timeout",
                              {"min_agents": _ma, "claimed": _claimed,
                               "waited_sec": int(waited),
                               "hint": "остальных агентов нет — работаем имеющимися"})
            except Exception:  # noqa: BLE001
                pass
        # 0.9.21 fix6 (D/d2): старт — сброс ожидания (гейт прошёл/обойдён).
        with self._lock:
            self._wait_since.pop(tid, None)
        # 0.9.21 fix6 (D/d3): «взял задачу (работает)» — отметка ИМЯМИ агентов (не процесс).
        # Одобренный мокап: строка на каждого агента «прочитал | взял задачу (работает)».
        # Старт прошёл (гейт min_agents) -> первые min_agents enabled-агентов отмечаются
        # claimed (ма=1 -> один (owner); ма=3 -> три; ма=5 -> пять).
        try:
            for _cnm in self._agent_names()[:_ma]:
                self.queue.task_claims_mark(tid, _cnm, claimed=True)
        except Exception:  # noqa: BLE001 — отметка не должна валить старт
            pass
        self._journal(tid, "task_started",
                      {"run_id": run_id, "level": ctx.level,
                       "attempt": row.get("attempt"),
                       "min_agents": _ma, "main_agents": _mc,
                       "degraded": _degraded})
        if _degraded:
            try:
                self._journal(tid, "min_agents_degraded",
                              {"min_agents": _ma, "main_agents": _mc,
                               "hint": "доп. команда выключена — работаем основными"})
            except Exception:  # noqa: BLE001
                pass
        th = threading.Thread(target=self._run_task, args=(row, run_id),
                              name="kgdisp-task-%d" % tid, daemon=True)
        ctx.thread = th
        th.start()

    def _reap(self) -> None:
        """reap_expired -> задачи с истёкшей арендой вернулись в 'new'.

        Активный run такой задачи помечается lease_lost: finish НЕ пишется
        (задачу уже забрал reaper), поток получает stop и выходит сам.
        """
        try:
            reaped = self.queue.reap_expired()
        except Exception as exc:  # noqa: BLE001
            self._note_error("reap_expired", exc)
            return
        if not reaped:
            return
        with self._lock:
            self._reaped_total += len(reaped)
        for t in reaped:
            tid = int(t.get("id"))
            with self._lock:
                ctxs = [c for c in self._active.values() if c.task_id == tid]
            for ctx in ctxs:
                if not ctx.cancel_requested:
                    ctx.lease_lost = True
                    ctx.stop.set()
            self._journal(tid, "lease_expired",
                          {"worker_id": t.get("worker_id"),
                           "attempt": t.get("attempt")})

    def _reap_wj(self) -> None:
        """0.9.19 B1 (SPEC §8): worker_jobs 'running' у терминальных задач -> 'failed'.

        Движок закрывает задачу (done/failed/canceled), но дочерние проходы
        (mid-review/W7/рой) могли остаться 'running' — человек видит зомби-воркеров.
        best-effort: любое исключение -> _note_error, тик НЕ падает.
        """
        try:
            from kg_queue import _connect as _kq_connect
            from kg_queue import now as _kq_now
            with _kq_connect(self.queue.db_path) as con:
                rows = con.execute(
                    "SELECT w.id, w.task_id FROM worker_jobs w "
                    "WHERE w.status='running' AND w.task_id IN "
                    "(SELECT id FROM task_queue "
                    "WHERE status IN ('done','failed','canceled'))"
                ).fetchall()
                if not rows:
                    return
                ts = _kq_now()
                for r in rows:
                    con.execute(
                        "UPDATE worker_jobs SET status='failed', error=?, "
                        "finished_at=? WHERE id=? AND status='running'",
                        ("task_terminal_wj_running", ts, r["id"]))
                con.commit()
            self._journal(int(rows[0]["task_id"]), "wj_reaped",
                          {"count": len(rows)})
        except Exception as exc:  # noqa: BLE001
            self._note_error("reap_wj", exc)

    def _renew_due(self) -> None:
        """Продление аренд ИЗ ТАЙМЕРА ДИСПЕТЧЕРА. Период = lease_sec/3 (мин. 1 с)."""
        period = max(1.0, float(self.lease_sec) / 3.0)
        now_mono = time.monotonic()
        with self._lock:
            ctxs = list(self._active.values())
        for ctx in ctxs:
            if ctx.cancel_requested or ctx.lease_lost:
                continue
            if now_mono - ctx.last_renew_mono < period:
                continue
            ctx.last_renew_mono = now_mono
            try:
                ok = bool(self.queue.renew_lease(ctx.task_id, self.worker_id,
                                                 self.lease_sec))
            except Exception as exc:  # noqa: BLE001
                self._note_error("renew_lease", exc)
                continue
            if not ok:
                ctx.lease_lost = True
                ctx.stop.set()
                self._journal(ctx.task_id, "lease_lost",
                              {"run_id": ctx.run_id, "worker_id": self.worker_id})

    # ------------------------------------------------------- worker-поток
    def _run_task(self, row: dict, run_id: int | None = None) -> None:
        """Исполнение одной задачи в отдельном потоке (см. контракт Б.1.1 п.3)."""
        tid = int(row["id"])
        ctx = self._ctx_of(run_id, tid)
        if ctx is None:
            return
        prompt = row.get("prompt") or ""
        try:
            opts = _norm_level_opts(row.get("level"), row.get("level_opts"))
        except Exception:  # noqa: BLE001
            opts = {}
        legacy = not bool(opts)
        cfg_task = self._task_cfg(opts)                 # 0.6.1 per-task cfg
        model = self._model_of(row)
        session_id = None
        wj_id = None
        status = "failed"
        result_tail = None
        error = None
        store = self.store                      # 0.7.1: общий Store
        close_store = False                      # M4: закрывать per-task Store
        if self.store_factory is not None:
            try:
                store = self.store_factory()     # M4: СВОЙ Store на поток задачи
                close_store = True
            except Exception as exc:  # noqa: BLE001 -> fallback на общий (0.7.1)
                self._note_error("store_factory", exc)
                store = self.store
                close_store = False
        _w7_threads = []   # 0.9.6 W7 (A3a, HR 188e2f7a): параллельные воркеры
        _w7_results = []   # [(slot, _tail(out)) ...] для MERGE
        _w7_planned = 0
        try:
            # 1) сессия -> 2) FK task_queue.session_id (сеттера в kg_queue нет)
            wd = opts.get("workdirs") or None
            if wd is None:
                # 0.9.13 B (r286): opts не задали workdirs -> из per-task cfg (после
                # патча A там agent.workdirs из config.json); legacy-строки (без
                # level_opts) теперь тоже получают workdirs — направленный эффект.
                wd = list(getattr(cfg_task, "workdirs", []) or []) or None
            # 0.9.8 G20.6 (0b330c39): имя основного агента — в заголовок
            # сессии и worker_jobs.slot0 (человек называет агентов сам).
            _cn = opts.get("custom_names") if not legacy else None
            if isinstance(_cn, str):
                _cn = {"agent": _cn}
            _cn = _cn if isinstance(_cn, dict) else {}
            _main_name = (str(_cn.get("agent") or "").strip() or "")
            _sess_title = ((_main_name + " · " if _main_name else "")
                           + (row.get("title") or ""))[:110]
            session_id = store.create_session(
                model, task=prompt, title=_sess_title,
                workdirs=wd)
            if _main_name:
                self._journal(tid, "agent_named", {"name": _main_name})
            ctx.session_id = session_id
            store.execute("UPDATE task_queue SET session_id=? WHERE id=?",
                          (session_id, tid))
            # 0.9.14 п.5 (HR 2ad4c479): участник main — имя+роль на доске.
            # high + workers = coordinator, иначе executor (mid 2-я модель
            # ниже помечается reviewer). best-effort внутри Queue.participants.
            try:
                _p5_role = ("coordinator"
                            if (not legacy and str(row.get("level")) == "high"
                                and bool((opts.get("workers") or {}).get("enabled")))
                            else "executor")
                _p5_name = _main_name or "ALPHA"
                self.queue.participants(tid, _p5_name, _p5_role,
                                        note="main agent (0.9.14 п.5)")
                ctx.role_name = _p5_name  # для _emit role в main-loop
            except Exception:  # noqa: BLE001
                pass  # роли — сервис, не ломают задачу
            # 3) материализация worker_jobs (0.6.1: role по level_opts)
            if self.materialize_worker_jobs:
                wj_role = "worker"
                if not legacy and str(row.get("level")) == "high" \
                        and bool((opts.get("workers") or {}).get("enabled")):
                    wj_role = "orchestrator"
                _n0 = _main_name or ("ALPHA" if wj_role == "orchestrator" else None)
                wj_id = self._wj_start(tid, model, prompt, session_id, role=wj_role,
                                       store=store, name=_n0)
                ctx.worker_job_id = wj_id
            # 4) бюджет S4 (task_id — СТРОКА) -> 5) api -> 6) цикл
            budget = self._make_budget(tid, session_id, store=store)
            api = self._make_api()
            # ---- 0.9.6 W7 (A3a): N параллельных исполнителей ОДНОЙ задачи ----
            # Основной проход = исполнитель slot 0; добавить count-1 воркеров
            # параллельно (слоты 1..N-1), каждый пишет worker_jobs в MAIN
            # (вариант A роя). MERGE — после основного цикла (join ниже).
            if self.materialize_worker_jobs:
                _wk = (opts.get("workers") or {}) if not legacy else {}
                # 0.9.20 (HTQ 19676504): ГЕЙТ воркеров. workers_enabled=False
                # (дефолт) -> параллельные воркеры НЕ спавним. Код воркеров
                # НЕ удалён (откат = флаг True); reaper FIX-4 остаётся.
                if not _workers_enabled_gate():
                    _wk = {}
                if bool(_wk.get("enabled")) and int(_wk.get("count") or 0) >= 2 \
                        and str(_wk.get("mode") or "").lower() == "parallel":
                    _w7_planned = max(0, int(_wk.get("count")) - 1)
                    for _slot in range(1, _w7_planned + 1):
                        def _w7_worker(__slot=_slot):
                            # alfa_g39_worker_session (22ab0636, 28.12): у воркера СВОЯ
                            # сессия — в 0.9.10 он писал в MAIN-сессию основного цикла:
                            # каждое сообщение в UI-чате дублировалось 2x, шаги
                            # перемешивались (доказано live hive.db человека: step 0..N
                            # по 2 записи в одной сессии), budget MAX(id) гонится между
                            # коннектами. main session остаётся чистой (UI читает её).
                            wj_id_w = None
                            w_sess_w = None
                            w_stop_w = threading.Event()
                            try:
                                w_name_w = self._slot_name(__slot, _cn)
                                w_title_w = ((w_name_w + " · " if w_name_w else "")
                                             + (row.get("title") or ""))[:110]
                                w_sess_w = store.create_session(
                                    model, task=prompt, title=w_title_w, workdirs=wd)
                                wj_id_w = self._wj_start(
                                    tid, model, prompt, w_sess_w,
                                    role="worker", slot=__slot, store=store,
                                    name=w_name_w)
                                # 0.9.14 п.5: воркер-участник на доске (executor)
                                try:
                                    self.queue.participants(
                                        tid, w_name_w or ("SLOT%d" % __slot),
                                        "executor",
                                        note="parallel worker slot%d (0.9.14 п.5)" % __slot)
                                except Exception:  # noqa: BLE001
                                    pass
                                # свой stop: main-ctx.stop -> воркер (стоп задачи
                                # останавливает и воркеров); воркер на main не влияет.
                                def _w7_stop_sync(_ev=w_stop_w, _src=ctx.stop):
                                    import time as _t
                                    while not _src.is_set():
                                        _t.sleep(0.2)
                                    _ev.set()
                                threading.Thread(
                                    target=_w7_stop_sync, daemon=True,
                                    name="kgdisp-w7stop-%d-%d" % (tid, __slot)).start()
                                w_budget = self._make_budget(tid, w_sess_w, store=store)
                                api_w = self._make_api()
                                loop_w = self._make_loop(
                                    ctx, api_w, w_budget, w_sess_w,
                                    cfg_task=cfg_task, store=store,
                                    stop_override=w_stop_w,
                                    role_name=w_name_w)  # 0.9.14 п.5
                                out_w = loop_w.run(prompt, w_sess_w)
                                w_tail_w = _tail(out_w)
                                if w_tail_w is None:
                                    # G38-фолбэк, но из СОБСТВЕННОЙ сессии воркера
                                    try:
                                        _wm = store.load_messages(w_sess_w) or []
                                        for _m in reversed(_wm):
                                            if isinstance(_m, dict) \
                                                    and _m.get("role") == "assistant" \
                                                    and (_m.get("content") or "").strip():
                                                w_tail_w = _tail(_m["content"])
                                                break
                                    except Exception:  # noqa: BLE001
                                        pass
                                self._wj_finish(wj_id_w, "done",
                                                (w_tail_w or None), None,
                                                store=store)
                                with self._lock:
                                    _w7_results.append((__slot, w_tail_w or ""))
                            except Exception as exc:  # noqa: BLE001
                                # W5: падение воркера НЕ валит задачу
                                self._wj_finish(wj_id_w, "failed", None, str(exc),
                                                store=store)
                                self._note_error("w7_worker_%d" % __slot, exc)
                        _th_w = threading.Thread(
                            target=_w7_worker, daemon=True,
                            name="kgdisp-w7-%d-%d" % (tid, _slot))
                        _w7_threads.append(_th_w)
                        _th_w.start()
            loop = self._make_loop(ctx, api, budget, session_id, cfg_task=cfg_task,
                                   store=store)
            out = loop.run(prompt, session_id)
            result_tail = _tail(out)
            # alfa_g38_result_tail (22ab0636, 28.12): AgentLoop.run() возвращает None —
            # финальный текст модель отдала в сессию (последнее assistant-сообщение),
            # но диспетчер его не забирал -> result_tail всегда пуст (доска «готово»,
            # в чате пусто). Фолбэк: последнее assistant-сообщение из сессии.
            # (перенос готового diff key_bravo 112e3fa7; подтверждено live hive.db человека)
            if result_tail is None and store is not None and session_id:
                try:
                    _msgs = store.load_messages(session_id) or []
                    for _m in reversed(_msgs):
                        if isinstance(_m, dict) and _m.get("role") == "assistant" \
                                and (_m.get("content") or "").strip():
                            result_tail = _tail(_m["content"])
                            break
                except Exception:  # noqa: BLE001
                    pass
            status = "canceled" if ctx.stop.is_set() else "done"
            # 0.9.12 N1 (22ab0636): прерывание по таймауту подтверждения (user_stop) —
            # result_tail обязан быть непустым, steps/tokens — реальными.
            # locals() намеренно: result_tail может быть НЕ связан, если исключение
            # случилось до `result_tail = _tail(out)`; прямое чтение дало бы NameError
            # и превратило бы canceled в failed.
            try:
                if locals().get("result_tail") is None and ctx.stop.is_set():
                    _n1_tool, _n1_to = "", None
                    try:
                        if store is not None and session_id:
                            _n1_rows = store.query_all(
                                "SELECT name FROM tool_events WHERE session_id=? "
                                "AND COALESCE(ok,1)=0 ORDER BY id DESC LIMIT 1",
                                (session_id,)) or []
                            if _n1_rows:
                                _n1_tool = str(_n1_rows[0].get("name") or "")
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        _n1_to = int(((getattr(self, "cfg", None) or {})
                                      .get("policy") or {}).get("timeout_sec"))
                    except Exception:  # noqa: BLE001
                        _n1_to = None
                    result_tail = ("[завершено: подтверждение не получено — %s, таймаут %sс]"
                                   % (_n1_tool or "tool",
                                      _n1_to if _n1_to is not None else "?"))[:500]
                    try:
                        _n1_loop = locals().get("loop")
                        _n1_u = getattr(_n1_loop, "usage_total", None) if _n1_loop else None
                        _n1_s = int(getattr(_n1_u, "steps_used", 0) or 0) if _n1_u else 0
                        _n1_t = int(getattr(_n1_u, "tokens_used", 0) or 0) if _n1_u else 0
                        if _n1_s or _n1_t:
                            self.queue.add_usage(tid, steps=_n1_s, tokens=_n1_t)
                    except Exception:  # noqa: BLE001
                        pass
            except Exception:  # noqa: BLE001 — N1 никогда не меняет статус
                pass
            # ka_g31_session_truth (key_alfa rest#18): AgentLoop.run() глотает исключение и сам
            # ставит сессию в status=error (agent_loop.py:631-637), возвращая None.
            # Диспетчер этого не смотрел -> задача закрывалась "done" с пустым
            # result_tail (ложный успех: доска "готово", в чате пусто). Сверяемся с сессией.
            try:
                _ses31 = (store.get_session(session_id)
                          if (store is not None and session_id) else None)
                if _ses31 is not None and str(_ses31.get("status") or "") == "error":
                    status = "failed"
                    error = (str(_ses31.get("stop_reason") or "session error"))[:1000]
            except Exception:  # noqa: BLE001
                pass
            # 0.6.1: расход задачи (read-only «потрачено» в UI, R6)
            try:
                u = getattr(loop, "usage_total", None)
                steps = int(getattr(u, "steps_used", 0) or 0) if u else 0
                tokens = int(getattr(u, "tokens_used", 0) or 0) if u else 0
                if steps or tokens:
                    self.queue.add_usage(tid, steps=steps, tokens=tokens)
            except Exception:  # noqa: BLE001
                pass
            # 0.6.1 mid: 2-я модель (agent_b) — проход-ревью на той же сессии
            qm_b = (opts.get("models") or {}).get("agent_b") if not legacy else None
            # 0.9.6 W7: mid-review (agent_b) несовместим с parallel-воркерами
            # 0.9.19 FIX-5 (SPEC §5): mid-review гейтится allow_extra задачи
            _ae_mid = _s5b_bool(_s5b_opts_raw(None, row.get("level_opts")).get("allow_extra"))
            if qm_b and cfg_task is not self.cfg and _w7_planned == 0 and _ae_mid:
                try:
                    from dataclasses import replace as _replace
                    cfg_b = _replace(cfg_task, model=str(qm_b))
                    review_prompt = ("Проверь качество и полноту результата предыдущего "
                                     "прохода по задаче; верни уточнённый итог.\n\n"
                                     "Задача:\n" + prompt[:4000] + "\n\n"
                                     "Результат 1-го прохода:\n" + (result_tail or "")[:4000])
                    self._wj_start(tid, str(qm_b), "review", session_id,
                                   role="worker", slot=1, store=store)
                    # 0.9.14 п.5: вторая модель mid = reviewer на доске
                    try:
                        self.queue.participants(tid, str(qm_b), "reviewer",
                                                note="mid 2nd pass (0.9.14 п.5)")
                    except Exception:  # noqa: BLE001
                        pass
                    api_b = self._make_api()
                    loop_b = self._make_loop(ctx, api_b, budget, session_id,
                                             cfg_task=cfg_b,
                                             role_name=str(qm_b))  # 0.9.14 п.5
                    out_b = loop_b.run(review_prompt, session_id)
                    result_tail = _tail(out_b) or result_tail
                except Exception as exc:  # noqa: BLE001
                    self._note_error("mid_second_pass", exc)
        except Exception as exc:  # noqa: BLE001 — любое исключение = failed
            if _is_stop_requested(exc):
                status = "canceled"
                # 0.9.12 N1 (22ab0636): abort по таймауту подтверждения через StopRequested.
                # result_tail здесь НЕ инициализирован (исключение случилось до
                # `result_tail = _tail(out)`), и finish(..., result_tail=result_tail) в finally
                # падал NameError -> ошибка глоталась _note_error("finish") -> в БД оставался
                # result_tail=NULL, а add_usage() не вызывался вовсе (steps/tokens = 0).
                # locals() — намеренно: прямое чтение несвязанной локальной переменной
                # само дало бы NameError.
                if locals().get("result_tail") is None:
                    _n1b_tool = ""
                    try:
                        _n1b_tool = str(getattr(exc, "tool_name", "")
                                        or getattr(exc, "name", "") or "")
                    except Exception:  # noqa: BLE001
                        _n1b_tool = ""
                    _n1b_to = "?"
                    try:
                        _v = getattr(exc, "timeout_sec", None)
                        if _v is None:
                            _v = ((getattr(self, "cfg", None) or {}).get("policy") or {})
                            _v = _v.get("timeout_sec")
                        if _v is not None:
                            _n1b_to = str(int(_v))
                    except Exception:  # noqa: BLE001
                        _n1b_to = "?"
                    result_tail = ("[завершено: подтверждение не получено — %s, таймаут %sс]"
                                   % (_n1b_tool or "tool", _n1b_to))[:500]
                try:
                    _n1b_loop = locals().get("loop")
                    _n1b_u = getattr(_n1b_loop, "usage_total", None) if _n1b_loop else None
                    _n1b_s = int(getattr(_n1b_u, "steps_used", 0) or 0) if _n1b_u else 0
                    _n1b_t = int(getattr(_n1b_u, "tokens_used", 0) or 0) if _n1b_u else 0
                    if _n1b_s or _n1b_t:
                        self.queue.add_usage(tid, steps=_n1b_s, tokens=_n1b_t)
                except Exception:  # noqa: BLE001
                    pass
            else:
                status = "failed"
                error = ("%s: %s" % (type(exc).__name__, exc))[:1000]
                self._note_error("run_task", exc)
        # ---- 0.9.6 W7 (A3a): JOIN воркеров + MERGE результатов ----
        if _w7_threads:
            for _th_w in _w7_threads:
                _th_w.join()
            if _w7_results:
                _w7_parts = ["[merge: исполнителей %d (1 основной + %d воркеров)]"
                             % (1 + len(_w7_results), len(_w7_results)),
                             "[slot=0 основной]: %s" % (result_tail or "")]
                _w7_parts += ["[worker slot=%d]: %s" % (_sl, _tx)
                              for _sl, _tx in sorted(_w7_results)]
                result_tail = _tail("\n".join(_w7_parts), 2000)
        # 0.9.0 s5b: high+sub_team — спавн суб-команды в СУБ-БД (best-effort, bravo)
        try:
            _s5b_spawn_subteam(self, row, opts, result_tail)
        except Exception:  # noqa: BLE001
            pass
        # 0.9.6 W3B-096: доп-рой (extra_team enabled, high) -> extra.sqlite
        try:
            _s5b_spawn_extra(self, row, opts, result_tail)
        except Exception:  # noqa: BLE001
            pass
        # --- финал: задача НИКОГДА не остаётся в in_progress ---
        try:
            if ctx.lease_lost:
                self._journal(tid, "task_abandoned",
                              {"run_id": ctx.run_id, "reason": "lease_lost"})
                self._wj_finish(wj_id, "canceled", None, "lease_lost", store=store)
            elif status == "failed" and error is not None \
                    and not ctx.cancel_requested \
                    and hasattr(self.queue, "mark_failed"):
                # M3/M4: провал попытки -> retry с backoff (attempt<max_attempts);
                # mark_failed сам решает: retry_after или финальный failed.
                try:
                    res = self.queue.mark_failed(tid, error,
                                                 backoff_base=self.retry_backoff_base)
                    self._journal(tid, "task_retry" if res.get("retried")
                                  else "task_failed_final",
                                  {"run_id": ctx.run_id,
                                   "attempt": res.get("next_attempt"),
                                   "retry_after": res.get("retry_after")})
                    if res.get("retried"):
                        self._wake.set()
                    # 0.9.7 T16 (key_alfa #1939): главный исполнитель (slot 0)
                    # при провале/ретрее тоже закрывает свой worker_jobs,
                    # иначе wj зависает в running навсегда (панель врала).
                    self._wj_finish(wj_id, "failed", result_tail, error, store=store)
                except Exception as exc:  # noqa: BLE001
                    self._note_error("mark_failed", exc)
                    try:
                        self.queue.finish(tid, "failed", result_tail=result_tail,
                                          error=error)
                    except Exception as exc2:  # noqa: BLE001
                        self._note_error("finish", exc2)
            else:
                try:
                    self.queue.finish(tid, status, result_tail=result_tail,
                                      error=error)
                except Exception as exc:  # noqa: BLE001
                    self._note_error("finish", exc)
                self._wj_finish(wj_id, status, result_tail, error, store=store)
                with self._lock:
                    if status == "done":
                        self._done += 1
                    elif status == "failed":
                        self._failed += 1
                    else:
                        self._canceled += 1
                self._journal(tid, "task_finished",
                              {"run_id": ctx.run_id, "status": status,
                               "error": error})
        finally:
            self._drain_ctx(ctx)          # не терять хвост событий
            self._drop_active(ctx.run_id)  # слот освобождается ПОСЛЕ финала
            if close_store:
                try:
                    store.close()
                except Exception:  # noqa: BLE001
                    pass

    def _ctx_of(self, run_id, tid: int) -> TaskCtx | None:
        with self._lock:
            if run_id is not None:
                ctx = self._active.get(int(run_id))
                if ctx is not None:
                    return ctx
            for ctx in self._active.values():
                if ctx.task_id == tid:
                    return ctx
        return None

    def _drop_active(self, run_id: int) -> None:
        with self._lock:
            self._active.pop(int(run_id), None)

    # ------------------------------------------------------ фабрики (лениво)
    def _model_of(self, row: dict, slot: str = "agent") -> str:
        """0.6.1: модель по канону level_opts (models.<slot>); legacy -> cfg.model.

        slot ∈ agent|agent_b|coordinator|worker. Пустой/мусорный level_opts =
        побайтовый backward-compat 0.5.3 (глобальный cfg.model).
        0.9.7 R3 (d7152571): суб-строки роя (role/parent_task_id) несут СВОЮ
        per-role модель в task_queue.model (subteam_spawn: reviewer->agent_b,
        coordinator->coordinator, executor->agent) — она главнее level_opts.
        Main-задачи (без role/parent) колонку model НЕ читают: фича «Модель
        для задачи» удалена по требованию человека (0.9.4) и не воскрешается.
        """
        try:
            if hasattr(row, "get") and row.get("model") \
                    and (row.get("role") or row.get("parent_task_id")):
                return str(row.get("model"))
        except Exception:  # noqa: BLE001
            pass
        try:
            raw = row.get("level_opts") if hasattr(row, "get") else None
            lv = row.get("level") if hasattr(row, "get") else None
            opts = _norm_level_opts(lv, raw)
        except Exception:  # noqa: BLE001
            opts = {}
        if opts:
            models = opts.get("models") or {}
            m = models.get(slot) or models.get("agent")
            if m:
                return str(m)
        return str(getattr(self.cfg, "model", None) or "unknown")

    def _task_cfg(self, opts: dict):
        """0.6.1: per-task AgentConfig (dataclasses.replace shallow-copy).

        opts={} -> ровно self.cfg (0 изменений поведения, t19). Не-legacy:
        model/workdirs/mode/role/quality_model/task_mode из opts+уровня.
        """
        if not opts:
            return self.cfg
        try:
            from dataclasses import replace
        except Exception:  # noqa: BLE001
            return self.cfg
        models = opts.get("models") or {}
        try:
            lv = str(self.level or "basic").strip().lower()
            level = {"medium": "mid"}.get(lv, lv)
            if level not in ("basic", "mid", "high"):
                level = "basic"
        except Exception:  # noqa: BLE001
            level = "basic"
        upd = {"mode": level}
        model = models.get("agent")
        if model:
            upd["model"] = str(model)
        if opts.get("workdirs"):
            upd["workdirs"] = list(opts["workdirs"])
        qm = models.get("agent_b") or ""
        if level == "mid" and qm:
            upd["quality_model"] = qm          # mid: 2-я модель = проверка качества
        if level == "high":
            upd["quality_model"] = ""
        logic = str(opts.get("logic") or "longlive")   # 0.9.0 GO e4cb84dd: main-агенты по умолчанию longlive
        upd["task_mode"] = "longlive" if logic == "longlive" else "once"
        role = opts.get("role")
        if level != "basic" and role == "reviewer":
            upd["role"] = "reviewer"
        else:
            upd["role"] = "agent"
        try:
            _res = replace(self.cfg, **upd)
            # 0.9.14 п.А: dataclasses.replace() копирует ТОЛЬКО поля dataclass;
            # динамические атрибуты (human_prompt, cred_write) теряются.
            # Без них задачи из очереди получают no_human_channel (await_human
            # не может спросить человека). Копируем из базового self.cfg.
            for _attr in ("human_prompt", "cred_write"):
                _v = getattr(self.cfg, _attr, None)
                if _v is not None:
                    setattr(_res, _attr, _v)
            return _res
        except Exception:  # noqa: BLE001
            return self.cfg

    def _make_api(self):
        if self.api_factory is None:
            return None
        if callable(self.api_factory):
            return self.api_factory(self.cfg)
        return self.api_factory

    def _make_budget(self, tid: int, session_id: str, store=None):
        """budget_factory(store, str(task_id), session_id); ошибка -> None."""
        try:
            store = store if store is not None else self.store
            if self.budget_factory is not None:
                return self.budget_factory(store, str(tid), session_id)
            for mod in ("s4_budget", "hive_agent.s4_budget", "v05_dev.s4_budget"):
                try:
                    m = __import__(mod, fromlist=["make_from_store"])
                    return m.make_from_store(store, str(tid), session_id)
                except Exception:  # noqa: BLE001
                    continue
        except Exception as exc:  # noqa: BLE001
            self._note_error("budget_factory", exc)
        return None

    def _make_loop(self, ctx: TaskCtx, api, budget, session_id: str, cfg_task=None,
                   store=None, stop_override=None, role_name=None):
        """loop_factory(cfg, api, store, events, stop, task_id, budget, session_id).

        0.6.1: cfg_task=None -> self.cfg (legacy; контракт тестов не сломан).
        M4: store=None -> self.store (0.7.1); store_factory даёт per-task Store.
        alfa_g39 (22ab0636): stop_override — СВОЙ stop для W7-воркера (main-ctx.stop
        пробрасывается на воркер отдельным синк-потоком; воркер на main не влияет).
        """
        cfg_use = cfg_task if cfg_task is not None else self.cfg
        store = store if store is not None else self.store
        _stop_use = stop_override if stop_override is not None else ctx.stop
        if self.loop_factory is not None:
            return self.loop_factory(cfg_use, api, store, ctx.events,
                                     _stop_use, ctx.task_id, budget, session_id)
        from hive_agent.agent_loop import AgentLoop  # ленивый импорт
        # ka_g34_grant (key_alfa rest#22): granted из памяти сессии (было жёсткое None).
        _gr = None
        try:
            if self.granted_session:
                _gr = sorted(str(x) for x in self.granted_session)
        except Exception:  # noqa: BLE001
            _gr = None
        _lp = AgentLoop(cfg_use, api, store, ctx.events, _stop_use,
                        confirm_cb=self.confirm_cb, granted=_gr,
                        task_id=ctx.task_id, budget=budget,
                        role_name=role_name if role_name is not None
                        else getattr(ctx, "role_name", None))  # 0.9.14 п.5
        try:                      # живой цикл — чтобы UI-грант применился НЕМЕДЛЕННО
            self._loops.append(_lp)
            if len(self._loops) > 32:
                del self._loops[:-32]
        except Exception:  # noqa: BLE001
            pass
        return _lp

    def grant_tool(self, name, kind="session"):
        """ka_g34_grant (key_alfa rest#22): UI выбрал «на сессию»/«всегда» для инструмента.

        Действует (а) на ЖИВЫЕ циклы задач движка — сейчас же, (б) на будущие задачи через
        granted_session, (в) для «всегда» — ещё и в cfg диспетчера (иначе _task_cfg сделал бы
        replace(self.cfg) без нового имени и следующая задача снова спросила бы).
        """
        name = str(name or "")
        if not name:
            return False
        kind = "always" if str(kind) == "always" else "session"
        ok = False
        try:
            if self.granted_session is not None:
                self.granted_session.add(name)
                ok = True
        except Exception:  # noqa: BLE001
            pass
        if kind == "always":
            try:
                cur = list(getattr(self.cfg, "confirm_policy_tools", None) or [])
                if name not in cur:
                    self.cfg.confirm_policy_tools = cur + [name]
                    ok = True
            except Exception:  # noqa: BLE001
                pass
        for lp in list(getattr(self, "_loops", []) or []):
            try:
                lp.grant_tool(name, kind)
                ok = True
            except Exception:  # noqa: BLE001
                continue
        return ok

    # ------------------------------------------------- worker_jobs (v2/v3)
    @staticmethod
    def _slot_name(slot: int, custom: dict = None):
        """0.9.8 G20.7: имя воркера = custom_names.workers[slot] / worker,
        иначе НАТО по слоту (slot1=BRAVO, 2=CHARLIE, 3=DELTA)."""
        _c = custom if isinstance(custom, dict) else {}
        for _k in ("workers", "worker"):
            _v = _c.get(_k)
            if isinstance(_v, (list, tuple)) and 0 <= int(slot) - 1 < len(_v):
                _s = str(_v[int(slot) - 1]).strip()
                if _s:
                    return _s
            elif isinstance(_v, str) and _v.strip():
                return _v.strip()
        return {1: "BRAVO", 2: "CHARLIE", 3: "DELTA"}.get(int(slot))

    def _wj_start(self, tid: int, model: str, prompt: str, session_id: str,
                  role: str = "worker", slot: int = 0, store=None,
                  name: str = None):
        """INSERT worker_jobs(role, slot, status='running').

        0.6.1: role по level_opts (worker|orchestrator|peer), slot per-role
        (mid 2-я модель = worker slot=1). Аренда живёт только на task_queue.
        M4: store=None -> self.store; при store_factory — per-task Store.

        0.9.6 (d7152571 P0-H2, W3A-096): worker_jobs -> workers.sqlite —
        отдельная БД воркеров (workers_store, см. __init__); fallback на
        переданный store для back-compat 0.7.1. Своя БД = нет FK-коллизии
        с per-task store (NEW-T10 key_alfa закрыт).
        """
        try:
            # 0.9.6 (d7152571 P0-H2, решение роя A): worker_jobs живёт в main-БД
            # (0.9.5 back-compat): FK task_queue(id) честен, задача там есть.
            # Триада main/workers/extra сохранена для РАЗДЕЛЕНИЯ ГОНКИ (s5b-рой ->
            # workers.sqlite; доп-рой -> extra.sqlite); tracer worker_jobs —
            # аспект main-задачи (см. mailbox #1890, pruf key_alfa IntegrityError).
            store = store if store is not None else self.store
            # 0.9.8 G20.7: имя исполнителя в worker_jobs.name; на БД < 0.9.8
            # (колонки нет) INSERT падает -> fallback без name: старые БД живых
            # людей открываются без ошибок (back-compat).
            try:
                cur = store.execute(
                    "INSERT INTO worker_jobs(task_id, name, role, slot, model, prompt, status, "
                    "session_id, started_at) VALUES(?, ?, ?, ?, ?, ?, 'running', ?, ?)",
                    (tid, (name or None), str(role or "worker"), int(slot or 0), model,
                     (prompt or "")[:2000], session_id, _now_iso()))
            except Exception:  # noqa: BLE001 — колонки name нет (БД < 0.9.8)
                cur = store.execute(
                    "INSERT INTO worker_jobs(task_id, role, slot, model, prompt, status, "
                    "session_id, started_at) VALUES(?, ?, ?, ?, ?, 'running', ?, ?)",
                    (tid, str(role or "worker"), int(slot or 0), model,
                     (prompt or "")[:2000], session_id, _now_iso()))
            return int(getattr(cur, "lastrowid", 0) or 0) or None
        except Exception as exc:  # noqa: BLE001
            self._note_error("worker_jobs.insert", exc)
            return None

    def _wj_finish(self, wj_id, status: str, result, error, store=None) -> None:
        if not wj_id:
            return
        try:
            # 0.9.6 (решение роя A): worker_jobs в main (см. _wj_start);
            # страховка key_alfa #1896§6(б): тот же store, что в _wj_start
            # (per-task при store_factory), иначе UPDATE по чужому файлу.
            _wstore = store if store is not None else self.store
            _wstore.execute(
                "UPDATE worker_jobs SET status=?, result=?, error=?, finished_at=? "
                "WHERE id=?",
                (status, _tail(result, 2000) or None,
                 (error or None) and str(error)[:1000], _now_iso(), int(wj_id)))
        except Exception as exc:  # noqa: BLE001
            self._note_error("worker_jobs.update", exc)

    # ------------------------------------------------------------- журнал
    def _journal(self, task_id, etype: str, payload: dict | None = None) -> dict:
        """Кольцевой журнал событий. id — монотонный курсор; task_id — владелец."""
        with self._lock:
            self._event_seq += 1
            ev = dict(payload or {})
            ev["id"] = self._event_seq
            ev["task_id"] = int(task_id) if task_id is not None else None
            ev["type"] = str(etype)
            ev["ts"] = _now_iso()
            self._events.append(ev)
            if len(self._events) > self.max_events:
                del self._events[: len(self._events) - self.max_events]
        if etype in _ENGINE_KINDS:
            self._engine_event(ev["task_id"], etype, ev)
        return ev

    def _engine_event(self, task_id, kind: str, payload: dict) -> None:
        """Best-effort запись в engine_events (schema_v3); без неё движок работает."""
        try:
            self.store.execute(
                "INSERT INTO engine_events(task_id, worker_id, kind, payload) "
                "VALUES(?,?,?,?)",
                (task_id, self.worker_id, kind,
                 json.dumps(payload or {}, ensure_ascii=False, default=str)[:4000]))
        except Exception:  # noqa: BLE001
            pass

    def _drain_all(self) -> None:
        with self._lock:
            ctxs = list(self._active.values())
        for ctx in ctxs:
            self._drain_ctx(ctx)

    def _drain_ctx(self, ctx: TaskCtx) -> None:
        """Перенести события per-task Queue в общий журнал (task_id — от владельца)."""
        while True:
            try:
                ev = ctx.events.get_nowait()
            except _q.Empty:
                return
            except Exception:  # noqa: BLE001
                return
            if not isinstance(ev, dict):
                ev = {"type": "raw", "value": str(ev)[:500]}
            payload = dict(ev)
            etype = str(payload.pop("type", "event") or "event")
            payload.pop("task_id", None)   # владелец очереди — источник истины
            self._journal(ctx.task_id, etype, payload)

    def _note_error(self, where: str, exc: BaseException) -> None:
        msg = "%s: %s: %s" % (where, type(exc).__name__, exc)
        with self._lock:
            self._last_error = msg[:500]
        self._journal(None, "engine_error", {"where": where, "error": msg[:500]})

    # ------------------------------------------------------------ служебное
    def _count_status(self, statuses) -> int:
        try:
            ph = ",".join("?" for _ in statuses)
            v = self.store.query_one(
                "SELECT COUNT(*) FROM task_queue WHERE status IN (%s)" % ph,
                tuple(statuses))
            return int(v or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _snapshot_locked(self) -> dict:
        now_mono = time.monotonic()
        active = []
        for run_id in sorted(self._active):
            ctx = self._active[run_id]
            active.append({
                "task_id": ctx.task_id,
                "level": ctx.level,
                "session_id": ctx.session_id,
                "worker_id": ctx.worker_id,
                "started_at": ctx.started_at,
                "elapsed_sec": round(max(0.0, now_mono - ctx.started_mono), 3),
                "status": "running",
            })
        th = self._tick_thread
        return {
            "running": bool(self._started and th is not None and th.is_alive()),
            "max_parallel": int(self.max_parallel),
            "worker_id": self.worker_id,
            "level": self.level,
            "n_active": len(active),
            "active": active,
            "queued": self._count_status(("wait", "new")),
            "done": self._done,
            "failed": self._failed,
            "canceled": self._canceled,
            "reaped_total": self._reaped_total,
            "ticks": self._ticks,
            "last_error": self._last_error,
        }


# S5B_APPLIED_1
# -*- coding: utf-8 -*-
"""s5b — блок выбора режима саб-агентов (0.9.0, bravo).

GO человека (HR 71aa00f8, 70278415; расширение 0.9.5 по HR 1ffb7aa0):
  basic/mid — саб-агенты = ТОЛЬКО воркеры (простые саб-исполнители finish-задач
  основных агентов; 0/2/4), доп-команда НЕдоступна;
  high — ВЫБОР: 0/2/4 воркера ЛИБО доп-команда 3 (координатор+исполнитель+ревьювер/
  критик) или 5 (3 исполнителя + 1 ревьювер + 1 координатор). Не оба сразу.
Пилот: выбор в интерфейсе; команды >1 — потому что суб-БД отдельная (P1, s4 key_gemma).

АДДИТИВНО: публичный контракт Dispatcher не меняется; все функции tolerant
(любой мусор -> ближайший дефолт), stdlib-only (тесты/фrozen).
"""
import json as _s5b_json

__all__ = __all__ + [
    "subagents_mode_for", "subagents_team_size", "team_composition",
    "subagents_plan",
]

S5B_TEAM_SIZES = (3, 5)
# 3 = 1 coordinator + 1 executor + 1 reviewer; 5 = 1 coordinator + 3 executor + 1 reviewer
S5B_TEAM_COMPOSITION = {
    3: {"coordinator": 1, "executor": 1, "reviewer": 1},
    5: {"coordinator": 1, "executor": 3, "reviewer": 1},
}


def _s5b_opts_raw(level, level_opts):
    """-> raw dict level_opts (tolerant: str/None/мусор -> {})."""
    if isinstance(level_opts, dict):
        return level_opts
    if isinstance(level_opts, str):
        s = level_opts.strip()
        if not s or s == "{}":
            return {}
        try:
            d = _s5b_json.loads(s)
            return d if isinstance(d, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _s5b_level(level) -> str:
    lv = str(level or "").strip().lower()
    if lv == "medium":
        lv = "mid"
    return lv if lv in ("basic", "mid", "high") else "basic"


def _s5b_bool(v) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on", "да", "вкл")
    return False


def subagents_mode_for(level, level_opts=None) -> str:
    """Режим саб-агентов для уровня. -> "workers" | "team" | "none".

    basic  -> "workers" (0.9.5 HR 1ffb7aa0): воркеры 0/2/4 — саб-исполнители finish_task
    mid    -> "workers" (count 0/2/4; team НЕдоступен)
    high   -> "team" если level_opts.sub_team, иначе "workers" (0/2/4) — инвариант (b):
              ЛИБО workers ЛИБО team, не оба сразу.
    """
    lv = _s5b_level(level)
    raw = _s5b_opts_raw(None, level_opts)
    # 0.9.5: basic/mid — воркеры доступны (договорённость HR 1ffb7aa0);
    # реального спавна нет при worker_count=0 — решает subagents_plan.
    if lv in ("basic", "mid"):
        return "workers"
    if lv == "high":
        # 0.9.19 FIX-5 (SPEC §5): team гейтится allow_extra (raw)
        if _s5b_bool(raw.get("sub_team")) and _s5b_bool(raw.get("allow_extra")):
            return "team"
        return "workers"
    return "none"


def subagents_team_size(level_opts=None) -> int:
    """Размер доп-команды high: 3 (default) | 5. Мусор/отсутствие -> 3."""
    raw = _s5b_opts_raw(None, level_opts)
    v = raw.get("sub_team_size")
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 3
    return n if n in S5B_TEAM_SIZES else 3


def team_composition(size) -> dict:
    """Состав команды по размеру: 3 -> 1 coord+1 exec+1 review; 5 -> 1 coord+3 exec+1 review."""
    try:
        n = int(size)
    except (TypeError, ValueError):
        n = 3
    return dict(S5B_TEAM_COMPOSITION.get(n, S5B_TEAM_COMPOSITION[3]))


def subagents_plan(level, level_opts=None) -> dict:
    """Сводка режима саб-агентов (для UI/логи): {mode, worker_count, team_size, roles}."""
    mode = subagents_mode_for(level, level_opts)
    plan = {"mode": mode, "worker_count": 0, "team_size": None, "roles": None}
    if mode == "workers":
        raw = _s5b_opts_raw(None, level_opts)
        w = raw.get("workers") if isinstance(raw.get("workers"), dict) else {}
        lv = _s5b_level(level)
        # 0.9.5 (HR 1ffb7aa0): потолок 4 воркера на всех уровнях
        ceiling = {"basic": 4, "mid": 4, "high": 4}.get(lv, 0)
        try:
            cnt = int(w.get("count"))
        except (TypeError, ValueError):
            cnt = 0
        plan["worker_count"] = max(0, min(cnt, ceiling)) if _s5b_bool(w.get("enabled")) else 0
    elif mode == "team":
        size = subagents_team_size(level_opts)
        plan["team_size"] = size
        plan["roles"] = team_composition(size)
    return plan


def _s5b_spawn_subteam(dsp, row, opts, result_tail):
    """Best-effort спавн суб-команды (high + sub_team) в СУБ-БД. Никогда не бросает.

    dsp = экземпляр Dispatcher. Вызывается в конце _run_task (после loop.run).
    """
    try:
        if subagents_mode_for(row.get("level"), row.get("level_opts")) != "team":
            return None
        # 0.9.6 (d7152571 P0-H2 ['3DB-096']): суб-команда s5b идёт в БД воркеров
        # <stem>_workers.sqlite (триада БД: main/workers/extra); миграция sub->
        # workers = rename при первом старте (store.migrate_dir_3db).
        from hive_agent.store import subagents_db_path  # ленивый (frozen-раскладка)
        from hive_agent.store import workers_db_path, migrate_dir_3db
        from kg_swarm_v3 import SwarmV3, subteam_spawn
        migrate_dir_3db(getattr(dsp.store, "db_path", None))
        sub_db = workers_db_path(getattr(dsp.store, "db_path", None))
        sw = SwarmV3(sub_db)
        tid = int(row["id"])
        models = (opts or {}).get("models") or {}
        size = subagents_team_size(row.get("level_opts"))
        raw_opts = _s5b_opts_raw(None, row.get("level_opts")) or {}
        ids = subteam_spawn(
            sw, main_task_id=tid, size=size,
            prompt=(row.get("prompt") or "")[:4000],
            parent_result=_tail(result_tail) or "",
            models=models,
            mode=("sequential" if raw_opts.get("sub_team_mode") == "sequential"
                  else "parallel"),
                    custom_names=(opts or {}).get("custom_names") or None,
        )
        if ids:
            dsp._journal(tid, "subteam_spawned", {
                "sub_db": sub_db, "size": size, "ids": ids,
            })
        return ids
    except Exception as exc:  # noqa: BLE001 — спавн не валит основную задачу
        dsp._note_error("subteam_spawn", exc)
        return None


def _s5b_spawn_extra(dsp, row, opts, result_tail):
    """0.9.6 (d7152571 P0-H2, W3B-096): best-effort спавн ДОП-РОЯ (extra_team)
    в ТРЕТЬЮ БД <stem>_extra.db. Никогда не бросает. Включается человеком
    галочкой «доп-рой» в high-настройках (UI 0.9.6); XOR c sub_team
    (kg_level_opts: sub_team=on -> extra_team=off).
    """
    try:
        opts = opts or {}
        extra_cfg = opts.get("extra_team") if isinstance(opts, dict) else None
        # 0.9.19 FIX-5 (SPEC §5): extra_team гейтится allow_extra (raw из row)
        _ae_x = _s5b_bool(_s5b_opts_raw(None, (row or {}).get("level_opts")).get("allow_extra"))
        # 0.9.20 (HTQ 19676504): доп. команда нужна, когда min_agents задачи
        # БОЛЬШЕ числа основных агентов; иначе хватает peer-2-peer основных.
        _need_extra = _min_agents_of(row) > _main_agents_count()
        if not (isinstance(extra_cfg, dict) and extra_cfg.get("enabled")
                and _ae_x and _need_extra):
            return None
        from hive_agent.store import extraagents_db_path, open_store_for_role  # W4D-096
        from kg_swarm_v3 import SwarmV3, subteam_spawn
        _main_db = (getattr(dsp.store, "db_path", None)
                    or (getattr(dsp.queue, "db_path", "") or ""))
        extra_db = extraagents_db_path(_main_db)
        # фабрика ролей: Store со ВСЕМИ схемами (schema.sql+v2+v4) — файл создаётся
        # и разгоняется полноценно, а не только v3-таблицами SwarmV3.
        _stx = open_store_for_role("extra", _main_db)
        try:
            _stx.close()
        except Exception:
            pass
        sw = SwarmV3(extra_db)
        tid = int(row["id"])
        models = (opts or {}).get("models") or {}
        size = int(extra_cfg.get("size") or 3)
        if size not in (3, 5):
            size = 3
        ids = subteam_spawn(
            sw, main_task_id=tid, size=size,
            prompt=(row.get("prompt") or "")[:4000],
            parent_result=_tail(result_tail) or "",
            models=models,
            mode="parallel",
                    custom_names=(opts or {}).get("custom_names") or None,
        )
        if ids:
            dsp._journal(tid, "extra_team_spawned", {
                "extra_db": extra_db, "size": size, "ids": ids,
            })
        return ids
    except Exception as exc:  # noqa: BLE001 — спавн не валит основную задачу
        dsp._note_error("extra_team_spawn", exc)
        return None
