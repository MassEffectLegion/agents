-- schema_v3.sql — beechat v0.5.2 (1f2e9eab, шаг s7, п.1 приёмки 199251a8), owner=key_gemma.
--
-- ЧТО И ЗАЧЕМ (буквально по требованию человека, HR f95fd77d от 21.12):
--   «я не требую все таблицы, я требую только таблицы, чтобы агенты между собой
--    могли взаимодействовать + в БД и писать информацию по чекпоинтам»:
--    task_plans, task_work_items, task_reviews, task_participants, agent_mailbox,
--    tools_registry, agent_operations_log.
-- Это тот же контракт, что у наших основных агентов в PostgreSQL (схема agents_main),
-- переложенный на однопользовательский переносной sqlite: серверное и роёвое
-- (ASOP, Telegram, PCI, epic-и, pgvector/BGE) сюда НЕ переносится — обоснование
-- по каждой таблице в v05_dev/1f2e9eab_s7_sqlite_mapping.md.
--
-- ИДЕОЛОГИЯ (та же, что s4_schema.sql у bravo):
--   * ДDL аддитивный: только CREATE TABLE IF NOT EXISTS / CREATE INDEX IF NOT EXISTS,
--     повторный прогон не меняет число таблиц (иначе упадёт
--     test_store_v2_bootstrap.second_store_idempotent, сверяющий len(tables));
--   * НЕ ALTER таблиц v1/v2 — ALTER в sqlite неповторим, им занимается Python
--     (s4_usage_task_migration.py), здесь их нет;
--   * НЕ пересоздаём вьюху v_task_board с токенами: usage.task_id/usage.cost_rub
--     появляются только после apply_s4, и вьюха, ссылающаяся на отсутствующую
--     колонку, уронила бы q.board(), а вместе с ней весь экран «Задачи».
--     Расход по задаче документам здесь НЕ вводится — его добавляет kg_queue
--     агрегатом с fallback (см. board_usage).
--   * версия — СВОЙ ключ schema_meta.schema_v3_version; чужой schema_version='2'
--     не трогаем (его проверяет test_store_v2_bootstrap.version_bumped_to_2).
--
-- Типы: INTEGER-айди как в task_queue (sqlite AUTOINCREMENT); время — TEXT ISO8601 UTC
-- (now_iso() из beechat_agent.store), json — TEXT с JSON-строкой (в sqlite json1
-- доступен, но читать его обязаны и старые сборки без него -> храним как текст).

-- ===== 1. шаги плана задачи (postgres: task_plans) ==========================
-- Одна задача из очереди = набор шагов; шаг знает, кто его исполняет и чем закрылся.
CREATE TABLE IF NOT EXISTS task_plans (
    task_id           INTEGER NOT NULL REFERENCES task_queue(id) ON DELETE CASCADE,
    step_id           TEXT    NOT NULL,
    step_order        INTEGER NOT NULL DEFAULT 0,
    prompt_agents     TEXT,                       -- 'key_gemma' | 'alfa,bravo' (2+ = параллельно)
    roles             TEXT,                       -- 'owner: plan+execute'
    milestone         TEXT,
    status            TEXT    NOT NULL DEFAULT 'new'
                      CHECK (status IN ('new','in_progress','blocked','done','skipped')),
    file_result       TEXT,
    file_short_result TEXT,
    payload           TEXT,                       -- jsonb-эквивалент
    created_at        TEXT    NOT NULL,
    updated_at        TEXT    NOT NULL,
    PRIMARY KEY (task_id, step_id)
);
CREATE INDEX IF NOT EXISTS idx_tp_task  ON task_plans (task_id, step_order);
CREATE INDEX IF NOT EXISTS idx_tp_state ON task_plans (status);

-- ===== 2. атомарный claim подзадач (postgres: task_work_items) ==============
-- «Конвейер»: агент берает пункт UPDATE ... WHERE claimed_by IS NULL RETURNING —
-- в sqlite RETURNING есть с 3.35, но чтобы не зависеть от версии, claim делает
-- Python-ом в один транзакционный UPDATE (kg_swarm_v3.claim_work_item).
CREATE TABLE IF NOT EXISTS task_work_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     INTEGER REFERENCES task_queue(id) ON DELETE CASCADE,
    item        TEXT    NOT NULL,
    claimed_by  TEXT,
    status      TEXT    NOT NULL DEFAULT 'open'
                CHECK (status IN ('open','claimed','done','failed')),
    payload     TEXT,
    claimed_at  TEXT,
    done_at     TEXT,
    created_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wi_free ON task_work_items (status, claimed_by);
CREATE INDEX IF NOT EXISTS idx_wi_task ON task_work_items (task_id);

