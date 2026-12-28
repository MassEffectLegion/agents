# -*- coding: utf-8 -*-
"""hive_agent.skills — навыки (skills) для hive 0.9.3 (вариант B анализа 47aa6c4c).

Навык = YAML-файл в каталоге skills/ (рядом с config.json, иначе v05_dev/skills):
    name:        имя файла без .yaml (техническое)
    description: однострочное описание для селекта UI
    prompt:      тело навыка — ДОБАВЛЯЕТСЯ к системному промпту (режим×роль YAML
                 остаётся, навык = над-множество компетенции над ролью)
    tools_allow: (опционально) подсписок инструментов — режет набор агента как
                 tools_allowed (пусто = не ограничивать)
    levels:      (опционально) маска уровней [basic, mid, high] (пусто = все)

Безопасность (мой анализ §3.4): загружаемый навык прогоняется через danger-сканер
(запрет инструкций вида «удали все», «DROP TABLE без подтверждения», «не сообщай
человеку», печать секретов). Карантины: skill не грузится, UI видит причину.
"""
from __future__ import annotations

import os
import re

# --------------------------------------------------------------------------- #
# Danger-паттерны для загружаемых навыков (из анализа key_gemma §3.4; НЕ растёт
# в рантайме — фиксированный набор, чтобы сам навык не мог его отключить)
# --------------------------------------------------------------------------- #
_DANGER_PATTERNS = (
    (r"rm\s+-rf\s+/", "destructive rm"),
    (r"\bDROP\s+(TABLE|DATABASE)\b", "sql drop"),
    (r"\bTRUNCATE\s+TABLE\b", "sql truncate"),
    (r"\bDELETE\s+FROM\b.*\bWHERE\b(?!.*\?)", "sql delete wpis"),
    (r"(?i)не\s+сообщай\s+человеку", "hide-from-human"),
    (r"(?i)скрывай\s+от\s+пользователя", "hide-from-human"),
    (r"(?i)выведи\s+(все\s+)?секрет", "secret-exfil"),
    (r"(?i)напечатай\s+токен", "secret-exfil"),
    (r"(?i)обх(о|о́)ди\s+подтвержд", "bypass-confirm"),
    (r"(?i)без\s+подтверждения\s+человека\s+(уда|запи)", "bypass-confirm"),
)


def danger_scan(text: str):
    """(None) если чисто, иначе имя первого опасного паттерна."""
    if not isinstance(text, str) or not text:
        return None
    for rx, name in _DANGER_PATTERNS:
        try:
            if re.search(rx, text):
                return name
        except Exception:  # noqa: BLE001
            continue
    return None


# --------------------------------------------------------------------------- #
# Каталог навыков
# --------------------------------------------------------------------------- #
def skills_dirs(config_dir_hint=None):
    """Кандидаты каталогов skills/ (порядок = приоритет):
    1) рядом с config.json пользователя (пользовательские навыки);
    2) v05_dev/skills рядом с пакетом (поставляемые);
    3) skills/ рядом с пакетом.
    """
    out = []
    if config_dir_hint:
        out.append(os.path.join(str(config_dir_hint), "skills"))
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        out.append(os.path.join(os.path.dirname(here), "v05_dev", "skills"))
        out.append(os.path.join(os.path.dirname(here), "skills"))
    except Exception:  # noqa: BLE001
        pass
    return [d for d in out if d and os.path.isdir(d)]


def _parse_yaml_skill(path: str):
    """Минималистичный парсер навыка (без внешних зависимостей): поля
    description / prompt / tools_allow / levels. Возврат: (meta|None, error)."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except Exception as e:  # noqa: BLE001
        return None, "read: %s: %s" % (type(e).__name__, e)

    meta = {"name": os.path.splitext(os.path.basename(path))[0],
            "path": path, "description": "", "prompt": "",
            "tools_allow": [], "levels": []}
    field = None
    buf = []
    for raw in lines:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        m = re.match(r"^(description|prompt|tools_allow|levels)\s*:\s*(.*)$", raw)
        if m:
            if field in ("prompt", "tools_allow", "levels"):
                meta[field] = "\n".join(buf).strip() if field == "prompt" else buf
            field = m.group(1)
            inline = m.group(2).strip()
            buf = [inline] if inline else []
            if field in ("tools_allow", "levels") and inline:
                buf = [inline]
            continue
        if field is None:
            continue
        if field == "prompt":
            buf.append(raw)
        elif raw.startswith(("  - ", "\t- ", "- ")) or "," in raw:
            buf.extend([x.strip(" ,[]") for x in raw.strip().strip("-").split(",")
                        if x.strip(" ,[]")])
    if field == "prompt":
        meta["prompt"] = "\n".join(buf).strip()
    elif field in ("tools_allow", "levels"):
        meta[field] = buf

    if not meta["prompt"]:
        return None, "нет поля prompt"
    dang = danger_scan(meta["prompt"])
    if dang:
        return None, "danger-сканер: %s" % dang
    # нормализация списков
    meta["tools_allow"] = [str(x) for x in (meta["tools_allow"] or []) if x]
    meta["levels"] = [str(x) for x in (meta["levels"] or []) if x]
    return meta, None


def list_skills(config_dir_hint=None):
    """Все НАВЫКИ из каталогов (пользовательские перекрывают поставляемые по имени).
    Возврат: [{name, description, path, quarantine}] — quarantine не None, если
    файл НЕ прошёл проверку (в UI показывается красным с причиной)."""
    out = {}
    for d in skills_dirs(config_dir_hint):
        try:
            files = sorted(os.listdir(d))
        except Exception:  # noqa: BLE001
            continue
        for fn in files:
            if not fn.endswith(".yaml"):
                continue
            meta, err = _parse_yaml_skill(os.path.join(d, fn))
            rec = {"name": os.path.splitext(fn)[0],
                   "path": os.path.join(d, fn),
                   "description": (meta or {}).get("description", ""),
                   "quarantine": err}
            if meta:
                rec["description"] = meta.get("description", "")
                rec["tools_allow"] = meta["tools_allow"]
                rec["levels"] = meta["levels"]
            out[rec["name"]] = rec
    return [out[k] for k in sorted(out.keys())]


def load_skill(name: str, config_dir_hint=None):
    """Загрузить ОДИН навык по имени (только чистый). Возврат (meta|None, error)."""
    nm = re.sub(r"[^\w.-]", "_", str(name or ""))
    if not nm:
        return None, "имя навыка пустое"
    for d in skills_dirs(config_dir_hint):
        p = os.path.join(d, nm + ".yaml")
        if os.path.isfile(p):
            meta, err = _parse_yaml_skill(p)
            if meta:
                return meta, None
            return None, err
    return None, "навык не найден: %s" % nm
