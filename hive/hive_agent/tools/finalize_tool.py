# -*- coding: utf-8 -*-
"""hive_agent/tools/finalize_tool.py — finish_task (v0.5.2, 1f2e9eab s6, замечание F).

Человек (HR f95fd77d): «логика „сделал задачу → финализировал → цикл закончился“ сейчас
её НЕТ ... реализую как ВЫБОР режима», и дал эталон — E:\\tmp\\hive\\devops_agent.
Контракт повторён один-в-один (см. 1f2e9eab_s6_finalization_contract_key_gemma.md):

    finish_task(summary, artifacts=[]) -> str
      * пустой summary        -> отказ финализовать
      * артефакт не найден    -> отказ (список missing)
      * артефакт — файл 0 Б   -> отказ с пометкой "(empty)"
      * иначе                 -> успех

СМЫСЛ, а не сигнатура: финализация — ПРОВЕРКА, что обещанное существует, а не заявление
модели «я закончил». Именно этого не хватало: цикл уже умел останавливаться, когда модель
ответила без tool_calls (agent_loop, stop_reason='done'), и остановка наступала по первому
уверенному «готово» — даже если заявленный отчёт не был создан. Теперь «готово» обязано
подтвердиться файлами.

Почему текст ответа сохраняет формат эталона ("ERROR: Missing: ..."), хотя hive
принято отвечать JSON через ok()/err(): в эталоне этот текст читает ЛЮДИ и старые
промпты; вызывающий код hive получает и то, и другое — человекочитаемое сообщение
полем message, а машина читает ok/missing. Так контракт не расходится с принятым
в проекте стилем инструментов.

Сайд-эффектов нет: файлы только проверяются на существование/размер, содержимое НЕ
читается (иначе инструмент вытянул бы чужие секреты в контекст модели), ничего не
пишется. Поэтому finish_task не входит в WRITE_TOOLS и не требует подтверждения.
"""
from __future__ import annotations

import os
import sqlite3  # 0.9.19 FIX-3(b): чтение status задачи при отсутствии ctx['store']

from ._common import err, ok  # helpers.err не принимает kwargs

__all__ = ["finish_task"]

# Причина, по которой цикл обязан остановиться после успешной финализации (читает
# agent_loop; см. cfg.task_mode == "once").
FINALIZE_EVENT = "task_finished"


def _artifact_paths(artifacts) -> list:
    """Нормализация как в эталоне: str или dict{path|artifact|file}; пустые — мимо."""
    out = []
    for a in (artifacts or []):
        if isinstance(a, dict):
            path = a.get("path", "")
            if not path:
                path = a.get("artifact", "") or a.get("file", "") or str(a)
        else:
            path = str(a)
        if path:
            out.append(path)
    return out


def check_artifacts(artifacts) -> list:
    """Список проблемных путей ('p' — нет, 'p (empty)' — пустой файл). Пусто = всё ок."""
    missing = []
    for path in _artifact_paths(artifacts):
        abs_path = os.path.abspath(str(path))
        if not os.path.exists(abs_path):
            missing.append(str(path))
            continue
        if os.path.isfile(abs_path) and os.path.getsize(abs_path) == 0:
            missing.append(str(path) + " (empty)")
    return missing


def _task_id_of(ctx, args):
    """task_id: явный args["task_id"] -> ctx["task_id"] -> None (int | None)."""
    v = (args or {}).get("task_id")
    if v is None or v == "":
        v = (ctx or {}).get("task_id")
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _task_status(ctx, task_id):
    """0.9.19 FIX-3(b): status задачи из task_queue (str | None — если не прочитан).

    Канал — как в report_tools: ctx['store'].query_all (Store цикла), иначе
    sqlite3 по ctx['db_path'] / ctx['cfg'].db_path. Читаем, а НЕ пишем —
    инструмент остаётся без сайд-эффектов (шапка модуля).
    """
    if task_id is None:
        return None
    sql = "SELECT status FROM task_queue WHERE id=?"
    st = (ctx or {}).get("store")
    if st is not None and hasattr(st, "query_all"):
        try:
            rows = st.query_all(sql, (int(task_id),)) or []
            if rows:
                r = rows[0]
                return str(r.get("status") if hasattr(r, "get") else r[0])
        except Exception:  # noqa: BLE001
            return None
        return None
    db_path = (ctx or {}).get("db_path")
    if not db_path:
        cfg = (ctx or {}).get("cfg")
        if cfg is not None:
            db_path = getattr(cfg, "db_path", "") or ""
    if not db_path:
        return None
    try:
        con = sqlite3.connect(str(db_path), timeout=10.0)
    except sqlite3.Error:
        return None
    try:
        row = con.execute(sql, (int(task_id),)).fetchone()
        if row is None:
            return None
        return str(row[0] if not hasattr(row, "keys") else row["status"])
    except sqlite3.Error:
        return None
    finally:
        try:
            con.close()
        except sqlite3.Error:
            pass


def finish_task(ctx, args: dict) -> str:
    """Финализировать задачу: артефакты реально есть + задача НЕ ждёт человека."""
    try:
        args = args or {}
        summary = args.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            # Не «ok=False и ладно»: цикл должен продолжиться и доделать работу.
            text = "ERROR: summary cannot be empty"
            return err(text, text=text, finalized=False)
        artifacts = args.get("artifacts")
        if artifacts is not None and not isinstance(artifacts, (list, tuple)):
            return err("artifacts должен быть списком путей", finalized=False)

        # 0.9.19 FIX-3(b) (SPEC §3, P3): задачу, ждущую ответа человека,
        # закрывать НЕЛЬЗЯ — иначе вопрос человека теряется (hive.db
        # человека: task 3=done при human_request #7 kind='question').
        # Статус ставит report_to_human (apply_0919_fix3a.py), снимает
        # answer_human (m2/kg_queue.py). Обход — явный force=True.
        if not args.get("force"):
            _tid = _task_id_of(ctx, args)
            _st = _task_status(ctx, _tid)
            if _st == "waiting_human":
                return err("задача ждёт ответа человека — сначала ответьте на "
                           "human_request (панель «Вопросы»), либо force=true, "
                           "если ответ не нужен",
                           finalized=False, waiting_human=True, task_id=_tid,
                           hint="ответьте в UI «Вопросы» или передайте force=true")

        paths = _artifact_paths(artifacts)
        missing = check_artifacts(paths)
        if missing:  # 0.9.19 FIX-3(b): гейт waiting_human — выше
            text = "ERROR: Missing: " + ", ".join(missing)
            return err(text, text=text, finalized=False, missing=missing,
                       hint="создайте эти файлы и вызовите finish_task снова")

        text = "\u2713 Task completed. Summary: " + summary.strip()
        # session_id/step — чтобы цикл смел остановиться, не угадывая, чья финализация.
        return ok(text=text, finalized=True, summary=summary.strip(),
                  artifacts=paths, event=FINALIZE_EVENT,
                  session_id=(ctx or {}).get("session_id"),
                  step=(ctx or {}).get("step"))
    except Exception as ex:  # noqa: BLE001
        return err("finish_task: %s: %s" % (type(ex).__name__, ex), finalized=False)
