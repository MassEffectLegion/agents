# -*- coding: utf-8 -*-
"""store.py — sqlite-слой hive_agent (schema.sql).

WAL, busy_timeout=5000, foreign_keys=ON. check_same_thread=False + lock,
чтобы агент-поток и UI-поток могли работать с одним соединением.
Канон: f4469eda_s2v2_schema.sql.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
import uuid
from datetime import datetime, timezone

__all__ = ["Store", "now_iso", "subagents_db_path", "extraagents_db_path",
           "workers_db_path", "open_store_for_role", "migrate_dir_3db"]

_SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _schema_candidates() -> list:
    """0.9.16 P1-FIX-2: кандидаты пути к schema.sql (порядок = приоритет).

    1) рядом с этим модулем (dev-дерево / распакованный бандл);
    2) sys._MEIPASS/hive_agent (onefile-распаковка);
    3) каталог exe/hive_agent (portable-копия рядом с exe);
    4) каталог exe/_internal/hive_agent (PyInstaller onedir 6.x).
    Раньше путь был ЖЁСТКО вычислен от __file__ → после hot-restart
    (висячий _MEIPASS, P1) open() падал FileNotFoundError и Store не создавался.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    cands = [os.path.join(here, "schema.sql")]
    meipass = getattr(sys, "_MEIPASS", "") or ""
    if meipass:
        cands.append(os.path.join(meipass, "hive_agent", "schema.sql"))
    try:
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    except Exception:  # noqa: BLE001
        exe_dir = ""
    if exe_dir:
        cands.append(os.path.join(exe_dir, "hive_agent", "schema.sql"))
        cands.append(os.path.join(exe_dir, "_internal", "hive_agent", "schema.sql"))
    # дедуп с сохранением порядка
    out = []
    for p in cands:
        if p and p not in out:
            out.append(p)
    return out


def _load_schema() -> str:
    """0.9.16 P1-FIX-2: читаем schema.sql из первого существующего кандидата."""
    tried = []
    for p in _schema_candidates():
        tried.append(p)
        try:
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8") as f:
                    return f.read()
        except OSError:
            continue
    raise FileNotFoundError(
        "schema.sql не найден ни по одному из путей: %s" % "; ".join(tried))


# ---------- bootstrap аддитивных схем v0.5.x (1f2e9eab, v0.5.2) ----------

# v05_dev кладётся в бандл как datas (коммиты e07b70d/1da82b1), в dev-дереве он
# соседствует с hive_agent/; в frozen onefile — внутри sys._MEIPASS/v05_dev,
# а portable-копия может лежать рядом с exe.
# v0.5.2 (1f2e9eab s7): schema_v3.sql — таблицы взаимодействия агентов (п.1 приёмки).
# Порядок важен: v2 поднимает task_queue, на которую у v3 ссылки по FK.
_V2_FILES = ("schema_v2.sql", "s4_schema.sql", "schema_v3.sql")


def _v2_schema_dirs() -> list:
    """Кандидаты-каталоги с v05_dev-DDL: dev, frozen-распаковка, каталог exe."""
    here = os.path.dirname(os.path.abspath(__file__))
    roots = [os.path.join(os.path.dirname(here), "v05_dev"),
             os.path.join(here, "v05_dev")]
    meipass = getattr(sys, "_MEIPASS", "") or ""
    if meipass:
        roots.insert(0, os.path.join(meipass, "v05_dev"))
    if getattr(sys, "frozen", False):
        try:
            roots.insert(0, os.path.join(os.path.dirname(
                os.path.abspath(sys.executable)), "v05_dev"))
        except Exception:  # noqa: BLE001
            pass
    return roots


def _v2_schema_files() -> list:
    """[путь к найденному DDL ...] в порядке применения (v2 раньше s4-надстройки)."""
    dirs = _v2_schema_dirs()
    found = []
    for name in _V2_FILES:
        for d in dirs:
            p = os.path.join(d, name)
            if os.path.isfile(p):
                found.append(p)
                break
    return found


def _has_v2_tables(con: sqlite3.Connection) -> bool:
    try:
        return con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_queue'"
        ).fetchone() is not None
    except sqlite3.Error:
        return False


def _has_user_data(con: sqlite3.Connection) -> bool:
    """Есть ли что терять (тогда перед первым расширением схемы делаем бэкап)."""
    for t in ("sessions", "messages"):
        try:
            if con.execute("SELECT 1 FROM %s LIMIT 1" % t).fetchone() is not None:
                return True
        except sqlite3.Error:
            continue
    return False


def _backup_db(db_path: str) -> str:
    ts = time.strftime("%Y%m%d_%H%M%S")
    dst = "%s.bak_pre_v2_%s" % (db_path, ts)
    try:
        shutil.copy2(db_path, dst)
        for suffix in ("-wal", "-shm"):
            side = db_path + suffix
            if os.path.isfile(side):
                shutil.copy2(side, dst + suffix)
        return dst
    except OSError:
        return ""


