-- beechat_agent schema v4 (sqlite) — АДДИТИВНОЕ расширение v3 (079a96cf, BeeChat 0.6.1)
-- task_queue.role/logic (R5/R6) + task_usage (R6: «потрачено» read-only) + вьюха.
--
-- ПРАВИЛА те же, что v2/v3: только ADD; никаких DROP/ALTER типов; секретов нет;
-- версия в schema_meta.schema_version = '4' (migrate_v3_to_v4.py).
-- Прямой прогон файла — только на свежей БД v3 (sqlite не умеет ADD COLUMN IF NOT EXISTS).

ALTER TABLE task_queue ADD COLUMN role TEXT;
ALTER TABLE task_queue ADD COLUMN logic TEXT;

CREATE TABLE IF NOT EXISTS task_usage (
    task_id INTEGER PRIMARY KEY,
    steps_used INTEGER NOT NULL DEFAULT 0,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    cost_rub REAL NOT NULL DEFAULT 0.0,
    elapsed_sec INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);

DROP VIEW IF EXISTS v_task_usage_board;
CREATE VIEW v_task_usage_board AS
SELECT q.id, q.title, q.prompt, q.level, q.status, q.priority, q.role, q.logic,
       q.worker_id, q.lease_until, q.attempt,
       q.created_at, q.started_at, q.finished_at, q.result_tail, q.error,
       COALESCE(u.steps_used, 0) AS steps_used,
       COALESCE(u.tokens_used, 0) AS tokens_used,
       COALESCE(u.cost_rub, q.cost_rub, 0.0) AS cost_rub,
       COALESCE(u.elapsed_sec, q.elapsed_sec, 0) AS elapsed_sec,
       (SELECT COUNT(*) FROM worker_jobs w WHERE w.task_id = q.id
          AND w.status = 'running') AS n_workers,
       (SELECT COUNT(*) FROM human_request h WHERE h.task_id = q.id
          AND h.status IN ('wait','new')) AS n_questions
FROM task_queue q
LEFT JOIN task_usage u ON u.task_id = q.id;

CREATE INDEX IF NOT EXISTS idx_task_usage_updated ON task_usage(updated_at);
