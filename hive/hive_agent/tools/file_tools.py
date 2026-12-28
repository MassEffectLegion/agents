# -*- coding: utf-8 -*-
"""file_tools.py — read_local_file_chunked, write_local_file, list_files_in_directory."""
from __future__ import annotations

import fnmatch
import os
import time

from ._common import ToolError, ok, err, clamp, get_guard
from ..path_guard import PathDenied

__all__ = ["read_local_file_chunked", "write_local_file", "list_files_in_directory"]

_BINARY_SNIFF = 8192


def _is_binary(path: str) -> bool:
    with open(path, "rb") as f:
        head = f.read(_BINARY_SNIFF)
    if b"\x00" in head:
        return True
    try:
        head.decode("utf-8")
        return False
    except UnicodeDecodeError:
        # доля недружественных байт
        bad = sum(1 for b in head if b >= 0x80)
        return bad / max(1, len(head)) > 0.05


def read_local_file_chunked(ctx, path, start_line=1, start_char=0, end_line=0, max_chars=8000):
    try:
        guard = get_guard(ctx)
        p = guard.resolve(path)
    except PathDenied as e:
        return err(str(e))
    if not p.exists():
        return err("нет файла: %s" % p)
    if p.is_dir():
        return err("не файл: %s" % p)
    try:
        if _is_binary(str(p)):
            return err("похоже на бинарный файл (%d байт); чтение недоступно" % p.stat().st_size)
    except OSError as e:
        return err("нет доступа: %s" % e)

    max_chars = clamp(max_chars, 500, 8000, 8000)
    start_line = max(1, int(start_line or 1))
    start_char = max(0, int(start_char or 0))
    end_line = int(end_line or 0)

    lines = []
    with open(str(p), "r", encoding="utf-8", errors="replace") as f:
        for i, line in enumerate(f, start=1):
            lines.append(line.rstrip("\n"))
    total_lines = len(lines)
    if start_line > total_lines and total_lines > 0:
        return err("start_line вне диапазона (файл: %d строк)" % total_lines)
    if end_line and end_line < start_line:
        return err("end_line < start_line")

    last = end_line if end_line else total_lines
    buf = []
    consumed = 0
    next_line = 0
    next_char = 0
    truncated = False
    cur_line = start_line
    while cur_line <= last and cur_line <= total_lines:
        text = lines[cur_line - 1]
        if cur_line == start_line and start_char:
            text = text[start_char:]
        remaining = max_chars - consumed
        if remaining <= 0:
            truncated = True
            next_line = cur_line
            next_char = start_char if cur_line == start_line else 0
            break
        if len(text) + 1 <= remaining:
            buf.append(text)
            consumed += len(text) + 1
            cur_line += 1
        else:
            # обрыв внутри строки
            take = text[:remaining]
            buf.append(take)
            consumed += len(take)
            truncated = True
            next_line = cur_line
            base = start_char if cur_line == start_line else 0
            next_char = base + len(take)
            break
    if not truncated:
        next_line = 0
        next_char = 0
    content = "\n".join(buf)
    return ok(path=str(p), total_lines=total_lines, from_line=start_line,
              to_line=min(cur_line - 1, total_lines) if not truncated else cur_line,
              truncated=truncated, next_line=next_line, next_char=next_char,
              content=content)


def write_local_file(ctx, path, content, mode="write"):
    if mode not in ("write", "append"):
        return err("mode должен быть write|append")
    try:
        guard = get_guard(ctx)
        p = guard.resolve(path)
    except PathDenied as e:
        return err(str(e))
    if not isinstance(content, str):
        import json as _json
        content = _json.dumps(content, ensure_ascii=False, default=str)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        if mode == "append":
            with open(str(p), "a", encoding="utf-8") as f:
                f.write(content)
        else:
            tmp = p.parent / (".%s.tmp" % p.name)
            with open(str(tmp), "w", encoding="utf-8") as f:
                f.write(content)
            os.replace(str(tmp), str(p))
    except OSError as e:
        return err("нет доступа (Windows ACL/занят другим процессом): %s" % e)
    size = p.stat().st_size
    nlines = content.count("\n") + (0 if content.endswith("\n") else 1)
    return ok(path=str(p), bytes=size, mode=mode, lines=nlines)


def list_files_in_directory(ctx, path="", recursive=False, pattern="*",
                            sort_by="name", offset=0, limit=200, max_depth=3):
    try:
        guard = get_guard(ctx)
        p = guard.resolve(path) if path else guard.resolve("")
    except PathDenied as e:
        return err(str(e))
    if not p.exists():
        return err("нет каталога: %s" % p)
    if not p.is_dir():
        return err("не каталог: %s" % p)
    limit = clamp(limit, 1, 1000, 200)
    offset = max(0, int(offset or 0))
    max_depth = int(max_depth or 0)
    items = []
    stop = ctx.get("stop")

    def add(entry_path, relpath, is_dir):
        try:
            st = entry_path.stat()
            size = 0 if is_dir else st.st_size
            mtime = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(st.st_mtime))
        except OSError:
            size, mtime = 0, ""
        items.append({"name": entry_path.name, "relpath": relpath, "dir": is_dir,
                      "bytes": size, "mtime": mtime})

    try:
        if recursive:
            base_depth = len(p.parts)
            for root, dirs, files in os.walk(str(p), followlinks=False):
                if stop is not None and stop.is_set():
                    break
                depth = len(root.split(os.sep)) - base_depth
                if max_depth and depth >= max_depth:
                    dirs[:] = []
                for d in dirs:
                    ep = os.path.join(root, d)
                    add(type(p)(ep), os.path.relpath(ep, str(p)), True)
                for fn in files:
                    if not fnmatch.fnmatch(fn.lower(), pattern.lower()):
                        continue
                    ep = os.path.join(root, fn)
                    add(type(p)(ep), os.path.relpath(ep, str(p)), False)
        else:
            for entry in os.scandir(str(p)):
                if stop is not None and stop.is_set():
                    break
                if not fnmatch.fnmatch(entry.name.lower(), pattern.lower()):
                    continue
                add(type(p)(entry.path), entry.name, entry.is_dir())
    except OSError as e:
        return err("нет доступа: %s" % e)

    if sort_by == "size":
        items.sort(key=lambda x: x["bytes"], reverse=True)
    elif sort_by == "mtime":
        items.sort(key=lambda x: x["mtime"], reverse=True)
    else:
        items.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    total_seen = len(items)
    page = items[offset:offset + limit]
    return ok(path=str(p), count=len(page), total_seen=total_seen,
              offset=offset, truncated=(offset + limit) < total_seen, items=page)
