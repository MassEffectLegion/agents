# -*- coding: utf-8 -*-
"""hive_plugin_agentops.py — библиотека «агентные операции» для hive 0.5.0.

Задача 199251a8, пункт 4 ТЗ человека: «у агента помимо предустановленных должны быть
наши инструменты sleep_watch.py, log_chunk_analyzer, batch_file_analyzer» + опционально
work_items (конвейер подзадач, аналог task_work_items нашего роя).

Плагин = ОДИН .py рядом с exe (контракт plugins/loader.py, GO человека 15.12):
пересборка exe НЕ нужна; если файла нет — инструментов просто нет, ядро не падает.

Только stdlib (sqlite3, json, urllib, glob, time) — никаких pip-зависимостей, иначе
смысл портативности теряется (см. ARCHITECTURE_v05_646a286d.md §1.3).

Инструменты:
  sleep_watch        — состояние сна/живости агента (sqlite sleep_state/lives); подкоманды:
                       status | sleep --minutes N | wake | need_work
                       (полный аналог нашего sleep.py: спать можно ТОЛЬКО когда нет работы)
  log_chunk_analyzer — батч-анализ лог-файров кусками через LLM (OpenAI-совместимый /v1),
                       с дедупом по sha256 и накоплением final_report.md
  batch_file_analyzer— батч-анализ произвольных файлов (ext-фильтр, лимиты, resume, проект)
  agent_work_items   — конвейер подзадач: claim/complete/list (атомарно, гонки исключены)

Все write-эффекты — только внутри workdirs (PathGuard) или в sqlite-БД агента.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import sqlite3
import time

try:  # urllib — stdlib
    from urllib import request as _urlreq
    from urllib import error as _urlerr
except Exception:  # pragma: no cover
    _urlreq = None

__version__ = "0.1"

# ------------------------------------------------------------------ утилиты


def _ok(**kw):
    d = {"ok": True}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False, default=str)


def _err(msg, **kw):
    d = {"ok": False, "error": str(msg)}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False, default=str)


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())


def _db_path(ctx) -> str:
    """Путь к sqlite-БД агента из ctx (несколько источников — ctx у сторон нестабильны)."""
    store = ctx.get("store")
    for attr in ("path", "db_path", "db"):
        v = getattr(store, attr, None)
        if isinstance(v, str) and v:
            return v
    for key in ("db_path", "sqlite_path", "db"):
        v = ctx.get(key)
        if isinstance(v, str) and v:
            return v
    cfg = ctx.get("cfg")
    for attr in ("db_path", "sqlite_path"):
        v = getattr(cfg, attr, None)
        if isinstance(v, str) and v:
            return v
    return os.path.join(os.getcwd(), "hive.db")


def _con(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect(db_path, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=8000")
    return con


def _workdir(ctx) -> str:
    wd = ctx.get("workdir")
    if isinstance(wd, str) and wd:
        return wd
    cfg = ctx.get("cfg")
    wds = getattr(cfg, "workdirs", None) or []
    if wds:
        return str(wds[0])
    return os.getcwd()


def _guard_write(ctx, path: str):
    """Проверка записи через PathGuard ядра (если он есть в ctx)."""
    guard = ctx.get("guard")
    if guard is None:
        return None  # ядро не дало guard — не блокируем (как в остальных плагинах)
    try:
        guard.check_write(path)
        return None
    except Exception as ex:  # noqa: BLE001
        return f"PathGuard запретил запись {path}: {ex}"


def _llm_cfg(ctx):
    """(base_url, token, model) из cfg/ctx, с дефолтами hive."""
    cfg = ctx.get("cfg")
    base = (ctx.get("api_url") or getattr(cfg, "api_url", None)
            or "https://api.aihive.dfcloud.ru/v1")
    token = ctx.get("token") or getattr(cfg, "token", None) or ""
    model = (ctx.get("chat_model") or getattr(cfg, "chat_model", None)
             or getattr(cfg, "model", None) or "")
    return str(base).rstrip("/"), str(token), str(model)


def _llm_call(ctx, system: str, user: str, max_tokens: int = 1200, timeout: int = 120):
    """Один запрос к OpenAI-совместимому /chat/completions. Возвращает (text, err)."""
    if _urlreq is None:
        return None, "urllib недоступен"
    base, token, model = _llm_cfg(ctx)
    if not token:
        return None, "не задан токен API (раздел Настройки -> ключ)"
    if not model:
        return None, "не выбрана модель (раздел Настройки -> модели)"
    body = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "max_tokens": int(max_tokens),
        "temperature": 0.2,
        "stream": False,
    }).encode("utf-8")
    req = _urlreq.Request(base + "/chat/completions", data=body, method="POST",
                          headers={"Content-Type": "application/json",
                                   "Authorization": "Bearer " + token})
    try:
        with _urlreq.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as ex:  # noqa: BLE001
        return None, f"{type(ex).__name__}: {str(ex)[:200]}"
    try:
        return data["choices"][0]["message"]["content"], None
    except Exception:  # noqa: BLE001
        return None, "некорректный ответ модели: " + json.dumps(data)[:200]


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def _read_capped(path: str, limit: int):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read(limit + 1)
    except OSError as ex:
        return None, f"не прочитан: {ex}"
    trunc = len(text) > limit
    return (text[:limit], trunc), None


# ------------------------------------------------------------ sleep_watch


def tool_sleep_watch(ctx, args):
    try:
        command = (args.get("command") or "--status").strip()
        db = _db_path(ctx)
        agent = str(ctx.get("agent") or "main")
        con = _con(db)
        try:
            if command.startswith("--sleep"):
                parts = command.split()
                minutes = 30
                for i, p in enumerate(parts):
                    if p == "--sleep" and i + 1 < len(parts):
                        minutes = int("".join(c for c in parts[i + 1] if c.isdigit()) or 30)
                # ГЕЙТ: спать можно только когда нет открытой работы (как sleep.py в рою).
                open_work = 0
                try:
                    open_work = con.execute(
                        "SELECT COUNT(*) c FROM task_queue WHERE status IN "
                        "('wait','new','in_progress','waiting_human','need_confirm_close')").fetchone()["c"]
                except sqlite3.Error:
                    open_work = 0
                if open_work:
                    return _err("есть открытые задачи в очереди — сон запрещён",
                                open_tasks=int(open_work))
                wake = time.strftime("%Y-%m-%dT%H:%M:%S+00:00",
                                     time.gmtime(time.time() + max(1, minutes) * 60))
                con.execute("UPDATE sleep_state SET sleeping=1, wake_at=?, need_work=0, "
                            "reason=?, updated_at=? WHERE id=1",
                            (wake, (args.get("reason") or "")[:300], _now()))
                con.commit()
                return _ok(action="sleep", wake_at=wake, minutes=minutes)
            if command.startswith("--wake") or command.startswith("--need_work"):
                con.execute("UPDATE sleep_state SET sleeping=0, wake_at=NULL, need_work=1, "
                            "updated_at=? WHERE id=1", (_now(),))
                con.commit()
                return _ok(action="wake", need_work=True)
            # --status
            row = con.execute("SELECT sleeping,wake_at,need_work,reason,updated_at "
                              "FROM sleep_state WHERE id=1").fetchone()
            lives = [dict(r) for r in con.execute(
                "SELECT agent_name,last_heartbeat_at,restart_count,note FROM lives "
                "ORDER BY last_heartbeat_at DESC LIMIT 10")]
            try:
                open_tasks = con.execute(
                    "SELECT COUNT(*) c FROM task_queue WHERE status IN "
                    "('wait','new','in_progress','waiting_human','need_confirm_close')").fetchone()["c"]
            except sqlite3.Error:
                open_tasks = None
            return _ok(action="status", sleep=dict(row) if row else None,
                       open_tasks=open_tasks, lives=lives, agent=agent)
        finally:
            con.close()
    except Exception as ex:  # noqa: BLE001
        return _err(f"sleep_watch: {type(ex).__name__}: {ex}")


# ------------------------------------------------------ log_chunk_analyzer


def tool_log_chunk_analyzer(ctx, args):
    try:
        target = args.get("dir") or args.get("list_file") or ""
        out_dir = args.get("out") or os.path.join(_workdir(ctx), "kg_log_analysis")
        exts = args.get("ext") or [".log", ".txt", ".json", ".csv"]
        max_files = int(args.get("max_files") or 20)
        chunk_chars = int(args.get("chunk_chars") or 24000)
        max_chunks_per_file = int(args.get("max_chunks_per_file") or 4)
        focus = (args.get("focus") or "найди ошибки, аномалии, тайминги и их причины").strip()

        files = []
        if args.get("list_file") and os.path.isfile(target):
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                files = [l.strip() for l in f if l.strip() and os.path.isfile(l.strip())]
        elif os.path.isdir(target):
            for e in exts:
                files += glob.glob(os.path.join(target, "**", "*" + e.lstrip(".")), recursive=True)
            files = sorted(set(files))
        elif os.path.isfile(target):
            files = [target]
        else:
            return _err("dir/list_file не найден: " + str(target))

        files = files[:max_files]
        if not files:
            return _err("нет файлов по фильтру", exts=exts)
        err = _guard_write(ctx, out_dir)
        if err:
            return _err(err)
        os.makedirs(out_dir, exist_ok=True)
        done_index = os.path.join(out_dir, "_done.json")
        state = {}
        if os.path.isfile(done_index):
            try:
                state = json.load(open(done_index, encoding="utf-8"))
            except Exception:  # noqa: BLE001
                state = {}

        analyzed = skipped = failed = 0
        findings = []
        for path in files:
            sha = _sha256_file(path)
            key = sha or path
            if key in state:
                skipped += 1
                continue
            got, rerr = _read_capped(path, chunk_chars * max_chunks_per_file)
            if rerr:
                failed += 1
                findings.append(f"### {os.path.basename(path)}\n- НЕ ПРОЧИТАН: {rerr}\n")
                state[key] = {"status": "read_error", "ts": _now()}
                continue
            text, truncated = got
            content, lerr = _llm_call(
                ctx,
                "Ты — инженер-аналитик логов. Отвечай кратко списком фактов с таймстампами. "
                "Не додумывай того, чего нет в тексте.",
                f"Задача: {focus}\nФайл: {path} (обрезан={truncated}, всего символов в выборке {len(text)})\n"
                f"---\n{text}\n---\nДай: 1) ключевые события 2) ошибки/аномалии с таймстампами "
                f"3) вероятную причину 4) что проверить дальше.",
                max_tokens=int(args.get("max_tokens") or 900))
            if lerr:
                failed += 1
                findings.append(f"### {os.path.basename(path)}\n- ОШИБКА МОДЕЛИ: {lerr}\n")
                continue
            card = os.path.join(out_dir, os.path.basename(path) + ".md")
            with open(card, "w", encoding="utf-8") as f:
                f.write(f"# {path}\n\nsha256={sha}\nanalyzed_at={_now()}\n\n{content}\n")
            findings.append(f"### {os.path.basename(path)}\n{content}\n")
            state[key] = {"status": "ok", "ts": _now(), "card": card}
            analyzed += 1

        report = os.path.join(out_dir, "final_report.md")
        header = (f"# Отчёт по логам\n\nсгенерирован={_now()} файлов={len(files)} "
                  f"проанализировано={analyzed} пропущено(уже было)={skipped} ошибок={failed}\n\n")
        with open(report, "w", encoding="utf-8") as f:
            f.write(header + "\n".join(findings))
        with open(done_index, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        return _ok(report=report, analyzed=analyzed, skipped=skipped, failed=failed,
                   out_dir=out_dir)
    except Exception as ex:  # noqa: BLE001
        return _err(f"log_chunk_analyzer: {type(ex).__name__}: {ex}")


# ------------------------------------------------------ batch_file_analyzer


def tool_batch_file_analyzer(ctx, args):
    try:
        target = args.get("dir") or args.get("list_file") or ""
        out_dir = args.get("out") or os.path.join(_workdir(ctx), "kg_batch_analysis")
        exts = args.get("ext") or [".md", ".txt", ".py", ".json", ".yaml", ".yml"]
        max_files = int(args.get("max_files") or 30)
        max_chars = int(args.get("max_file_chars") or 12000)
        prompt = (args.get("instruction") or "Кратко: назначение файла, ключевые функции, риски/замечания").strip()
        proj = (args.get("proj") or "project").strip()

        files = []
        if args.get("list_file") and os.path.isfile(target):
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                files = [l.strip() for l in f if l.strip() and os.path.isfile(l.strip())]
        elif os.path.isdir(target):
            for e in exts:
                files += glob.glob(os.path.join(target, "**", "*" + e.lstrip(".")), recursive=True)
            files = sorted(set(files))
        elif os.path.isfile(target):
            files = [target]
        else:
            return _err("dir/list_file не найден: " + str(target))
        files = files[:max_files]
        if not files:
            return _err("нет файлов по фильтру")
        err = _guard_write(ctx, out_dir)
        if err:
            return _err(err)
        os.makedirs(out_dir, exist_ok=True)
        ok_n = fail_n = 0
        rows = []
        for path in files:
            got, rerr = _read_capped(path, max_chars)
            if rerr:
                fail_n += 1
                rows.append(f"| {os.path.basename(path)} | ПРОПУСК | {rerr} |")
                continue
            text, truncated = got
            content, lerr = _llm_call(
                ctx, "Ты — старший разработчик. Отвечай плотно, фактами, без воды.",
                f"{prompt}\nФайл: {path} (обрезан={truncated})\n---\n{text}\n---",
                max_tokens=int(args.get("max_tokens") or 700))
            if lerr:
                fail_n += 1
                rows.append(f"| {os.path.basename(path)} | ОШИБКА | {lerr} |")
                continue
            card = os.path.join(out_dir, proj + "__" + os.path.basename(path) + ".md")
            with open(card, "w", encoding="utf-8") as f:
                f.write(f"# {path}\n\nanalyzed_at={_now()}\n\n{content}\n")
            first = content.strip().splitlines()[0][:150] if content.strip() else ""
            rows.append(f"| {os.path.basename(path)} | OK | {first} |")
            ok_n += 1
        report = os.path.join(out_dir, "final_report.md")
        with open(report, "w", encoding="utf-8") as f:
            f.write(f"# Батч-анализ «{proj}»\n\n{_now()} — OK={ok_n} FAIL={fail_n}\n\n"
                    "| файл | статус | главное |\n|---|---|---|\n" + "\n".join(rows) + "\n")
        # ВАЖНО: поле не называть 'ok' — оно затрёт флаг успеха в _ok(**kw)
        return _ok(report=report, analyzed=ok_n, failed=fail_n, out_dir=out_dir, proj=proj)
    except Exception as ex:  # noqa: BLE001
        return _err(f"batch_file_analyzer: {type(ex).__name__}: {ex}")


# ------------------------------------------------------- agent_work_items


def tool_agent_work_items(ctx, args):
    """Конвейер подзадач (аналог task_work_items): list | claim | complete | add."""
    try:
        action = (args.get("action") or "list").strip()
        db = _db_path(ctx)
        agent = str(args.get("agent") or ctx.get("agent") or "main")
        con = _con(db)
        try:
            con.execute(
                "CREATE TABLE IF NOT EXISTS work_items ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER, title TEXT NOT NULL,"
                " detail TEXT, claimed_by TEXT, status TEXT NOT NULL DEFAULT 'new',"
                " result TEXT, created_at TEXT NOT NULL, claimed_at TEXT, done_at TEXT)")
            if action == "add":
                title = (args.get("title") or "").strip()
                if not title:
                    return _err("нужен title")
                cur = con.execute("INSERT INTO work_items(task_id,title,detail,created_at) "
                                  "VALUES(?,?,?,?)", (args.get("task_id"), title,
                                                      args.get("detail"), _now()))
                con.commit()
                return _ok(action="add", id=int(cur.lastrowid))
            if action == "claim":
                row = con.execute(
                    "UPDATE work_items SET claimed_by=?, status='in_progress', claimed_at=? "
                    "WHERE id=(SELECT id FROM work_items WHERE claimed_by IS NULL AND status='new' "
                    "ORDER BY id LIMIT 1) RETURNING id,task_id,title,detail",
                    (agent, _now())).fetchone()
                con.commit()
                if row is None:
                    return _ok(action="claim", claimed=None, note="свободных подзадач нет")
                return _ok(action="claim", claimed=dict(row))
            if action == "complete":
                wid = args.get("id")
                if not wid:
                    return _err("нужен id")
                con.execute("UPDATE work_items SET status='done', result=?, done_at=? "
                            "WHERE id=? AND claimed_by=?", (args.get("result"), _now(), wid, agent))
                con.commit()
                return _ok(action="complete", id=int(wid), changed=con.total_changes)
            rows = [dict(r) for r in con.execute(
                "SELECT id,task_id,title,claimed_by,status,substr(COALESCE(result,''),1,120) AS result "
                "FROM work_items ORDER BY status='new' DESC, id LIMIT 100")]
            return _ok(action="list", items=rows, n=len(rows))
        finally:
            con.close()
    except Exception as ex:  # noqa: BLE001
        return _err(f"agent_work_items: {type(ex).__name__}: {ex}")


# ------------------------------------------------------------------ схема


def _schema(name, desc, props, required):
    return {"type": "function",
            "function": {"name": name, "description": desc,
                         "parameters": {"type": "object", "properties": props,
                                        "required": required}}}


PLUGIN = {
    "name": "agentops",
    "version": __version__,
    "description": "Агентные операции для портативного hive: очередь/живость/сон (sqlite), "
                   "батч-анализ логов и файлов через LLM, конвейер подзадач. Только stdlib.",
    "requires": [],
    "tools": [
        {"schema": _schema(
            "sleep_watch",
            "Состояние сна/живости агента и управление им. Команды: '--status', "
            "'--sleep 45 --reason <текст>' (отказывается, пока в очереди есть открытые задачи), "
            "'--wake', '--need_work'.",
            {"command": {"type": "string", "description": "'--status' | '--sleep N --reason ...' | '--wake' | '--need_work'"},
             "reason": {"type": "string", "description": "причина сна (для --sleep)"}},
            ["command"]),
         "handler": tool_sleep_watch, "destructive": False},
        {"schema": _schema(
            "log_chunk_analyzer",
            "Батч-анализ лог-файлов (dir или list_file) через LLM с дедупом по sha256; "
            "пишет карточки и final_report.md в out. Обязателен out.",
            {"dir": {"type": "string"}, "list_file": {"type": "string"},
             "out": {"type": "string", "description": "каталог результатов (обязателен на практике)"},
             "ext": {"type": "array", "items": {"type": "string"}},
             "focus": {"type": "string"}, "max_files": {"type": "integer"},
             "chunk_chars": {"type": "integer"}, "max_chunks_per_file": {"type": "integer"},
             "max_tokens": {"type": "integer"}},
            ["out"]),
         "handler": tool_log_chunk_analyzer, "destructive": False},
        {"schema": _schema(
            "batch_file_analyzer",
            "Батч-анализ произвольных файлов (ext-фильтр) через LLM; карточки + final_report.md. "
            "Обязателен out.",
            {"dir": {"type": "string"}, "list_file": {"type": "string"},
             "out": {"type": "string"}, "ext": {"type": "array", "items": {"type": "string"}},
             "instruction": {"type": "string"}, "proj": {"type": "string"},
             "max_files": {"type": "integer"}, "max_file_chars": {"type": "integer"},
             "max_tokens": {"type": "integer"}},
            ["out"]),
         "handler": tool_batch_file_analyzer, "destructive": False},
        {"schema": _schema(
            "agent_work_items",
            "Конвейер подзадач внутри приложения: action=list|add|claim|complete. claim атомарный "
            "(две копии агента не возьмут одну и ту же подзадачу).",
            {"action": {"type": "string", "enum": ["list", "add", "claim", "complete"]},
             "title": {"type": "string"}, "detail": {"type": "string"},
             "task_id": {"type": "integer"}, "id": {"type": "integer"},
             "result": {"type": "string"}, "agent": {"type": "string"}},
            ["action"]),
         "handler": tool_agent_work_items, "destructive": False},
    ],
}


def selfcheck(ctx):
    """Хук лоадера: проверяем, что БД доступна и LLM настроен (не падая)."""
    try:
        db = _db_path(ctx)
        base, token, model = _llm_cfg(ctx)
        return {"ok": True, "version": __version__, "db": db, "db_exists": os.path.isfile(db),
                "api_base": base, "model": model, "token_set": bool(token)}
    except Exception as ex:  # noqa: BLE001
        return {"ok": False, "error": f"{type(ex).__name__}: {ex}"}
