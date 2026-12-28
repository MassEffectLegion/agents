# -*- coding: utf-8 -*-
"""hive_agent/tools/batch_tools.py — batch_file_analyzer, log_chunk_analyzer.

batch_file_analyzer: батч-анализ нескольких файлов через LLM (для каждого — отдельный
запрос с промптом prompt, результат в out-файл markdown). resume/detach, лимиты.
log_chunk_analyzer: анализ БОЛЬШОГО лога по срезам (окна chunk_lines с overlap),
сводка в out. resume/detach.

Канон: f4469eda_s2v2_tools.md §batch_file_analyzer, §log_chunk_analyzer.
"""
from __future__ import annotations

import fnmatch
import json
import os
import time

from .helpers import ok, err, clamp

__all__ = ["batch_file_analyzer", "log_chunk_analyzer"]

MAX_FILE_CHARS = 60000  # потолок на файл (из tools.json: max_file_chars 1000..60000)


def _collect_files(dir_path: str, pattern: str, list_file: str = "",
                   max_files: int = 20) -> list:
    """Собрать список файлов по dir+pattern или list_file."""
    files = []
    if list_file and os.path.isfile(list_file):
        with open(list_file, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                p = line.strip()
                if p and os.path.isfile(p):
                    files.append(p)
                if len(files) >= max_files:
                    break
        return files
    if not dir_path or not os.path.isdir(dir_path):
        return files
    for root, dirs, fnames in os.walk(dir_path):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "__pycache__")]
        for fn in sorted(fnames):
            if fnmatch.fnmatch(fn.lower(), pattern.lower()):
                files.append(os.path.join(root, fn))
                if len(files) >= max_files:
                    return files
    return files


def _llm_analyze(ctx, prompt: str, text: str, model: str = "") -> str:
    """Один запрос к LLM: prompt + text -> ответ модели (строка)."""
    cfg = ctx.get("cfg")
    if cfg is None:
        raise RuntimeError("cfg недоступен")
    use_model = model or getattr(cfg, "model", "qwen3.8-flash-df")
    messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": text[:MAX_FILE_CHARS]},
    ]
    payload = {
        "model": use_model,
        "messages": messages,
        "max_tokens": getattr(cfg, "max_tokens", 4096),
        "temperature": getattr(cfg, "temperature", 0.2),
        "stream": False,
    }
    import requests
    url = (getattr(cfg, "api_base", "") or "").rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    token = getattr(cfg, "api_token", "") or ""
    if token:
        headers["Authorization"] = f"Bearer {token}"
    r = requests.post(url, json=payload, headers=headers,
                      timeout=getattr(cfg, "request_timeout", 120))
    r.raise_for_status()
    data = r.json()
    return data["choices"][0]["message"].get("content", "")


def batch_file_analyzer(ctx, args: dict) -> str:
    try:
        dir_path = args.get("dir") or ""
        list_file = args.get("list_file") or ""
        pattern = args.get("pattern") or "*.md"
        prompt = (args.get("prompt") or "").strip()
        out_path = (args.get("out") or "").strip()
        model = args.get("model") or ""
        max_files = clamp(args.get("max_files", 20), 1, 200, 20)
        max_file_chars = clamp(args.get("max_file_chars", 12000), 1000, MAX_FILE_CHARS, 12000)
        resume = bool(args.get("resume", True))

        if not prompt:
            return err("не задан prompt (инструкция модели)")
        if not out_path:
            return err("не задан out (файл результата)")

        # PathGuard для out
        from ..path_guard import PathGuard, PathDenied
        guard = PathGuard(getattr(ctx.get("cfg"), "workdirs", []) or [])
        try:
            out_p = guard.resolve(out_path)
        except PathDenied as e:
            return err(str(e))

        # собрать файлы
        if dir_path:
            try:
                dir_p = guard.resolve(dir_path)
                dir_path = str(dir_p)
            except PathDenied as e:
                return err(str(e))
        files = _collect_files(dir_path, pattern, list_file, max_files)
        if not files:
            return err("файлы не найдены (dir=%s pattern=%s)" % (dir_path, pattern))

        # resume: если out существует и есть progress — продолжить
        progress_file = out_path + ".progress"
        done_set = set()
        if resume and os.path.isfile(progress_file):
            with open(progress_file, "r", encoding="utf-8") as f:
                done_set = set(line.strip() for line in f if line.strip())

        results_md = []
        if os.path.isfile(out_path):
            with open(out_path, "r", encoding="utf-8", errors="replace") as f:
                results_md.append(f.read())

        processed = 0
        errors = 0
        for fp in files:
            if fp in done_set:
                continue
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read(max_file_chars)
                answer = _llm_analyze(ctx, prompt, text, model)
                results_md.append(f"\n\n## {os.path.basename(fp)}\n\n{answer}")
                processed += 1
            except Exception as ex:
                results_md.append(f"\n\n## {os.path.basename(fp)}\n\nОШИБКА: {ex}")
                errors += 1
            # сохранить прогресс
            with open(progress_file, "a", encoding="utf-8") as f:
                f.write(fp + "\n")
            # записать out после каждого файла (detach-safe)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            with open(str(out_p), "w", encoding="utf-8") as f:
                f.write("\n".join(results_md))

        # итог
        summary = f"Обработано: {processed}, ошибок: {errors}, всего файлов: {len(files)}"
        return ok(out=str(out_p), processed=processed, errors=errors,
                  total=len(files), summary=summary)
    except Exception as ex:
        return err(f"batch_file_analyzer: {type(ex).__name__}: {ex}")


