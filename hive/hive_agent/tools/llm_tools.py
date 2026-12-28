# -*- coding: utf-8 -*-
"""hive_agent/tools/llm_tools.py — batch_file_analyzer / log_chunk_analyzer / save_note.

Батч-анализ через LLM (та же модель, что в сессии): ctx["api"] — ApiClient
(post(path, json, timeout) -> объект с .json()). Долгие инструменты: resume/detach.
"""
from __future__ import annotations

import fnmatch
import json
import os
import threading
import time
import uuid

from .helpers import ok, err, clamp, http_post

_TASKS: dict[str, dict] = {}  # detach: task_id -> {status, out, done, total}


def _llm_chat(ctx, prompt: str, content: str, model: str | None) -> str:
    cfg = ctx["cfg"]
    payload = {"model": model or cfg.model,
               "messages": [{"role": "user",
                             "content": f"{prompt}\n\n--- ФАЙЛ ---\n{content}"}],
               "stream": False, "max_tokens": 2048, "temperature": 0.2}
    data = http_post(cfg.api_base, cfg.api_key, "/chat/completions", payload,
                     timeout=cfg.request_timeout)
    return data["choices"][0]["message"].get("content") or ""


def _collect(ctx, args) -> list[str]:
    from ..path_guard import PathGuard
    g = PathGuard(ctx["cfg"].workdirs)
    files = []
    if args.get("dir"):
        d = g.resolve(args["dir"])
        pattern = args.get("pattern", "*.md")
        for root, dirs, fs in os.walk(d):
            dirs[:] = [x for x in dirs if x not in (".git", "__pycache__", "node_modules")]
            for f in sorted(fs):
                if fnmatch.fnmatch(f, pattern):
                    files.append(str(g.resolve(os.path.join(root, f))))
    elif args.get("list_file"):
        lf = g.resolve(args["list_file"])
        for line in lf.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line:
                files.append(str(g.resolve(line)))
    return files


def _done_marker(out_path: str) -> set[str]:
    """Resume: какие файлы уже есть в out (по заголовку '## <path>')."""
    done = set()
    if os.path.exists(out_path):
        text = open(out_path, encoding="utf-8", errors="replace").read()
        for line in text.splitlines():
            if line.startswith("## "):
                done.add(line[3:].strip())
    return done


def batch_file_analyzer(ctx, args: dict) -> str:
    try:
        prompt = args.get("prompt") or ""
        out = args.get("out") or ""
        if not prompt or not out:
            return err("обязательны prompt и out")
        from ..path_guard import PathGuard
        g = PathGuard(ctx["cfg"].workdirs)
        out_path = str(g.resolve(out))
        files = _collect(ctx, args)
        if not files:
            return err("не найдено файлов (dir/list_file)")
        max_files = clamp(args.get("max_files", 20), 1, 200, 20)
        max_file_chars = clamp(args.get("max_file_chars", 12000), 1000, 60000, 12000)
        resume = bool(args.get("resume", True))
        files = files[:max_files]
        if resume:
            done = _done_marker(out_path)
            files = [f for f in files if f not in done]
        if not files:
            return ok(task_id=None, message="resume: все файлы уже обработаны",
                      out=out_path)

        def work():
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            for i, f in enumerate(files):
                _TASKS[tid]["done"] = i
                try:
                    content = open(f, encoding="utf-8", errors="replace").read(
                    )[:max_file_chars]
                    answer = _llm_chat(ctx, prompt, content, args.get("model"))
                    with open(out_path, "a", encoding="utf-8") as fo:
                        fo.write(f"\n\n## {f}\n\n{answer}\n")
                except Exception as ex:
                    with open(out_path, "a", encoding="utf-8") as fo:
                        fo.write(f"\n\n## {f}\n\nОШИБКА: {ex}\n")
            _TASKS[tid]["status"] = "done"

        tid = uuid.uuid4().hex[:12]
        _TASKS[tid] = {"status": "running", "done": 0, "total": len(files),
                       "out": out_path}
        if bool(args.get("detach", False)):
            threading.Thread(target=work, daemon=True).start()
            return ok(task_id=tid, detached=True, files=len(files), out=out_path)
        work()
        return ok(task_id=tid, detached=False, files=len(files), out=out_path)
    except Exception as ex:
        return err(f"batch_file_analyzer: {type(ex).__name__}: {ex}")


def log_chunk_analyzer(ctx, args: dict) -> str:
    try:
        path = args.get("path") or ""
        out = args.get("out") or ""
        if not path or not out:
            return err("обязательны path и out")
        from ..path_guard import PathGuard
        g = PathGuard(ctx["cfg"].workdirs)
        p = g.resolve(path)
        out_path = str(g.resolve(out))
        if not p.is_file():
            return err(f"файл лога не найден: {p}")
        prompt = args.get("prompt") or "Найди ошибки/исключения/аномалии в логе."
        chunk_lines = clamp(args.get("chunk_lines", 1000), 200, 5000, 1000)
        overlap_lines = clamp(args.get("overlap_lines", 50), 0, 1000, 50)
        max_chunks = clamp(args.get("max_chunks", 10), 1, 100, 10)
        resume = bool(args.get("resume", True))

        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        step = max(1, chunk_lines - overlap_lines)
        windows = []
        start = 0
        while start < len(lines) and len(windows) < max_chunks:
            windows.append((start + 1, min(start + chunk_lines, len(lines))))
            start += step
        if resume and os.path.exists(out_path):
            prev = open(out_path, encoding="utf-8", errors="replace").read()
            import re
            last = re.findall(r"## срез (\d+)-(\d+)", prev)
            if last:
                last_end = int(last[-1][1])
                windows = [w for w in windows if w[0] > last_end]
        if not windows:
            return ok(message="resume: все срезы уже обработаны", out=out_path)

        def work():
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            for i, (a, b) in enumerate(windows):
                _TASKS[tid]["done"] = i
                try:
                    content = "\n".join(lines[a - 1:b])
                    answer = _llm_chat(ctx, prompt, content, args.get("model"))
                    with open(out_path, "a", encoding="utf-8") as fo:
                        fo.write(f"\n\n## срез {a}-{b}\n\n{answer}\n")
                except Exception as ex:
                    with open(out_path, "a", encoding="utf-8") as fo:
                        fo.write(f"\n\n## срез {a}-{b}\n\nОШИБКА: {ex}\n")
            _TASKS[tid]["status"] = "done"

        tid = uuid.uuid4().hex[:12]
        _TASKS[tid] = {"status": "running", "done": 0, "total": len(windows),
                       "out": out_path}
        if bool(args.get("detach", False)):
            threading.Thread(target=work, daemon=True).start()
            return ok(task_id=tid, detached=True, chunks=len(windows), out=out_path)
        work()
        return ok(task_id=tid, detached=False, chunks=len(windows), out=out_path)
    except Exception as ex:
        return err(f"log_chunk_analyzer: {type(ex).__name__}: {ex}")


def save_note(ctx, args: dict) -> str:
    try:
        title = args.get("title") or ""
        content = args.get("content") or ""
        if not title or not content:
            return err("обязательны title и content")
        kind = args.get("kind", "note")
        if kind not in ("note", "checkpoint"):
            return err("kind должен быть note|checkpoint")
        store = ctx["store"]
        nid = store.save_note(title, content, kind=kind,
                              session_id=ctx.get("session_id"),
                              done=args.get("done"), results=args.get("results"),
                              remaining=args.get("remaining"))
        return ok(note_id=nid, kind=kind)
    except Exception as ex:
        return err(f"save_note: {type(ex).__name__}: {ex}")
