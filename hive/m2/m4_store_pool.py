# -*- coding: utf-8 -*-
"""m4_store_pool.py — per-thread Store для hive 0.8.0 (M4, задача f32c37c9 / HR 377c53fb).

ПРОБЛЕМА 0.7.1 (serialize-on-lock): один общий Store на процесс -> ОДНО sqlite-соединение
+ RLock на каждую операцию; N потоков задач пишут по очереди (корректно, но не быстрее).

M4: каждый поток-задача получает СВОЙ Store (своё соединение). WAL + busy_timeout дают
безопасную конкурентную запись; лок остаётся только внутри SQLite на транзакции.

Совместимость:
  * ThreadStorePool.acquire() возвращает обычный Store (наследник), созданный В ВЫЗЫВАЮЩЕМ
    потоке — весь существующий код (Dispatcher._run_task, AgentLoop, budget) работает без правок;
  * конструирование Store сериализуется классовым локом (executescript-bootstrap идемпотентен,
    но не должен гоняться из N потоков одновременно);
  * release() закрывает соединение потока (короткоживущие task-потоки; fd не течёт);
  * engine.parallel=false -> диспетчеру передаётся plain Store = точный путь 0.7.1.
"""
from __future__ import annotations

import threading

try:
    from hive_agent.store import Store
except ImportError:  # dev-дерево m2/: Store ищем в родителе
    import os as _os
    import sys as _sys
    _here = _os.path.dirname(_os.path.abspath(__file__))
    for _cand in (_os.path.dirname(_here), _here):
        if _os.path.isfile(_os.path.join(_cand, "hive_agent", "store.py")):
            if _cand not in _sys.path:
                _sys.path.insert(0, _cand)
            break
    from hive_agent.store import Store  # noqa: F401  (повторный импорт после path-fix)

__all__ = ["ThreadStorePool", "ThreadStore"]


class ThreadStore(Store):
    """Store без повторного bootstrap'а v2/v3-схемы (schema уже поднята главным Store).

    Конструктор Store.__init__ всегда гоняет executescript(_load_schema()) +
    _bootstrap_v2 (идемпотентно, но с лишней записью). Для per-thread экземпляров
    схему пропускаем: таблицы гарантированно есть (главный Store их создал).
    """

    def __init__(self, db_path: str, schema_sql: str = None):
        self.db_path = db_path
        self._lock = threading.RLock()          # лок ЭТОГО соединения (как у Store)
        import sqlite3
        self.conn = sqlite3.connect(db_path, timeout=10.0, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        # схема НЕ применяется: главный Store уже поднял v1+v2+v3 (+v5-колонки M4);
        # schema_bootstrap-инфо для совместимости атрибутов:
        self.schema_bootstrap = {"applied": [], "backup": None, "skipped": True,
                                 "error": "", "was_v1": False}


class ThreadStorePool:
    """Пул per-thread Store'ов. acquire() обязан звать из потока-исполнителя задачи.

    Жизненный цикл: Dispatcher._run_task -> store = pool.acquire() -> ... -> finally:
    store.close(); pool.release(). conn'ы НЕ переиспользуются между задачами
    (task-потоки одноразовые) — pool существует ради сериализации создания и метрик.
    """

    _CREATE_LOCK = threading.Lock()   # классовый: executescript-bootstrap не гоняем

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._created = 0
        self._active = 0

    def acquire(self) -> ThreadStore:
        with ThreadStorePool._CREATE_LOCK:
            st = ThreadStore(self.db_path)
        with self._lock:
            self._created += 1
            self._active += 1
        return st

    def release(self, store=None) -> None:
        if store is not None:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass
        with self._lock:
            self._active = max(0, self._active - 1)

    def stats(self) -> dict:
        with self._lock:
            return {"db_path": self.db_path, "conns_created": self._created,
                    "active": self._active}

    # Контракт Store для кода, который не знает о пуле (не создаёт записи):
    def query_one(self, sql, params=()):
        raise NotImplementedError("ThreadStorePool: используйте pool.acquire()->ThreadStore")

    def close(self) -> None:
        """Совместимость: пул не держит долгоживущих conn — закрывать нечего."""
        return None
