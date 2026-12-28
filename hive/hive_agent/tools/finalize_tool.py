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


def finish_task(ctx, args: dict) -> str:
    """Финализировать задачу: можно только если все заявленные артефакты реально есть."""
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

        paths = _artifact_paths(artifacts)
        missing = check_artifacts(paths)
        if missing:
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
