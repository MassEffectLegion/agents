-- beechat_agent schema v2 (sqlite) — аддитивное расширение v1 под задачу 199251a8 (v0.5.0)
-- ПРАВИЛА: (1) только ADD (новые таблицы/индексы/вьюхи/колонки), НИКАКИХ DROP/ALTER типовой;
--          (2) идемпотентность: всё IF NOT EXISTS / INSERT OR IGNORE;
--          (3) старые таблицы v1 (sessions, messages, tool_events, usage, rag_chunks,
--              rag_settings, notes, schema_meta) НЕ переименовываются и НЕ удаляются;
--          (4) переносимые понятия названы ТАК ЖЕ, как у основных агентов в PostgreSQL
--              (human_request / task_queue / task_plans / checkpoints / coordination /
--              lives / artifacts) — это выполняет п.1 ТЗ «в БД те же таблицы, что у основных агентов»;
--          (5) секреты сюда НЕ пишутся (только ссылки на config/DPAPI).
-- Версия фиксируется в schema_meta.schema_version = '2' модулем migrate_v1_to_v2.py.

-- ===== П.5 планировщик: очередь задач пользователя =========================
CREATE TABLE IF NOT EXISTS task_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    prompt TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'basic' CHECK (level IN ('basic','mid','high')),  -- п.7 ТЗ
    status TEXT NOT NULL DEFAULT 'wait'
        CHECK (status IN ('wait','new','in_progress','waiting_human','need_confirm_close','done','failed','canceled')),
    priority INTEGER NOT NULL DEFAULT 5,              -- 1 = важнее
    scheduled_at TEXT,                                -- ISO8601 NULL = сразу
    started_at TEXT, finished_at TEXT,
    session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
    level_opts TEXT NOT NULL DEFAULT '{}',            -- {"model_a":..,"model_b":..,"workers":2,"mode":"parallel|serial"}
    max_cost_rub REAL, max_minutes INTEGER,           -- бюджет задачи (п.7 риск стоимости)
    cost_rub REAL NOT NULL DEFAULT 0, elapsed_sec INTEGER NOT NULL DEFAULT 0,
    close_confirmed INTEGER NOT NULL DEFAULT 0,       -- «подтвердить закрытие» (п.5 ТЗ)
    result_tail TEXT,
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);
CREATE INDEX IF NOT EXISTS idx_tq_claim ON task_queue (status, priority, scheduled_at);
CREATE INDEX IF NOT EXISTS idx_tq_created ON task_queue (created_at DESC);

-- История действий агента по задаче (п.5: «в очереди можно посмотреть историю действий»)
CREATE TABLE IF NOT EXISTS task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES task_queue(id) ON DELETE CASCADE,
    session_id TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('start','tool','question','answer','info','error','finish','sleep','wakeup','budget')),
    payload TEXT NOT NULL DEFAULT '{}',
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);
CREATE INDEX IF NOT EXISTS idx_tr_task ON task_runs (task_id, id);

-- ===== П.3 долгая жизнь: чекпоинты «я» (аналог analyst_daemon_queue) ========
CREATE TABLE IF NOT EXISTS checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent TEXT NOT NULL DEFAULT 'main',
    task_id INTEGER REFERENCES task_queue(id) ON DELETE SET NULL,
    session_id TEXT,
    done TEXT NOT NULL DEFAULT '[]',
    remaining TEXT NOT NULL DEFAULT '[]',
    key_facts TEXT NOT NULL DEFAULT '[]',
    artifacts TEXT NOT NULL DEFAULT '[]',
    restart_reason TEXT,
    reasoning TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);
CREATE INDEX IF NOT EXISTS idx_cp_agent ON checkpoints (agent, created_at DESC);

-- Канал вопросов человеку (аналог human_request; в UI = «вопрос требует ответа»)
CREATE TABLE IF NOT EXISTS human_request (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER REFERENCES task_queue(id) ON DELETE SET NULL,
    session_id TEXT,
    status TEXT NOT NULL DEFAULT 'wait' CHECK (status IN ('wait','new','answered','done','canceled')),
    quest TEXT NOT NULL,
    human_response TEXT,
    kind TEXT NOT NULL DEFAULT 'question' CHECK (kind IN ('question','confirm_close','permission','info')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    answered_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_hr_status ON human_request (status, created_at DESC);

-- Журнал переходов/действий (аналог agent_coordination) — одна строка на событие
CREATE TABLE IF NOT EXISTS coordination (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent TEXT NOT NULL DEFAULT 'main',
    topic TEXT NOT NULL,
    action TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);
CREATE INDEX IF NOT EXISTS idx_coord_topic ON coordination (topic, id DESC);

-- ===== П.6 сон/живость (аналоги lives / sleep_state) ========================
CREATE TABLE IF NOT EXISTS lives (
    agent_name TEXT PRIMARY KEY,
    last_heartbeat_at TEXT NOT NULL,
    restart_count INTEGER NOT NULL DEFAULT 0,
    note TEXT
);
CREATE TABLE IF NOT EXISTS sleep_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    sleeping INTEGER NOT NULL DEFAULT 0,
    wake_at TEXT,
    need_work INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);
INSERT OR IGNORE INTO sleep_state (id) VALUES (1);

-- ===== П.2 самомодификация: инструменты агента, ждут подтверждения человеком =
CREATE TABLE IF NOT EXISTS tools_pending (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    file TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    purpose TEXT,
    selftest TEXT,                       -- {"ok":true,"stdout_tail":..,"error":..}
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','approved','rejected','revoked')),
    decided_by TEXT, decided_at TEXT, note TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);
CREATE INDEX IF NOT EXISTS idx_tp_status ON tools_pending (status, created_at DESC);

-- Артефакты (пути/ссылки, аналог artifacts)
CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER REFERENCES task_queue(id) ON DELETE SET NULL,
    session_id TEXT,
    name TEXT NOT NULL,
    path TEXT,
    kind TEXT NOT NULL DEFAULT 'file',
    meta TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);
