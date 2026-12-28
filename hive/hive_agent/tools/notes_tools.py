# -*- coding: utf-8 -*-
"""hive_agent/tools/notes_tools.py — save_note.

Сохранение заметки/чекпоинта в sqlite (таблица notes).
Канон: f4469eda_s2v2_tools.md §save_note.
"""
from __future__ import annotations

from .helpers import ok, err, clamp

__all__ = ["save_note"]


def save_note(ctx, args: dict) -> str:
    try:
        title = (args.get("title") or "").strip()
        content = (args.get("content") or "").strip()
        if not title:
            return err("не задан title")
        if not content:
            return err("не задан content")
        kind = args.get("kind") or "note"
        if kind not in ("note", "checkpoint"):
            return err("kind должен быть note|checkpoint")
        session_id = ctx.get("session_id")
        done = args.get("done")
        results = args.get("results")
        remaining = args.get("remaining")
        store = ctx.get("store")
        if store is None:
            return err("store недоступен")
        note_id = store.add_note(
            title=title, content=content, kind=kind,
            session_id=session_id, done=done, results=results, remaining=remaining,
        )
        return ok(note_id=note_id, kind=kind, title=title)
    except Exception as ex:
        return err(f"save_note: {type(ex).__name__}: {ex}")
