-- hive_agent schema v1 (sqlite). Канон: f4469eda_s2v2_schema.sql
PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT OR IGNORE INTO schema_meta (key, value) VALUES ('schema_version', '1');
INSERT OR IGNORE INTO schema_meta (key, value) VALUES ('app', 'hive_agent');

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    title TEXT,
    task TEXT NOT NULL,
    model TEXT NOT NULL,
    workdirs TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','done','stopped','error')),
    stop_reason TEXT,
    steps_used INTEGER NOT NULL DEFAULT 0,
    max_steps INTEGER NOT NULL DEFAULT 20,
    config_json TEXT NOT NULL DEFAULT '{}',
    duration_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_sessions_created ON sessions (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_status  ON sessions (status);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    step INTEGER NOT NULL DEFAULT 0,
    role TEXT NOT NULL CHECK (role IN ('system','user','assistant','tool')),
    content TEXT,
    reasoning TEXT,
    tool_calls TEXT NOT NULL DEFAULT '[]',
    tool_call_id TEXT,
    name TEXT,
    model TEXT,
    finish_reason TEXT,
    created_at TEXT NOT NULL,
    -- 0.9.17 P3: токены LLM-вызова и имя агента (таблица usage НЕ меняется)
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    total_tokens INTEGER,
    agent TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages (session_id, id);
CREATE INDEX IF NOT EXISTS idx_messages_toolcall ON messages (tool_call_id);

CREATE TABLE IF NOT EXISTS tool_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    message_id INTEGER,
    tool_call_id TEXT,
    name TEXT NOT NULL,
    args TEXT NOT NULL DEFAULT '{}',
    ok INTEGER,
    result TEXT,
    latency_ms INTEGER,
    confirmed_by_user INTEGER,
    ts TEXT NOT NULL,
    -- 0.9.17 P3: токены LLM-вызова, породившего инструмент, и имя агента
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    total_tokens INTEGER,
    agent TEXT
);
CREATE INDEX IF NOT EXISTS idx_tool_events_session ON tool_events (session_id, id);

CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER,
    ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_session ON usage (session_id, id);
CREATE INDEX IF NOT EXISTS idx_usage_model   ON usage (model);

CREATE TABLE IF NOT EXISTS rag_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file TEXT NOT NULL,
    heading TEXT,
    chunk_index INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    embedding BLOB,
    dim INTEGER NOT NULL DEFAULT 4096,
    model TEXT,
    n_chars INTEGER NOT NULL DEFAULT 0,
    meta TEXT NOT NULL DEFAULT '{}',
    ingested_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (source_file, sha256)
);
CREATE INDEX IF NOT EXISTS idx_rag_sha    ON rag_chunks (sha256);
CREATE INDEX IF NOT EXISTS idx_rag_source ON rag_chunks (source_file);

CREATE TABLE IF NOT EXISTS rag_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    model TEXT NOT NULL DEFAULT 'qwen3-embedding-8b-df',
    dim INTEGER NOT NULL DEFAULT 4096,
    top_k INTEGER NOT NULL DEFAULT 5,
    min_score REAL NOT NULL DEFAULT 0.20,
    chunk_size INTEGER NOT NULL DEFAULT 2000,
    chunk_overlap INTEGER NOT NULL DEFAULT 200,
    embed_batch INTEGER NOT NULL DEFAULT 32,
    rerank_model TEXT NOT NULL DEFAULT 'bge-reranker-df',
    rerank_enabled INTEGER NOT NULL DEFAULT 0,
    api_base TEXT NOT NULL DEFAULT 'https://api.aihive.dfcloud.ru/v1',
    updated_at TEXT NOT NULL
);
INSERT OR IGNORE INTO rag_settings (id, updated_at) VALUES (1, strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'));

CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
    kind TEXT NOT NULL DEFAULT 'note' CHECK (kind IN ('note','checkpoint')),
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    done TEXT,
    results TEXT,
    remaining TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notes_session ON notes (session_id, id);
CREATE INDEX IF NOT EXISTS idx_notes_kind    ON notes (kind, created_at);

DROP VIEW IF EXISTS v_session_usage;
CREATE VIEW IF NOT EXISTS v_session_usage AS
SELECT s.id AS session_id, s.model AS model, COUNT(u.id) AS llm_calls,
       COALESCE(SUM(u.prompt_tokens),0) AS prompt_tokens,
       COALESCE(SUM(u.completion_tokens),0) AS completion_tokens,
       COALESCE(SUM(u.total_tokens),0) AS total_tokens,
       COALESCE(SUM(u.cached_tokens),0) AS cached_tokens,
       COALESCE(SUM(u.latency_ms),0) AS llm_ms,
       CASE WHEN COALESCE(SUM(u.latency_ms),0) > 0
            THEN ROUND(SUM(u.completion_tokens)*1000.0/SUM(u.latency_ms),2) ELSE 0 END AS tok_per_sec
FROM sessions s LEFT JOIN usage u ON u.session_id = s.id
GROUP BY s.id, s.model;

DROP VIEW IF EXISTS v_session_tools;
CREATE VIEW IF NOT EXISTS v_session_tools AS
SELECT session_id, COUNT(*) AS tool_calls,
       COALESCE(SUM(ok = 1),0) AS ok_calls,
       COALESCE(SUM(ok = 0),0) AS failed_calls,
       COALESCE(SUM(confirmed_by_user = 0),0) AS denied_calls,
       COALESCE(AVG(latency_ms),0) AS avg_latency_ms
FROM tool_events GROUP BY session_id;

-- 0.9.15.1 (P0-3, ревью qwen4-max): agent_audit — append-only аудит
-- control-plane. Пишет ТОЛЬКО клиент (Store.append_audit); агенту таблица
-- запрещена denylist-ом (hive_agent/control_plane.py). Цепочка целостности:
-- hash = sha256(prev_hash + row).
CREATE TABLE IF NOT EXISTS agent_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    task_id TEXT,
    session_id TEXT,
    tool TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT,
    hash TEXT NOT NULL,
    prev_hash TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_agent_audit_ts   ON agent_audit (ts);
CREATE INDEX IF NOT EXISTS idx_agent_audit_task ON agent_audit (task_id);
