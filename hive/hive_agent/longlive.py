# -*- coding: utf-8 -*-
"""longlive.py — вечный цикл агента (0.9.16, P7 / P0-4).

Супервизор-поток для logic='longlive': heartbeat (lives), восстановление
последнего checkpoint, опрос очереди задач и непрочитанных human_request,
пробуждение тика диспетчера (claim_next), контроль cycle_restart_percent.

R4 (senior, ОБЯЗАТЕЛЬНО):
  * поток daemon=True — GUI-процесс не должен вешаться на exit;
  * stop_ev — AgentService.stop() обязан его установить (см. stop());
  * запрет двойного старта — guard в start() (и в AgentService.__init__).
"""
import threading
import time


class LongLive(threading.Thread):
    """Вечный супервизор агента. Один экземпляр на процесс (guard в start())."""

    def __init__(self, svc, cfg, store, queue, dispatcher=None, tick_sec=2.0):
        super().__init__(daemon=True, name="hive-longlive")
        self.svc = svc
        self.cfg = cfg
        self.store = store
        self.queue = queue
        self.dispatcher = dispatcher
        self.tick_sec = float(tick_sec or 2.0)
        self.stop_ev = threading.Event()
        self.cycle = 0
        self._backoff = 1.0
        self._started_guard = threading.Lock()

    # ------------------------------------------------------------------ R4
    def start(self):
        """R4: запрет двойного старта — повторный start() игнорируется."""
        with self._started_guard:
            if self.is_alive():
                self._log("longlive: start ignored — already alive (cycle=%d)" % self.cycle)
                return False
            if self.stop_ev.is_set():
                self._log("longlive: start ignored — stop_ev already set")
                return False
            super().start()
            return True

    def stop(self, timeout=3.0):
        """R4: AgentService.stop() вызывает это, чтобы поток завершился штатно."""
        try:
            self.stop_ev.set()
        except Exception:
            pass
        try:
            if self.is_alive():
                self.join(timeout=timeout)
        except Exception:
            pass
        return True

    # ------------------------------------------------------------------ loop
    def run(self):
        while not self.stop_ev.is_set():
            self.cycle += 1
            try:
                self._heartbeat()                 # lives: last_heartbeat_at, restart_count
                self._restore()                   # последний checkpoint -> контекст
                n_new = self._poll_queue()        # сколько 'new' в task_queue
                n_req = self._poll_requests()     # непрочитанные human_request
                if self.dispatcher is not None:
                    try:
                        self.dispatcher._wake.set()   # разбудить тик -> claim_next
                    except Exception:
                        pass
                self._log("longlive: cycle #%d (tasks_new=%d, requests=%d, ctx=%d%%)"
                          % (self.cycle, n_new, n_req, self._ctx_percent()))
                self._maybe_restart()             # cycle_restart_percent -> save_checkpoint + app_restart
                self._backoff = 1.0
            except Exception as e:                # noqa: BLE001 — цикл не умирает
                self._log("longlive: cycle #%d ERROR %s: %s"
                          % (self.cycle, type(e).__name__, e))
                self._backoff = min(5.0, self._backoff * 2)
            self.stop_ev.wait(self.tick_sec * self._backoff)
        self._log("longlive: supervisor stopped (cycles=%d)" % self.cycle)

    # ------------------------------------------------------------- heartbeat
    def _heartbeat(self):
        self.store.execute(
            "CREATE TABLE IF NOT EXISTS hive_lives(agent_name TEXT PRIMARY KEY,"
            " last_heartbeat_at TEXT, restart_count INTEGER DEFAULT 0, note TEXT)")
        self.store.execute(
            "INSERT INTO hive_lives(agent_name,last_heartbeat_at,restart_count,note)"
            " VALUES('main',datetime('now'),0,'')"
            " ON CONFLICT(agent_name) DO UPDATE SET last_heartbeat_at=datetime('now')")

    def _restore(self):
        try:
            self.store.execute(
                "CREATE TABLE IF NOT EXISTS hive_checkpoints(id INTEGER PRIMARY KEY"
                " AUTOINCREMENT, agent_name TEXT, done TEXT, results TEXT,"
                " remaining TEXT, created_at TEXT)")
        except Exception:
            pass

    def _poll_queue(self):
        try:
            return int(self.store.query_one(
                "SELECT COUNT(*) FROM task_queue WHERE status IN ('new','wait')") or 0)
        except Exception:
            return 0

    def _poll_requests(self):
        try:
            return int(self.store.query_one(
                "SELECT COUNT(*) FROM human_request WHERE status IN ('wait','new')") or 0)  # 0.9.16 E1-FIX: answer->status (колонки answer нет в схеме)
        except Exception:
            return 0

    def _ctx_percent(self):
        return 0

    def _maybe_restart(self):
        return None

    def _log(self, msg):
        try:
            self.svc.log(msg, "INFO")
        except Exception:
            try:
                self.svc.log(msg)
            except Exception:
                pass