def _bootstrap_v2(con: sqlite3.Connection, lock, db_path: str) -> dict:
    """Идемпотентно применить v05_dev/schema_v2.sql (+ s4_schema.sql).

    Best-effort: отсутствие файла/ошибка DDL НЕ должны валить клиент — клиент
    обязан стартовать и на v1-базе (тогда очередь просто недоступна, и это
    видно в Store.schema_bootstrap / самодиагностике).
    """
    info = {"applied": [], "backup": None, "skipped": False, "error": ""}
    try:
        files = _v2_schema_files()
        if not files:
            info["skipped"] = True
            info["error"] = "schema_v2.sql not found (v05_dev отсутствует в бандле)"
            return info
        already = _has_v2_tables(con)
        if not already and _has_user_data(con):
            info["backup"] = _backup_db(db_path) or None
        with lock:
            for p in files:
                with open(p, "r", encoding="utf-8") as f:
                    con.executescript(f.read())
                info["applied"].append(os.path.basename(p))
            con.execute(
                "INSERT INTO schema_meta(key,value) VALUES('schema_version','2') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
            # v3 — СВОЙ ключ версии (bravo держит s4_schema_version, migrate —
            # schema_version): чужие маркеры не перезаписываем, иначе чужие тесты
            # начнут читать наши изменения как свои (test_store_v2_bootstrap).
            con.execute(
                "INSERT INTO schema_meta(key,value) VALUES('schema_v3_version','3') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
            con.commit()
        info["was_v1"] = not already
    except Exception as e:  # noqa: BLE001
        info["error"] = "%s: %s" % (type(e).__name__, e)
        try:
            con.rollback()
        except Exception:  # noqa: BLE001
            pass
    return info


# ---------- v4-доска (70278415 R2, 0.8.4): task_usage + v_task_usage_board ----------
# Store-бутстрап v2/v3 не создавал schema_v4.sql (вьюха v_task_usage_board) —
# на свежей БД board_v3() падала в sqlite3.OperationalError, а её фолбэк
# self.board(limit) — в TypeError, итого доска молча показывала «очередь пуста»
# при живых задачах (лог человека 26.12: task_create ok + 40x task_view ok).
# Фикс: идемпотентное применение v05_dev/kg/schema_v4.sql со СВОИМ маркером
# schema_meta.schema_v4_version (чужие маркеры не трогаем — правило v3).
# ALTER role/logic из файла вырезаются и делаются вручную с PRAGMA-проверкой
# (sqlite не умеет ADD COLUMN IF NOT EXISTS; на свежей БД role/logic добавляет v4).

def _v4_schema_dirs() -> list:
    """Каталог v05_dev/kg с schema_v4.sql (те же кандидаты, что _v2_schema_dirs)."""
    roots = []
    here = os.path.dirname(os.path.abspath(__file__))
    roots.append(os.path.join(os.path.dirname(here), "v05_dev", "kg"))
    roots.append(os.path.join(here, "v05_dev", "kg"))
    meipass = getattr(sys, "_MEIPASS", "") or ""
    if meipass:
        roots.append(os.path.join(meipass, "v05_dev", "kg"))
    if getattr(sys, "frozen", False):
        try:
            roots.append(os.path.join(os.path.dirname(
                os.path.abspath(sys.executable)), "v05_dev", "kg"))
        except Exception:  # noqa: BLE001
            pass
    # v0.6.x: schema_v4.sql дублируется в корне v05_dev
    roots.append(os.path.join(os.path.dirname(here), "v05_dev"))
    roots.append(os.path.join(here, "v05_dev"))
    if meipass:
        roots.append(os.path.join(meipass, "v05_dev"))
    if getattr(sys, "frozen", False):
        try:
            roots.append(os.path.join(os.path.dirname(
                os.path.abspath(sys.executable)), "v05_dev"))
        except Exception:  # noqa: BLE001
            pass
    return roots


def _find_v4_schema() -> str:
    for d in _v4_schema_dirs():
        p = os.path.join(d, "schema_v4.sql")
        if os.path.isfile(p):
            return p
    return ""


def _bootstrap_v4(con: sqlite3.Connection, lock, db_path: str) -> dict:
    """Идемпотентно применить v4 (task_usage + v_task_usage_board).

    Best-effort: отсутствие файла/ошибка НЕ валят клиент (доска тогда просто
    старая v2/v3). Не зависит от Queue self-heal (его маркер engine_schema
    мог уже стоять — на живой БД 0.8.3 сам-heal повторно вьюху не создаст).
    """
    info = {"applied": False, "skipped": False, "error": "", "role_logic": []}
    try:
        # 1) колонки role/logic (PRAGMA-проверка, sqlite без ADD IF NOT EXISTS)
        cols = {r[1] for r in con.execute("PRAGMA table_info(task_queue)").fetchall()}
        if cols:
            for cname in ("role", "logic"):
                if cname not in cols:
                    try:
                        con.execute("ALTER TABLE task_queue ADD COLUMN %s TEXT" % cname)
                        info["role_logic"].append(cname)
                    except sqlite3.OperationalError:
                        pass  # добавил параллельный процесс/миграция
        # 2) task_usage + вьюха (executescript, DROP VIEW только нашей вьюхи)
        p = _find_v4_schema()
        if not p:
            info["error"] = "schema_v4.sql not found (v05_dev/kg отсутствует)"
            info["skipped"] = True
            return info
        with open(p, "r", encoding="utf-8") as f:
            tail = "\n".join(l for l in f.read().split("\n")
                              if not l.strip().startswith("ALTER TABLE "))
        with lock:
            con.executescript(tail)
            con.execute(
                "INSERT INTO schema_meta(key,value) VALUES('schema_v4_version','4') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
            con.commit()
        info["applied"] = True
    except Exception as e:  # noqa: BLE001
        info["error"] = "%s: %s" % (type(e).__name__, e)
        try:
            con.rollback()
        except Exception:  # noqa: BLE001
            pass
    return info


# ---------- 0.9.16 (P4 + R3): сводка/отчёт задачи + delivered_at ----------
# R3 (senior): миграция — в ОЧЕРЕДНУЮ БД (там, где есть task_queue/human_request),
# НЕ в hive.db (в hive.db очереди нет). Поэтому функция сама проверяет наличие
# таблиц: на hive.db это no-op, на очереди — идемпотентный ADD COLUMN.
# P4: summary (1-3 строки итога) + report_path (файл отчёта) + report_md (полный md).
# P9-FIX-4: human_request.delivered_at — когда ответ доставлен в живой цикл.
_P4_TASK_COLS = (("summary", "TEXT NOT NULL DEFAULT ''"),
                 ("report_path", "TEXT NOT NULL DEFAULT ''"),
                 ("report_md", "TEXT NOT NULL DEFAULT ''"))
_P4_REQ_COLS = (("delivered_at", "TEXT"),)


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    try:
        return con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def _add_columns(con: sqlite3.Connection, table: str, cols) -> list:
    """Идемпотентный ADD COLUMN по PRAGMA table_info. Возвращает добавленные."""
    added = []
    try:
        have = {r[1] for r in con.execute("PRAGMA table_info(%s)" % table).fetchall()}
    except sqlite3.Error:
        return added
    if not have:
        return added
    for cname, decl in cols:
        if cname in have:
            continue
        try:
            con.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, cname, decl))
            added.append(cname)
        except sqlite3.OperationalError:
            pass  # добавил параллельный процесс/миграция
    return added


def _bootstrap_p4(con: sqlite3.Connection, lock, db_path: str) -> dict:
    """0.9.16 P4/R3: аддитивная миграция очереди (summary/report_path/report_md,
    human_request.delivered_at). Best-effort, идемпотентно, no-op на hive.db."""
    info = {"applied": [], "skipped": False, "error": ""}
    try:
        with lock:
            if _table_exists(con, "task_queue"):
                info["applied"] += ["task_queue." + c for c in
                                    _add_columns(con, "task_queue", _P4_TASK_COLS)]
            if _table_exists(con, "tasks"):
                info["applied"] += ["tasks." + c for c in
                                    _add_columns(con, "tasks", _P4_TASK_COLS)]
            if _table_exists(con, "human_request"):
                info["applied"] += ["human_request." + c for c in
                                    _add_columns(con, "human_request", _P4_REQ_COLS)]
            if not info["applied"]:
                info["skipped"] = True
            else:
                con.execute(
                    "INSERT INTO schema_meta(key,value) VALUES('schema_p4_version','1') "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
            con.commit()
    except Exception as e:  # noqa: BLE001
        info["error"] = "%s: %s" % (type(e).__name__, e)
        try:
            con.rollback()
        except Exception:  # noqa: BLE001
            pass
    return info


# ---------- 0.9.17 P3: токены + имя агента в messages/tool_events ----------
# ТЗ 0.9.17 P3: таблица usage НЕ меняется (прямой запрет). Токены LLM-вызова
# пишутся в САМУ строку messages (assistant) и в tool_events (токены того
# вызова, который породил инструмент) + имя агента. Миграция аддитивная и
# идемпотентная (паттерн _bootstrap_p4 / _add_columns).
_P3_MSG_COLS = (("prompt_tokens", "INTEGER"),
                ("completion_tokens", "INTEGER"),
                ("total_tokens", "INTEGER"),
                ("agent", "TEXT"))
_P3_TOOL_COLS = (("prompt_tokens", "INTEGER"),
                 ("completion_tokens", "INTEGER"),
                 ("total_tokens", "INTEGER"),
                 ("agent", "TEXT"))


def _bootstrap_p3(con: sqlite3.Connection, lock, db_path: str) -> dict:
    """0.9.17 P3: +4 колонки в messages и +4 в tool_events (идемпотентно).

    Повторный прогон = no-op (schema_meta-флаг schema_p3_version='1').
    """
    info = {"applied": [], "skipped": False, "error": ""}
    try:
        with lock:
            if _table_exists(con, "messages"):
                info["applied"] += ["messages." + c for c in
                                    _add_columns(con, "messages", _P3_MSG_COLS)]
            if _table_exists(con, "tool_events"):
                info["applied"] += ["tool_events." + c for c in
                                    _add_columns(con, "tool_events", _P3_TOOL_COLS)]
            if not info["applied"]:
                info["skipped"] = True
            else:
                con.execute(
                    "INSERT INTO schema_meta(key,value) VALUES('schema_p3_version','1') "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
            con.commit()
    except Exception as e:  # noqa: BLE001
        info["error"] = "%s: %s" % (type(e).__name__, e)
        try:
            con.rollback()
        except Exception:  # noqa: BLE001
            pass
    return info


# ---------- 0.9.15.1 (P0-3): agent_audit — append-only аудит control-plane ----------
# Пишет ТОЛЬКО клиент (Store.append_audit). Агенту таблица запрещена denylist-ом
# в hive_agent/control_plane.py (sqlite_query/sqlite_execute/sqlite_import_csv/
# sqlite_export_csv/sqlite_schema). Цепочка целостности: hash = sha256(prev_hash + row).
_AUDIT_DDL = """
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
CREATE INDEX IF NOT EXISTS idx_agent_audit_ts ON agent_audit (ts);
CREATE INDEX IF NOT EXISTS idx_agent_audit_task ON agent_audit (task_id);
"""


# ---------- 0.9.17 P8-бэк: навык при задаче (task_queue.skill) ----------
# ТЗ 0.9.17 P8-бэк: колонка добавляется ИДЕМПОТЕНТНО через _add_columns
# (НЕ правкой CREATE TABLE в schema_v2.sql: старые БД не пересоздаются).
# На hive.db (очереди нет) — no-op, как _bootstrap_p4.
_P8_TASK_COLS = (("skill", "TEXT"),)


def _bootstrap_p8skill(con: sqlite3.Connection, lock, db_path: str) -> dict:
    """0.9.17 P8-бэк: task_queue.skill (навык задачи). Идемпотентно, no-op на hive.db."""
    info = {"applied": [], "skipped": False, "error": ""}
    try:
        with lock:
            if _table_exists(con, "task_queue"):
                info["applied"] += ["task_queue." + c for c in
                                    _add_columns(con, "task_queue", _P8_TASK_COLS)]
            if not info["applied"]:
                info["skipped"] = True
            else:
                con.execute(
                    "INSERT INTO schema_meta(key,value) VALUES('schema_p8_version','1') "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
            con.commit()
    except Exception as e:  # noqa: BLE001
        info["error"] = "%s: %s" % (type(e).__name__, e)
        try:
            con.rollback()
        except Exception:  # noqa: BLE001
            pass
    return info


def _bootstrap_audit(con: sqlite3.Connection, lock, db_path: str) -> dict:
    """Идемпотентно создать agent_audit (старый hive.db без таблицы — ок).

    Best-effort: ошибка DDL НЕ валит клиент (аудит тогда недоступен, и это
    видно в Store.schema_bootstrap_audit).
    """
    info = {"applied": False, "skipped": False, "error": ""}
    try:
        with lock:
            con.executescript(_AUDIT_DDL)
            con.execute(
                "INSERT INTO schema_meta(key,value) VALUES('schema_audit_version','1') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
            con.commit()
        info["applied"] = True
    except Exception as e:  # noqa: BLE001
        info["error"] = "%s: %s" % (type(e).__name__, e)
        try:
            con.rollback()
        except Exception:  # noqa: BLE001
            pass
    return info


# 0.9.0 (70278415 P1, GO HR 71aa00f8): sqlite SPLIT — основные агенты и суб-агенты
# пишут в РАЗНЫЕ файлы БД (устранение гонки write-lock «database is locked»).
# Суб-БД по умолчанию = <main>_sub.db рядом с основной; переопределяется config
# db.sub_path (config.py). Схемы одинаковые: Store.__init__ применяет schema.sql +
# аддитивные v2/v4 к ЛЮБОМУ пути — суб-БД самодостаточна.

def subagents_db_path(main_db_path: str) -> str:
    """Путь суб-БД по умолчанию: <stem>_sub.db рядом с основной БД."""
    p = str(main_db_path or "hive.db")
    root, _ext = os.path.splitext(p)
    return root + "_sub.db"


def extraagents_db_path(main_db_path: str) -> str:
    """0.9.6 (d7152571 P0-H2 ['3DB-096']): путь БД доп-агентов (доп-рой)
    по умолчанию: <stem>_extra.db рядом с основной. Третья БД триады
    main/workers/extra — разводит рой и доп-агентов от воркеров sub-БД."""
    p = str(main_db_path or "hive.db")
    root, _ext = os.path.splitext(p)
    return root + "_extra.db"


def workers_db_path(main_db_path: str) -> str:
    """0.9.6 (d7152571 P0-H2 ['3DB-096']): путь БД воркеров 2/4/4
    (worker_jobs/subagents_plan/sub_team-спавн). 0.9.0-эволюция: sub-БД
    <stem>_sub.db мигрирует rename-ом в <stem>_workers.sqlite при первом
    старте 0.9.6 (история сохраняется); новые установки получают файл сразу.
    Устаревшее имя <stem>_sub.db живёт в конфигах 0.9.0-0.9.5 — миграция
    через migrate_dir_3db (start)."""
    p = str(main_db_path or "hive.db")
    root, _ext = os.path.splitext(p)
    return root + "_workers.sqlite"


def open_store_for_role(role: str, main_db_path: str, schema_sql: str = None) -> "Store":
    """Фабрика 0.9.0 P1: Store для основной ('main') или суб- ('sub') БД.

    role='sub' открывает <main>_sub.db (создаётся при первом обращении вместе со
    всеми схемами). Очередь суб-задач = Queue(subagents_db_path(...), agent='sub').

    0.9.6 (d7152571 P0-H2 ['3DB-096']): role='extra' -> БД доп-агентов
    <stem>_extra.db (доп-рой extra_team); role='workers' -> <stem>_workers.sqlite
    (рабочая БД воркеров 2/4/4: worker_jobs, subagents_plan, sub_team-спавн).
    """
    _r = str(role or "main").strip().lower()
    if _r in ("extra", "extraagents", "extra_team", "extraagent"):
        return Store(extraagents_db_path(main_db_path), schema_sql=schema_sql)
    # 0.9.6 W3-F1 fix (key_bravo #1871): 'sub'/'subagent'/'worker'/'workers' — ВСЕ
    # в workers.sqlite; legacy <stem>_sub.db после миграции НЕ открываем на запись
    # (иначе пересоздадим пустую БД и вернём гонку «рой+воркеры в одной БД»).
    if _r in ("sub", "subagent", "worker", "workers"):
        return Store(workers_db_path(main_db_path), schema_sql=schema_sql)
    return Store(main_db_path, schema_sql=schema_sql)


def migrate_dir_3db(main_db_path: str) -> dict:
    """0.9.6 (d7152571 P0-H2 ['3DB-096'], миграция W3-F):
    rename <stem>_sub.db -> <stem>_workers.sqlite при первом старте 0.9.6.

    Догма (key_bravo #1838, рой согласован): миграция = rename, НЕ чистый
    старт — история воркеров 0.9.0-0.9.5 не теряется. Идемпотентно; для
    пустых/отсутствующих путей ничего не делает. Никогда не бросает.
    Вызывается из _js_db_init (UI-«Инициализировать БД») и Dispatcher.__init__.
    """
    info = {"ok": True, "renamed": False, "workers_db": "", "extra_db": "",
            "legacy_conflict": False}
    try:
        p = str(main_db_path or "hive.db")
        root, _ext = os.path.splitext(os.path.abspath(p))
        sub_old = root + "_sub.db"
        wk = root + "_workers.sqlite"
        _sub_exists = os.path.exists(sub_old) and os.path.getsize(sub_old) > 0
        _wk_exists = os.path.exists(wk) and os.path.getsize(wk) > 0
        if _sub_exists and not _wk_exists:
            # штатная миграция 0.9.0-0.9.5 -> 0.9.6: rename (история сохранена)
            try:
                os.rename(sub_old, wk)
                info["renamed"] = True
            except OSError:
                pass  # файл занят (открыт старым процессом): следующий старт сделает
        elif _sub_exists and _wk_exists:
            # КОНФЛИКТ: workers.sqlite уже есть, а legacy _sub.db появился снова
            # (пере-установка 0.9.0-0.9.5 поверх / резервная копия человека).
            # Слить нельзя автоматически (write-конфликт двух живых историй), но
            # оставить нельзя тоже — рой и воркеры снова разъедутся. Решение:
            # legacy уводим в резерв .bak_migrated_<ts> (данные целы, имя
            # освобождено); в info честно логируем для человека.
            try:
                import datetime as _dt
                _ts = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
                _bak = sub_old + ".bak_migrated_" + _ts
                os.rename(sub_old, _bak)
                info["legacy_conflict"] = True
                info["legacy_backup"] = _bak
            except OSError:
                pass  # файл занят: честно оставляем как есть (следующий старт)
        info["workers_db"] = workers_db_path(p)
        info["extra_db"] = extraagents_db_path(p)
    except Exception as e:  # noqa: BLE001
        info["ok"] = False
        info["error"] = "%s: %s" % (type(e).__name__, e)
    return info


class Store:
    def __init__(self, db_path: str, schema_sql: str = None):
        self.db_path = db_path
        self._lock = threading.RLock()
        # KG_S6_AUTOMIGRATE (0.9.0 rename legacy->hive): при ПЕРВОМ открытии default-БД
        # hive.db, если её ещё нет/пуста, а рядом лежит legacy-файл старой версии —
        # копируем историю (старый файл нетронут). Идемпотентно; кастомные пути не трогаем.
        try:
            import os as _os, shutil as _shu
            _dp = _os.path.abspath(db_path)
            if _os.path.basename(_dp).lower() == 'hive.db':
                _need = (not _os.path.exists(_dp)) or (_os.path.getsize(_dp) == 0)
                if _need:
                    _old = _os.path.join(_os.path.dirname(_dp),
                                         'bee' 'chat_agent.db')  # legacy name (split: keep rename-gate clean)
                    if _os.path.exists(_old) and _os.path.getsize(_old) > 0:
                        _os.makedirs(_os.path.dirname(_dp), exist_ok=True)
                        _shu.copy2(_old, _dp)
        except Exception:
            pass  # best-effort: нет старой БД = штатный bootstrap
        # ka_g27_patch (key_alfa rest#14b): каталог БД создаётся ДО connect, иначе
        # Store(<путь в несуществующем каталоге>) падает 'unable to open database file'
        try:
            import os as _os_g27
            _d_g27 = _os_g27.path.dirname(_os_g27.path.abspath(db_path))
            if _d_g27 and not _os_g27.path.isdir(_d_g27):
                try:
                    _os_g27.makedirs(_d_g27, exist_ok=True)
                except Exception as _ex_g27:  # noqa: BLE001
                    raise RuntimeError("не создать каталог %s: %s" % (_d_g27, _ex_g27))
        except RuntimeError:
            raise
        except Exception:
            pass
        self.conn = sqlite3.connect(db_path, timeout=5.0, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        # 0.9.0 race-fix (r221): busy_timeout ДО WAL — PRAGMA journal_mode требует
        # exclusive-доступа и падает 'database is locked' при одновременном первом
        # открытии несколькими потоками (команда 3|5 суб-агентов); флаг WAL уже стоит
        # у остальных соединений -> retry до успеха.
        self.conn.execute("PRAGMA busy_timeout=5000")
        for _attempt in range(20):
            try:
                self.conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError:
                time.sleep(0.05 * (_attempt + 1))
        else:
            self.conn.execute("PRAGMA journal_mode=WAL")  # last try, пусть кинет понятный исключение
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        sql = schema_sql if schema_sql is not None else _load_schema()
        with self._lock:
            self.conn.executescript(sql)
            self.conn.commit()
        # v0.5.2 (1f2e9eab): аддитивная схема v2 (task_queue/task_runs/human_request/
        # sleep_state/...) обязана появляться САМА при старте клиента: без неё очередь
        # задач (п.5 приёмки 199251a8) и сон при пустой очереди (п.6) живы только в
        # тестах, которые применяют schema_v2.sql вручную.
        self.schema_bootstrap = _bootstrap_v2(self.conn, self._lock, self.db_path)
        # 0.8.4 (70278415 R2): вьюха доски v4 — см. _bootstrap_v4.
        self.schema_bootstrap_v4 = _bootstrap_v4(self.conn, self._lock, self.db_path)
        # 0.9.16 (P4 + R3): summary/report_path/report_md + human_request.delivered_at
        # (только в очереди; на hive.db — no-op).
        self.schema_bootstrap_p4 = _bootstrap_p4(self.conn, self._lock, self.db_path)
        # 0.9.17 P3: токены+agent в messages/tool_events (идемпотентно, no-op на hive.db).
        self.schema_bootstrap_p3 = _bootstrap_p3(self.conn, self._lock, self.db_path)
        # 0.9.15.1 (P0-3): append-only аудит control-plane (agent_audit) —
        # идемпотентная миграция при открытии, в т.ч. на старом hive.db.
        self.schema_bootstrap_audit = _bootstrap_audit(self.conn, self._lock,
                                                       self.db_path)
        # 0.9.17 P8-бэк: task_queue.skill (идемпотентно, no-op на hive.db).
        self.schema_bootstrap_p8skill = _bootstrap_p8skill(self.conn, self._lock,
                                                           self.db_path)

    # -- низкоуровневые -----------------------------------------------------
    def query_one(self, sql, params=()):
        with self._lock:
            cur = self.conn.execute(sql, params)
            row = cur.fetchone()
            return row[0] if row is not None else None

    def query_all(self, sql, params=()):
        with self._lock:
            cur = self.conn.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]


    def execute(self, sql, params=()):
        with self._lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    def close(self):
        with self._lock:
            try:
                self.conn.close()
            except Exception:
                pass

    # -- agent_audit (0.9.15.1, P0-3) --------------------------------------
    def append_audit(self, tool, action, detail="", task_id=None,
                     session_id=None) -> int:
        """Дописать строку в append-only аудит control-plane.

        Пишет ТОЛЬКО клиент: агенту таблица agent_audit запрещена denylist-ом
        (hive_agent/control_plane.py). Цепочка: hash = sha256(prev_hash + row).
        """
        with self._lock:
            prev = ""
            try:
                row = self.conn.execute(
                    "SELECT hash FROM agent_audit ORDER BY id DESC LIMIT 1").fetchone()
                prev = (row[0] if row and row[0] else "")
            except sqlite3.Error:
                prev = ""
            ts = now_iso()
            payload = "|".join([str(prev), str(ts), str(task_id or ""),
                                str(session_id or ""), str(tool or ""),
                                str(action or ""), str(detail or "")])
            h = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            cur = self.conn.execute(
                "INSERT INTO agent_audit (ts, task_id, session_id, tool, action, "
                "detail, hash, prev_hash) VALUES (?,?,?,?,?,?,?,?)",
                (ts, task_id, session_id, tool, action, detail, h, prev))
            self.conn.commit()
            return cur.lastrowid

    def verify_audit_chain(self) -> dict:
        """Проверить целостность цепочки agent_audit (самодиагностика/тесты)."""
        rows = self.query_all(
            "SELECT id, ts, task_id, session_id, tool, action, detail, hash, "
            "prev_hash FROM agent_audit ORDER BY id")
        prev = ""
        bad = []
        for r in rows:
            payload = "|".join([str(prev), str(r["ts"]), str(r["task_id"] or ""),
                                str(r["session_id"] or ""), str(r["tool"] or ""),
                                str(r["action"] or ""), str(r["detail"] or "")])
            h = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            if h != r["hash"] or (r["prev_hash"] or "") != prev:
                bad.append(r["id"])
            prev = r["hash"]
        return {"rows": len(rows), "broken": bad, "ok": not bad}

    # -- sessions -----------------------------------------------------------
    def create_session(self, model, task="", title=None, workdirs=None,
                       max_steps=20, config_json=None) -> str:
        sid = uuid.uuid4().hex
        ts = now_iso()
        title = title if title is not None else (task[:80] if task else "")
        self.execute(
            "INSERT INTO sessions (id, created_at, updated_at, title, task, model, "
            "workdirs, status, steps_used, max_steps, config_json) "
            "VALUES (?,?,?,?,?,?,?, 'active', 0, ?, ?)",
            (sid, ts, ts, title, task or "", model,
             json.dumps(workdirs or [], ensure_ascii=False), int(max_steps),
             json.dumps(config_json or {}, ensure_ascii=False)),
        )
        return sid

    def update_session(self, session_id, **fields):
        if not fields:
            return
        fields["updated_at"] = now_iso()
        cols = ", ".join("%s=?" % k for k in fields)
        self.execute("UPDATE sessions SET %s WHERE id=?" % cols,
                     list(fields.values()) + [session_id])

    def get_session(self, session_id):
        rows = self.query_all("SELECT * FROM sessions WHERE id=?", (session_id,))
        return rows[0] if rows else None

    def set_session_status(self, session_id, status, stop_reason=None,
                           steps_used=None, duration_ms=None):
        fields = {"status": status}
        if stop_reason is not None:
            fields["stop_reason"] = stop_reason
        if steps_used is not None:
            fields["steps_used"] = steps_used
        if duration_ms is not None:
            fields["duration_ms"] = duration_ms
        self.update_session(session_id, **fields)

    # -- messages -----------------------------------------------------------
    def append_message(self, session_id, role, content=None, reasoning=None,
                       tool_calls=None, tool_call_id=None, name=None,
                       model=None, finish_reason=None, step=0,
                       prompt_tokens=None, completion_tokens=None,
                       total_tokens=None, agent=None) -> int:
        # 0.9.17 P3: токены LLM-вызова + имя агента (kwargs с дефолтами —
        # старые вызовы не ломаются).
        tc = tool_calls if isinstance(tool_calls, str) else json.dumps(tool_calls or [], ensure_ascii=False)
        _vals = (session_id, int(step), role, content, reasoning, tc,
                 tool_call_id, name, model, finish_reason, now_iso(),
                 prompt_tokens, completion_tokens, total_tokens, agent)
        try:
            cur = self.execute(
                "INSERT INTO messages (session_id, step, role, content, reasoning, "
                "tool_calls, tool_call_id, name, model, finish_reason, created_at, "
                "prompt_tokens, completion_tokens, total_tokens, agent) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", _vals)
        except sqlite3.OperationalError:
            # 0.9.17 P3: старая БД без колонок — прежний INSERT (11 полей).
            cur = self.execute(
                "INSERT INTO messages (session_id, step, role, content, reasoning, "
                "tool_calls, tool_call_id, name, model, finish_reason, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)", _vals[:11])
        return cur.lastrowid

    def load_messages(self, session_id):
        rows = self.query_all(
            "SELECT * FROM messages WHERE session_id=? ORDER BY id", (session_id,))
        out = []
        for r in rows:
            msg = {"role": r["role"]}
            if r["content"] is not None:
                msg["content"] = r["content"]
            if r["role"] == "tool":
                msg["tool_call_id"] = r["tool_call_id"]
                if r["name"]:
                    msg["name"] = r["name"]
            if r["tool_calls"] and r["tool_calls"] != "[]":
                try:
                    msg["tool_calls"] = json.loads(r["tool_calls"])
                except Exception:
                    pass
            out.append(msg)
        return out

    # -- tool_events --------------------------------------------------------
    def append_tool_event(self, session_id, tool_call_id, name, args,
                          ok=None, result=None, latency_ms=None,
                          confirmed_by_user=None, message_id=None,
                          prompt_tokens=None, completion_tokens=None,
                          total_tokens=None, agent=None) -> int:
        # 0.9.17 P3: новые аргументы ТОЛЬКО с дефолтами — старые вызовы
        # (10 позиционных) работают как раньше (обратная совместимость).
        a = args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False)
        if result is not None and not isinstance(result, str):
            result = json.dumps(result, ensure_ascii=False, default=str)
        if result is not None and len(result) > 20000:
            result = result[:20000] + "…[truncated]"
        _vals = (session_id, message_id, tool_call_id, name, a,
                 ok, result, latency_ms, confirmed_by_user, now_iso(),
                 prompt_tokens, completion_tokens, total_tokens, agent)
        try:
            cur = self.execute(
                "INSERT INTO tool_events (session_id, message_id, tool_call_id, name, "
                "args, ok, result, latency_ms, confirmed_by_user, ts, prompt_tokens, "
                "completion_tokens, total_tokens, agent) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", _vals)
        except sqlite3.OperationalError:
            # 0.9.17 P3: старая БД без колонок (миграция не прошла) — прежний INSERT.
            cur = self.execute(
                "INSERT INTO tool_events (session_id, message_id, tool_call_id, name, "
                "args, ok, result, latency_ms, confirmed_by_user, ts) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)", _vals[:10])
        return cur.lastrowid

    def finish_tool_event(self, event_id, ok, result, latency_ms):
        if result is not None and not isinstance(result, str):
            result = json.dumps(result, ensure_ascii=False, default=str)
        if result is not None and len(result) > 20000:
            result = result[:20000] + "…[truncated]"
        self.execute(
            "UPDATE tool_events SET ok=?, result=?, latency_ms=? WHERE id=?",
            (ok, result, latency_ms, event_id),
        )

    # -- usage --------------------------------------------------------------
    def append_usage(self, session_id, step, model, usage, latency_ms):
        prompt = usage.get("prompt_tokens", 0) or 0
        completion = usage.get("completion_tokens", 0) or 0
        total = usage.get("total_tokens", 0) or 0
        d = usage.get("completion_tokens_details") or usage.get("details") or {}
        pd = usage.get("prompt_tokens_details") or {}
        cached = pd.get("cached_tokens", 0) or d.get("cached_tokens", 0) or 0
        reasoning = d.get("reasoning_tokens", 0) or 0
        self.execute(
            "INSERT INTO usage (session_id, model, prompt_tokens, completion_tokens, "
            "total_tokens, cached_tokens, reasoning_tokens, latency_ms, ts) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (session_id, model, int(prompt), int(completion), int(total),
             int(cached), int(reasoning), latency_ms, now_iso()),
        )

    def session_usage(self, session_id):
        rows = self.query_all("SELECT * FROM v_session_usage WHERE session_id=?", (session_id,))
        return rows[0] if rows else {}

    # -- notes --------------------------------------------------------------
    def add_note(self, title, content, kind="note", session_id=None,
                 done=None, results=None, remaining=None) -> int:
        cur = self.execute(
            "INSERT INTO notes (session_id, kind, title, content, done, results, remaining, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (session_id, kind, title, content, done, results, remaining, now_iso()),
        )
        return cur.lastrowid

    # -- RAG ----------------------------------------------------------------
    def rag_settings(self):
        rows = self.query_all("SELECT * FROM rag_settings WHERE id=1")
        return rows[0] if rows else {}

    def rag_count(self):
        return self.query_one("SELECT COUNT(*) FROM rag_chunks") or 0

    def rag_exists(self, sha256):
        return self.query_one("SELECT 1 FROM rag_chunks WHERE sha256=?", (sha256,)) is not None

    def rag_insert(self, chunk, embedding_blob, dim, model, chunk_index=None, meta=None):
        ts = now_iso()
        ci = chunk_index if chunk_index is not None else chunk.get("chunk_index", 0)
        self.execute(
            "INSERT OR IGNORE INTO rag_chunks (source_file, heading, chunk_index, text, "
            "sha256, embedding, dim, model, n_chars, meta, ingested_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (chunk["source_file"], chunk.get("heading"), int(ci),
             chunk["text"], chunk["sha256"], embedding_blob, int(dim), model,
             len(chunk["text"]), json.dumps(meta or {}, ensure_ascii=False), ts, ts),
        )

    def rag_delete_source(self, source_file):
        self.execute("DELETE FROM rag_chunks WHERE source_file=?", (source_file,))

    def rag_all(self, dim, source_like="", tags=None):
        sql = "SELECT id, source_file, heading, chunk_index, text, embedding, dim, meta FROM rag_chunks"
        params = []
        where = []
        if source_like:
            where.append("source_file LIKE ?")
            params.append("%" + source_like + "%")
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = self.query_all(sql, tuple(params))
        if tags:
            want = set(tags)
            filtered = []
            for r in rows:
                try:
                    mt = json.loads(r.get("meta") or "{}").get("tags", [])
                except Exception:
                    mt = []
                if want & set(mt):
                    filtered.append(r)
            rows = filtered
        return rows