def log_chunk_analyzer(ctx, args: dict) -> str:
    try:
        log_path = args.get("path") or ""
        out_path = (args.get("out") or "").strip()
        prompt = (args.get("prompt") or "").strip() or "Найди ошибки и аномалии в логе. Кратко."
        model = args.get("model") or ""
        chunk_lines = clamp(args.get("chunk_lines", 1000), 200, 5000, 1000)
        overlap_lines = clamp(args.get("overlap_lines", 50), 0, 500, 50)
        max_chunks = clamp(args.get("max_chunks", 10), 1, 100, 10)
        resume = bool(args.get("resume", True))

        if not out_path:
            return err("не задан out (файл сводки)")

        # PathGuard
        from ..path_guard import PathGuard, PathDenied
        guard = PathGuard(getattr(ctx.get("cfg"), "workdirs", []) or [])
        try:
            lp = guard.resolve(log_path)
            out_p = guard.resolve(out_path)
        except PathDenied as e:
            return err(str(e))

        if not lp.exists():
            return err("файл лога не найден: %s" % lp)

        with open(str(lp), "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()

        total_lines = len(lines)
        if total_lines == 0:
            return err("лог пуст")

        # разбить на окна
        chunks = []
        step = max(1, chunk_lines - overlap_lines)
        for i in range(0, total_lines, step):
            chunk = lines[i:i + chunk_lines]
            chunks.append((i, "".join(chunk)))
            if len(chunks) >= max_chunks:
                break

        # resume
        progress_file = out_path + ".log_progress"
        done_offsets = set()
        if resume and os.path.isfile(progress_file):
            with open(progress_file, "r", encoding="utf-8") as f:
                done_offsets = set(int(line.strip()) for line in f if line.strip().isdigit())

        results_md = []
        if os.path.isfile(out_path):
            with open(out_path, "r", encoding="utf-8", errors="replace") as f:
                results_md.append(f.read())

        processed = 0
        errors = 0
        for offset, chunk_text in chunks:
            if offset in done_offsets:
                continue
            try:
                answer = _llm_analyze(ctx, prompt, chunk_text, model)
                results_md.append(f"\n\n## Строки {offset+1}-{offset+len(chunk_text.splitlines())}\n\n{answer}")
                processed += 1
            except Exception as ex:
                results_md.append(f"\n\n## Строки {offset+1}-...\n\nОШИБКА: {ex}")
                errors += 1
            with open(progress_file, "a", encoding="utf-8") as f:
                f.write(str(offset) + "\n")
            out_p.parent.mkdir(parents=True, exist_ok=True)
            with open(str(out_p), "w", encoding="utf-8") as f:
                f.write("\n".join(results_md))

        summary = f"Обработано срезов: {processed}, ошибок: {errors}, всего строк: {total_lines}"
        return ok(out=str(out_p), processed=processed, errors=errors,
                  total_lines=total_lines, summary=summary)
    except Exception as ex:
        return err(f"log_chunk_analyzer: {type(ex).__name__}: {ex}")