CREATE INDEX IF NOT EXISTS idx_art_task ON artifacts (task_id, id DESC);

-- ===== П.7 режимы: ворон-сессии (подзадачи воркеров) ========================
CREATE TABLE IF NOT EXISTS worker_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES task_queue(id) ON DELETE CASCADE,
    name TEXT,   -- 0.9.8 G20.7 (0b330c39): имя исполнителя (НАТО/custom)
    role TEXT NOT NULL DEFAULT 'worker' CHECK (role IN ('orchestrator','worker','peer')),
    slot INTEGER NOT NULL DEFAULT 0,
    model TEXT,
    prompt TEXT,
    status TEXT NOT NULL DEFAULT 'new'
        CHECK (status IN ('new','running','done','failed','canceled')),
    result TEXT, error TEXT,
    session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
    started_at TEXT, finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_wj_task ON worker_jobs (task_id, status);

-- Профили инструментов (п.7/п.4: наборы вместо плоского tools_allowed)
CREATE TABLE IF NOT EXISTS tool_profiles (
    name TEXT PRIMARY KEY,
    title TEXT,
    tools TEXT NOT NULL DEFAULT '[]',   -- ["read_local_file_chunked", ...] или ["*"]
    is_builtin INTEGER NOT NULL DEFAULT 1,
    note TEXT
);
INSERT OR IGNORE INTO tool_profiles (name, title, tools, is_builtin, note) VALUES
 ('minimal','Ядро-минимум (офис без доступов)','["run_python_script","read_local_file_chunked","write_local_file","list_files_in_directory","sqlite_query","sqlite_execute","sqlite_schema","rag_search","tool_draft","tool_selftest","tool_propose","sleep_watch"]',1,'п.1/п.2 ТЗ: тем, чем агент сам себя достраивает'),
 ('office','Офис: +Confluence/Jira/ITCRM','["*"]',1,'полный набор минус инфраструктурные'),
 ('infra','Инфра: +SSH/PostgreSQL/HTTP','["*"]',1,'для рабочих машин с доступом');

-- Настройки приложения (ключ-значение; СЕКРЕТОВ ЗДЕСЬ НЕТ — только маскированные/ссылки)
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'general' CHECK (kind IN ('general','model','path','ui','limit')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);

-- ===== Вьюхи для UI =========================================================
DROP VIEW IF EXISTS v_task_board;
CREATE VIEW v_task_board AS
SELECT q.id, q.title, q.level, q.status, q.priority, q.scheduled_at, q.started_at, q.finished_at,
       q.close_confirmed, q.cost_rub, q.elapsed_sec,
       (SELECT COUNT(*) FROM task_runs r WHERE r.task_id = q.id) AS n_events,
       (SELECT COUNT(*) FROM human_request h WHERE h.task_id = q.id AND h.status IN ('wait','new')) AS n_questions,
       (SELECT COUNT(*) FROM worker_jobs w WHERE w.task_id = q.id AND w.status = 'running') AS n_workers
FROM task_queue q;

DROP VIEW IF EXISTS v_next_runnable;
CREATE VIEW v_next_runnable AS
SELECT id, title, level, priority, scheduled_at, session_id, level_opts
FROM task_queue
WHERE status IN ('wait','new')
  AND (scheduled_at IS NULL OR scheduled_at <= strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
ORDER BY priority ASC, scheduled_at ASC NULLS FIRST, id ASC;

DROP VIEW IF EXISTS v_tool_pending_view;
CREATE VIEW v_tool_pending_view AS
SELECT name, file, substr(sha256,1,16) AS sha16, purpose, status, created_at,
       CASE WHEN status = 'pending' THEN 1 ELSE 0 END AS needs_human
FROM tools_pending ORDER BY status = 'pending' DESC, created_at DESC;