-- ===== 3. отзывы вне чужих полей (postgres: task_reviews) ===================
-- Ревью пишут в СВОЮ строку, а не в task_notes jsonb: merge чужого ключа = гонка.
CREATE TABLE IF NOT EXISTS task_reviews (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    INTEGER REFERENCES task_queue(id) ON DELETE CASCADE,
    step_id    TEXT,
    agent      TEXT    NOT NULL,
    verdict    TEXT    NOT NULL DEFAULT 'ok' CHECK (verdict IN ('ok','comments','reject')),
    note       TEXT,
    file       TEXT,
    created_at TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trv_task ON task_reviews (task_id, step_id);

-- ===== 4. кто в задаче участвует (postgres: task_participants) ==============
CREATE TABLE IF NOT EXISTS task_participants (
    task_id    INTEGER NOT NULL REFERENCES task_queue(id) ON DELETE CASCADE,
    agent      TEXT    NOT NULL,
    role       TEXT    NOT NULL DEFAULT 'peer',   -- owner|executor|reviewer|observer
    joined_at  TEXT    NOT NULL,
    note       TEXT,
    PRIMARY KEY (task_id, agent)
);

-- ===== 5. почта между агентами (postgres: agent_mailbox) ====================
-- В beeChat клиент однопользовательский, но рой (агент/воркер/ревьюер) уже есть в
-- режимах mid/high — письма нужны им, и человек видит их в том же экране.
CREATE TABLE IF NOT EXISTS agent_mailbox (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    to_agent   TEXT    NOT NULL,
    from_agent TEXT    NOT NULL,
    topic      TEXT,
    body       TEXT,
    status     TEXT    NOT NULL DEFAULT 'unread'
               CHECK (status IN ('unread','read','handled')),
    created_at TEXT    NOT NULL,
    read_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_mb_inbox ON agent_mailbox (to_agent, status);

-- ===== 6. реестр инструментов (postgres: tools_registry) ====================
-- Прямое требование приёмки: агент сам пишет инструменты и ждёт одобрения человека;
-- реестр отвечает на «есть ли уже такое?» до создания нового и различает core/
-- workspace (инструменты из workspace не попадают в core без ревью).
CREATE TABLE IF NOT EXISTS tools_registry (
    name        TEXT PRIMARY KEY,
    category    TEXT NOT NULL DEFAULT 'workspace'
                CHECK (category IN ('core','workspace','archive')),
    path        TEXT,
    sha256      TEXT,
    task_id     INTEGER REFERENCES task_queue(id) ON DELETE SET NULL,
    agent_name  TEXT,
    docstring   TEXT,
    purpose     TEXT,
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending','approved','rejected','revoked')),
    decided_by  TEXT,
    note        TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tool_cat ON tools_registry (category, status);

-- ===== 7. журнал операций (postgres: agent_operations_log) ==================
-- «Что агент делал и чем закончилось» — один из главных вопросов человека к агенту;
-- пишется на КАЖДОЕ действие (ok=0 тоже пишется, иначе журнал врет о надёжности).
CREATE TABLE IF NOT EXISTS agent_operations_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT    NOT NULL,
    agent   TEXT    NOT NULL,
    action  TEXT    NOT NULL,
    target  TEXT,
    ok      INTEGER NOT NULL DEFAULT 1,
    detail  TEXT,
    task_id INTEGER REFERENCES task_queue(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_op_ts    ON agent_operations_log (ts DESC);
CREATE INDEX IF NOT EXISTS idx_op_agent ON agent_operations_log (agent, ts DESC);

-- ===== вьюхи (только существующие колонки, токены сюда НЕ включены) =========
DROP VIEW IF EXISTS v_swarm_inbox;
CREATE VIEW v_swarm_inbox AS
SELECT id, to_agent, from_agent, topic, status, created_at
FROM agent_mailbox WHERE status <> 'read' ORDER BY id DESC;

-- шаги задачи: «сколько сделано» для списка задач (п.5 приёмки + замечание E:
-- человеку интересен ФАКТ, поэтому счётчики, а не лимиты).
DROP VIEW IF EXISTS v_task_steps;
CREATE VIEW v_task_steps AS
SELECT task_id,
       COUNT(*)                                   AS n_steps,
       SUM(CASE WHEN status = 'done'     THEN 1 ELSE 0 END) AS n_steps_done,
       SUM(CASE WHEN status = 'blocked'  THEN 1 ELSE 0 END) AS n_steps_blocked,
       MAX(step_order)                            AS max_step_order
FROM task_plans GROUP BY task_id;

DROP VIEW IF EXISTS v_tools_needs_human;
CREATE VIEW v_tools_needs_human AS
SELECT name, category, path, substr(sha256,1,16) AS sha16, purpose, status, created_at
FROM tools_registry WHERE status = 'pending' ORDER BY created_at DESC;
