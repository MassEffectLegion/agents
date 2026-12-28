# -*- coding: utf-8 -*-
"""hive_agent/tools/helpers.py — общие утилиты инструментов."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

RESULT_MAX = 20000  # усечение result в tool_events / ответах


def ok(**payload) -> str:
    return json.dumps({"ok": True, **payload}, ensure_ascii=False)


def err(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


def is_binary(data: bytes) -> bool:
    """Грубая эвристика: NUL или высокая доля не-UTF-8."""
    if b"\x00" in data[:8192]:
        return True
    sample = data[:8192]
    try:
        sample.decode("utf-8")
        return False
    except UnicodeDecodeError:
        bad = sum(1 for b in sample if b < 9 or (13 < b < 32))
        return bad > len(sample) * 0.1


def read_text_file(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace")


def truncate_result(s: str, limit: int = RESULT_MAX) -> tuple[str, bool]:
    if len(s) <= limit:
        return s, False
    return s[:limit], True


def clamp(v, lo, hi, default):
    try:
        v = int(v)
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


def save_full_output(logs_dir: str, prefix: str, text: str) -> str:
    """Сохранить полный вывод в logs/ и вернуть путь (усечение больших результатов)."""
    os.makedirs(logs_dir, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    path = os.path.join(logs_dir, f"{prefix}_{ts}_{os.getpid()}.log")
    with open(path, "w", encoding="utf-8", errors="replace") as f:
        f.write(text)
    return str(Path(path).resolve())


def http_post(api_base: str, api_key: str, path: str, payload: dict,
              timeout: int = 60, retry_max: int = 3):
    """POST JSON с retry 429/5xx (backoff 1/2/4). Возвращает распарсенный JSON.
    Бросает RuntimeError с человекочитаемым текстом. Секреты не логируются."""
    import requests
    url = api_base.rstrip("/") + path
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    last = None
    for attempt in range(retry_max + 1):
        try:
            r = requests.post(url, json=payload, headers=headers, timeout=timeout)
            if r.status_code in (429, 500, 502, 503, 504) and attempt < retry_max:
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 401:
                raise RuntimeError("Неверный API-токен (проверьте config.json)")
            r.raise_for_status()
            return r.json()
        except requests.exceptions.RequestException as e:
            last = e
            if attempt < retry_max:
                time.sleep(2 ** attempt)
                continue
    raise RuntimeError(f"HTTP-запрос не выполнен: {last}")


def http_get(api_base: str, api_key: str, path: str, timeout: int = 30):
    import requests
    url = api_base.rstrip("/") + path
    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    r = requests.get(url, headers=headers, timeout=timeout)
    r.raise_for_status()
    return r.json()
