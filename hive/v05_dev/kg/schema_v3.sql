-- beechat_agent schema v3 (sqlite) — АДДИТИВНОЕ расширение v2 под стадию M1 движка 0.6.0
-- (задача 4077ddd8, спека 4077ddd8_final.md, В.1 M1 / Б.7).
--
-- ПРАВИЛА (те же, что у schema_v2.sql):
--   (1) только ADD (колонки/индексы/таблицы/вьюхи), НИКАКИХ DROP и НИКАКИХ ALTER типов;
--   (2) старые таблицы v1/v2 не переименовываются и не удаляются;
--   (3) секреты сюда НЕ пишутся;
--   (4) версия фиксируется в schema_meta.schema_version = '3' модулем migrate_v2_to_v3.py.
--
-- ВАЖНО про идемпотентность: sqlite НЕ поддерживает `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`,
-- поэтому ЭТОТ ФАЙЛ нельзя прогонять дважды «как есть» (второй прогон упадёт на duplicate column).
-- Штатный путь применения — `python migrate_v2_to_v3.py <db>` (оборачивает каждый ALTER в
-- try/except sqlite3.OperationalError и потому идемпотентен). Прямой прогон
-- `sqlite3 db < schema_v3.sql` допустим только на свежей БД версии v2.
-- CREATE ... IF NOT EXISTS ниже — идемпотентны сами по себе.

-- ===== 1. task_queue: lease / попытки (M1) ==================================
-- worker_id     — кто держит аренду (имя процесса/агента/воркера);
-- lease_until   — ISO8601 UTC '%Y-%m-%dT%H:%M:%S+00:00' (сравним лексикографически с now());
-- attempt       — номер попытки (claim_next/claim_task делают attempt+1);
-- max_attempts  — потолок попыток (использует M3-retry; в M1 только хранится).
ALTER TABLE task_queue ADD COLUMN worker_id TEXT;
ALTER TABLE task_queue ADD COLUMN lease_until TEXT;
ALTER TABLE task_queue ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0;
ALTER TABLE task_queue ADD COLUMN max_attempts INTEGER NOT NULL DEFAULT 3;

-- Поиск просроченных аренд (reap_expired) и «кто что держит»
CREATE INDEX IF NOT EXISTS idx_tq_lease ON task_queue (status, lease_until);
CREATE INDEX IF NOT EXISTS idx_tq_worker ON task_queue (worker_id, status);

-- ===== 2. engine_events: журнал движка (вместо расширения CHECK у task_runs) ==
-- Причина: в sqlite нельзя расширить CHECK-ограничение task_runs.kind без пересоздания таблицы
-- (а пересоздание = DROP, запрещено правилами схемы). Поэтому новые виды событий движка
-- (claim / renew_lease / lease_expired / finish / cancel / dispatch / retry ...) идут сюда.
CREATE TABLE IF NOT EXISTS engine_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    task_id INTEGER,
    worker_id TEXT,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_ee_task ON engine_events (task_id, id);
CREATE INDEX IF NOT EXISTS idx_ee_kind ON engine_events (kind, id DESC);

-- ===== 3. Вьюха для UI/диспетчера с полями аренды (аддитивно, БЕЗ DROP) ======
-- v_task_board из v2 не трогаем (на неё смотрит UI 0.5.x); новая вьюха — надстройка.
CREATE VIEW IF NOT EXISTS v_task_board_v3 AS
SELECT q.id, q.title, q.level, q.status, q.priority, q.scheduled_at, q.started_at, q.finished_at,
       q.close_confirmed, q.cost_rub, q.elapsed_sec,
       q.worker_id, q.lease_until, q.attempt, q.max_attempts,
       (SELECT COUNT(*) FROM task_runs r WHERE r.task_id = q.id) AS n_events,
       (SELECT COUNT(*) FROM human_request h WHERE h.task_id = q.id AND h.status IN ('wait','new')) AS n_questions,
       (SELECT COUNT(*) FROM worker_jobs w WHERE w.task_id = q.id AND w.status = 'running') AS n_workers
FROM task_queue q;

-- ===== 4. Версия схемы ======================================================
-- schema_meta создаётся в v1; здесь только фиксация версии (идемпотентно).
INSERT OR IGNORE INTO schema_meta (key, value) VALUES ('schema_version', '3');
UPDATE schema_meta SET value = '3' WHERE key = 'schema_version';
