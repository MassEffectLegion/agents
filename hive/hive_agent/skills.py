# -*- coding: utf-8 -*-
"""hive_agent.skills — навыки (skills) для hive 0.9.17 (P6-бэк, ЦИКЛ-4).

ДВА формата в ОДНОМ каталоге skills/ (оба видны в list_skills()):

  1) КАТАЛОГ НАВЫКА (0.9.17, основной) — skills/<name>/SKILL.md:
         ---
         name: security
         description: однострочное описание для селекта UI
         tools_allow: [file_read, grep]      # опционально
         levels: [basic, mid, high]          # опционально
         ---
         <тело файла = ПРОМПТ навыка>

  2) LEGACY YAML (0.9.3, 47aa6c4c) — skills/<name>.yaml:
         description: ...
         prompt: |
           ...
         tools_allow: [...]
         levels: [...]

Правила (ТЗ 0.9.17 P6-бэк):
  * skills_dirs() — ПРИОРИТЕТ НЕ МЕНЯЕТСЯ: каталог рядом с config.json
    пользователя -> v05_dev/skills рядом с пакетом -> skills/ рядом с пакетом;
  * danger-скан (danger_scan) — на ВХОДЕ для ОБОИХ форматов (и описание, и тело);
  * при пустом skills/ создаются 3 примера: security, doc_writer, postgres_expert;
  * load_skill() возвращает meta с 'prompt' (тело), 'dir' (КААТАЛОГ навыка),
    'path' (файл — его читает UI), 'name', 'description', 'tools_allow', 'levels'.

Безопасность (анализ §3.4): загружаемый навык прогоняется через danger-сканер
(запрет инструкций вида «удали все», «DROP TABLE без подтверждения», «не сообщай
человеку», печать секретов). Карантины: навык не грузится, UI видит причину.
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
def _db_skills_dir(config_dir_hint=None) -> str:
    """0.9.18 P-SKILLS-DIR: каталог навыков из app_settings (ключ skills.dir).

    Тихая неудача -> "" (нет БД/ключа/каталога = прежний порядок поиска).
    Читаем через settings_store.effective_config — тот же источник правды, что
    load_config (0.9.17 P1); watcher (<=1.5 c) даёт подхват без перезапуска.
    """
    try:
        hint = str(config_dir_hint or "").strip()
        if not hint:
            return ""
        cfg_path = os.path.join(hint, "config.json")
        if not os.path.isfile(cfg_path):
            return ""
        from . import settings_store as _ss
        eff = _ss.effective_config(cfg_path) or {}
        sec = eff.get("skills") or {}
        d = str(sec.get("dir") or "").strip() if isinstance(sec, dict) else ""
        return d if (d and os.path.isdir(d)) else ""
    except Exception:  # noqa: BLE001
        return ""


def skills_dirs(config_dir_hint=None):
    """Кандидаты каталогов skills/ (порядок = приоритет, 0.9.3 — НЕ МЕНЯТЬ):
    1) рядом с config.json пользователя (пользовательские навыки);
    2) v05_dev/skills рядом с пакетом (поставляемые);
    3) skills/ рядом с пакетом.

    0.9.18 P-SKILLS-DIR (HTQ a2b42ef8): приоритет 0 — app_settings `skills.dir`
    (его задаёт человек кнопкой «Инициализация»). Пусто / нет БД / каталог
    недоступен = NOTHING не меняется (нулевая регрессия).
    """
    out = []
    _db = _db_skills_dir(config_dir_hint)
    if _db:
        out.append(_db)
    if config_dir_hint:
        out.append(os.path.join(str(config_dir_hint), "skills"))
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        out.append(os.path.join(os.path.dirname(here), "v05_dev", "skills"))
        out.append(os.path.join(os.path.dirname(here), "skills"))
    except Exception:  # noqa: BLE001
        pass
    return [d for d in out if d and os.path.isdir(d)]


def skills_root(config_dir_hint=None, create: bool = True) -> str:
    """Первый существующий каталог навыков (по приоритету skills_dirs).
    Нет ни одного -> создать пользовательский (config_dir_hint/skills) либо
    v05_dev/skills рядом с пакетом. Пустая строка = каталог недоступен.
    """
    dirs = skills_dirs(config_dir_hint)
    if dirs:
        return dirs[0]
    cand = ""
    if config_dir_hint:
        cand = os.path.join(str(config_dir_hint), "skills")
    else:
        try:
            here = os.path.dirname(os.path.abspath(__file__))
            cand = os.path.join(os.path.dirname(here), "v05_dev", "skills")
        except Exception:  # noqa: BLE001
            cand = ""
    if cand and create:
        try:
            os.makedirs(cand, exist_ok=True)
        except Exception:  # noqa: BLE001
            return ""
    return cand or ""


def _as_list(v):
    """Список строк из list | 'a, b' | '[a, b]' | None."""
    if isinstance(v, (list, tuple)):
        return [str(x).strip() for x in v if str(x).strip()]
    if isinstance(v, str):
        s = v.strip().strip("[]")
        return [x.strip().strip("'\"") for x in s.split(",") if x.strip()]
    return []


# --------------------------------------------------------------------------- #
# Формат 1 (0.9.17): КАТАЛОГ НАВЫКА — skills/<name>/SKILL.md
# --------------------------------------------------------------------------- #
def _parse_frontmatter(text: str):
    """(fields, body) из SKILL.md. Нет frontmatter -> ({}, text)."""
    lines = (text or "").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text or ""
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        return {}, text or ""
    fields = {}
    key = None
    for raw in lines[1:end]:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        m = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", raw)
        if m:
            key = m.group(1).strip().lower()
            val = m.group(2).strip()
            if val.startswith("[") and val.endswith("]"):
                fields[key] = _as_list(val)
            else:
                fields[key] = val.strip("'\"")
            continue
        if key and raw.strip().startswith("- "):
            cur = fields.get(key)
            if not isinstance(cur, list):
                cur = []
            cur.append(raw.strip()[2:].strip().strip("'\""))
            fields[key] = cur
    body = "\n".join(lines[end + 1:]).strip()
    return fields, body


def _parse_skill_md(path: str):
    """Разобрать skills/<name>/SKILL.md. Возврат: (meta|None, error)."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except Exception as e:  # noqa: BLE001
        return None, "read: %s: %s" % (type(e).__name__, e)
    fields, body = _parse_frontmatter(text)
    d = os.path.dirname(path)
    name = str(fields.get("name") or os.path.basename(d) or "").strip()
    meta = {"name": name, "path": path, "dir": d, "kind": "dir",
            "description": str(fields.get("description") or "").strip(),
            "prompt": body.strip(),
            "tools_allow": _as_list(fields.get("tools_allow")),
            "levels": _as_list(fields.get("levels"))}
    if not meta["prompt"]:
        return None, "нет тела навыка (промпта) после frontmatter"
    dang = danger_scan(meta["prompt"]) or danger_scan(meta["description"])
    if dang:
        return None, "danger-сканер: %s" % dang
    return meta, None


# --------------------------------------------------------------------------- #
# Формат 2 (0.9.3, legacy): skills/<name>.yaml
# --------------------------------------------------------------------------- #
def _parse_yaml_skill(path: str):
    """Минималистичный парсер навыка (без внешних зависимостей): поля
    description / prompt / tools_allow / levels. Возврат: (meta|None, error)."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except Exception as e:  # noqa: BLE001
        return None, "read: %s: %s" % (type(e).__name__, e)

    meta = {"name": os.path.splitext(os.path.basename(path))[0],
            "path": path, "dir": os.path.dirname(path), "kind": "yaml",
            "description": "", "prompt": "",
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
    dang = danger_scan(meta["prompt"]) or danger_scan(meta["description"])
    if dang:
        return None, "danger-сканер: %s" % dang
    # нормализация списков
    meta["tools_allow"] = [str(x) for x in (meta["tools_allow"] or []) if x]
    meta["levels"] = [str(x) for x in (meta["levels"] or []) if x]
    return meta, None


# --------------------------------------------------------------------------- #
# Примеры навыков (создаются, когда каталог навыков ПУСТ)
# --------------------------------------------------------------------------- #
EXAMPLES = {
    "security": {
        "description": "Аудит безопасности: секреты, права, опасные операции",
        "tools_allow": [],
        "levels": [],
        "prompt": (
            "Ты — профиль «безопасность». Правила работы:\n"
            "1. Секреты (токены, пароли, ключи) НИКОГДА не печатай в ответе и в логах —\n"
            "   ссылайся на имя переменной/поля, а не на значение.\n"
            "2. Перед любой записью/удалением — явное подтверждение человека.\n"
            "3. Проверяй: права доступа, открытые порты, опасные паттерны в коде\n"
            "   (eval, shell=True, SQL-конкатенация), устаревшие зависимости.\n"
            "4. Находки — списком: критичность (high/mid/low), файл:строка, что делать.\n"
            "5. Не выдумывай уязвимости: если не проверено — пиши «не проверено».\n"
        ),
    },
    "doc_writer": {
        "description": "Документация: README, отчёты, инструкции",
        "tools_allow": [],
        "levels": [],
        "prompt": (
            "Ты — профиль «документация». Правила работы:\n"
            "1. Структура: что сделано -> как проверить -> ограничения.\n"
            "2. Только факты из задачи и файлов; непроверенное помечай «не проверено».\n"
            "3. Пути, команды и имена файлов — дословно, в обратных кавычках.\n"
            "4. Без воды и без пересказа ТЗ; пиши коротко и по делу.\n"
            "5. Итог — markdown-файл в каталоге артефактов задачи.\n"
        ),
    },
    "postgres_expert": {
        "description": "PostgreSQL: запросы, индексы, планы, миграции",
        "tools_allow": [],
        "levels": [],
        "prompt": (
            "Ты — профиль «PostgreSQL». Правила работы:\n"
            "1. Любые изменения схемы/данных — только после подтверждения человека.\n"
            "2. Сначала EXPLAIN (ANALYZE, BUFFERS), потом выводы о плане.\n"
            "3. Миграции — идемпотентные (IF NOT EXISTS), с откатом.\n"
            "4. Не предлагай DROP/TRUNCATE без явной просьбы.\n"
            "5. В ответе — SQL дословно и ожидаемый эффект.\n"
        ),
    },
}


def _example_md(kind: str) -> str:
    ex = EXAMPLES[kind]
    lines = ["---", "name: %s" % kind,
             "description: %s" % ex["description"]]
    if ex.get("tools_allow"):
        lines.append("tools_allow: [%s]" % ", ".join(ex["tools_allow"]))
    if ex.get("levels"):
        lines.append("levels: [%s]" % ", ".join(ex["levels"]))
    lines.append("---")
    lines.append("")
    lines.append(ex["prompt"].rstrip())
    lines.append("")
    return "\n".join(lines)


def create_example(kind: str, config_dir_hint=None):
    """Создать пример навыка skills/<kind>/SKILL.md. Возврат (meta|None, error)."""
    k = str(kind or "").strip().lower()
    if k not in EXAMPLES:
        return None, "неизвестный пример: %s (есть: %s)" % (
            kind, ", ".join(sorted(EXAMPLES)))
    root = skills_root(config_dir_hint, create=True)
    if not root:
        return None, "каталог навыков недоступен"
    d = os.path.join(root, k)
    p = os.path.join(d, "SKILL.md")
    try:
        os.makedirs(d, exist_ok=True)
        if not os.path.isfile(p):
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write(_example_md(k))
    except Exception as e:  # noqa: BLE001
        return None, "write: %s: %s" % (type(e).__name__, e)
    return _parse_skill_md(p)


def ensure_examples(config_dir_hint=None) -> list:
    """Если навыков НЕТ — создать 3 примера (security, doc_writer, postgres_expert).
    Возврат: список созданных имён (пусто = уже были / не удалось)."""
    made = []
    try:
        if list_skills(config_dir_hint, _no_examples=True):
            return made
    except Exception:  # noqa: BLE001
        return made
    for k in ("security", "doc_writer", "postgres_expert"):
        meta, err = create_example(k, config_dir_hint)
        if meta:
            made.append(k)
    return made


# --------------------------------------------------------------------------- #
# Единый список навыков (ОБА формата)
# --------------------------------------------------------------------------- #
def list_skills(config_dir_hint=None, _no_examples: bool = False):
    """Все НАВЫКИ из каталогов (пользовательские перекрывают поставляемые по имени).
    ОБА формата: skills/<name>/SKILL.md (каталог) и skills/<name>.yaml (legacy).
    Возврат: [{name, description, path, dir, kind, tools_allow, levels, quarantine}]
    — quarantine не None, если навык НЕ прошёл проверку (в UI красным с причиной).
    """
    out = {}
    for d in skills_dirs(config_dir_hint):
        try:
            entries = sorted(os.listdir(d))
        except Exception:  # noqa: BLE001
            continue
        for fn in entries:
            full = os.path.join(d, fn)
            if os.path.isdir(full):
                md = os.path.join(full, "SKILL.md")
                if not os.path.isfile(md):
                    continue
                meta, err = _parse_skill_md(md)
                rec = {"name": (meta or {}).get("name") or fn,
                       "path": md, "dir": full, "kind": "dir",
                       "description": (meta or {}).get("description", ""),
                       "quarantine": err}
                if meta:
                    rec["tools_allow"] = meta["tools_allow"]
                    rec["levels"] = meta["levels"]
                out[rec["name"]] = rec
                continue
            if not fn.endswith(".yaml"):
                continue
            meta, err = _parse_yaml_skill(full)
            rec = {"name": os.path.splitext(fn)[0],
                   "path": full, "dir": d, "kind": "yaml",
                   "description": (meta or {}).get("description", ""),
                   "quarantine": err}
            if meta:
                rec["description"] = meta.get("description", "")
                rec["tools_allow"] = meta["tools_allow"]
                rec["levels"] = meta["levels"]
            out[rec["name"]] = rec
    if not out and not _no_examples:
        try:
            ensure_examples(config_dir_hint)
        except Exception:  # noqa: BLE001
            pass
        if skills_dirs(config_dir_hint):
            return list_skills(config_dir_hint, _no_examples=True)
    return [out[k] for k in sorted(out.keys())]


def load_skill(name: str, config_dir_hint=None):
    """Загрузить ОДИН навык по имени (только чистый). Возврат (meta|None, error).

    Порядок поиска в каждом каталоге (приоритет каталогов — skills_dirs):
      1) <dir>/<name>/SKILL.md   (каталог навыка, 0.9.17)
      2) <dir>/<name>.yaml       (legacy 0.9.3)
    meta несёт: name, description, prompt, dir (каталог навыка), path (файл),
    tools_allow, levels, kind.
    """
    nm = re.sub(r"[^\w.-]", "_", str(name or ""))
    if not nm:
        return None, "имя навыка пустое"
    for d in skills_dirs(config_dir_hint):
        md = os.path.join(d, nm, "SKILL.md")
        if os.path.isfile(md):
            meta, err = _parse_skill_md(md)
            if meta:
                return meta, None
            return None, err
        p = os.path.join(d, nm + ".yaml")
        if os.path.isfile(p):
            meta, err = _parse_yaml_skill(p)
            if meta:
                return meta, None
            return None, err
    return None, "навык не найден: %s" % nm


# --------------------------------------------------------------------------- #
# Операции с каталогом навыков (мост UI, ЦИКЛ-4)
# --------------------------------------------------------------------------- #
def skill_read(name: str, config_dir_hint=None):
    """Прочитать SKILL.md навыка (read-only). Возврат (text|None, path, error)."""
    nm = re.sub(r"[^\w.-]", "_", str(name or ""))
    if not nm:
        return None, "", "имя навыка пустое"
    for d in skills_dirs(config_dir_hint):
        md = os.path.join(d, nm, "SKILL.md")
        if os.path.isfile(md):
            try:
                with open(md, "r", encoding="utf-8", errors="replace") as f:
                    return f.read(), md, None
            except Exception as e:  # noqa: BLE001
                return None, md, "read: %s: %s" % (type(e).__name__, e)
        p = os.path.join(d, nm + ".yaml")
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    return f.read(), p, None
            except Exception as e:  # noqa: BLE001
                return None, p, "read: %s: %s" % (type(e).__name__, e)
    return None, "", "навык не найден: %s" % nm


def skill_delete(name: str, config_dir_hint=None):
    """Удалить навык (каталог навыка или legacy yaml). Возврат (ok, error)."""
    nm = re.sub(r"[^\w.-]", "_", str(name or ""))
    if not nm:
        return False, "имя навыка пустое"
    import shutil
    for d in skills_dirs(config_dir_hint):
        sd = os.path.join(d, nm)
        if os.path.isdir(sd) and os.path.isfile(os.path.join(sd, "SKILL.md")):
            try:
                shutil.rmtree(sd)
                return True, None
            except Exception as e:  # noqa: BLE001
                return False, "delete: %s: %s" % (type(e).__name__, e)
        p = os.path.join(d, nm + ".yaml")
        if os.path.isfile(p):
            try:
                os.remove(p)
                return True, None
            except Exception as e:  # noqa: BLE001
                return False, "delete: %s: %s" % (type(e).__name__, e)
    return False, "навык не найден: %s" % nm


def skill_add_dir(src_dir: str, config_dir_hint=None):
    """Скопировать каталог навыка (с SKILL.md) в каталог навыков.
    Возврат (meta|None, error)."""
    import shutil
    src = str(src_dir or "").strip()
    if not src or not os.path.isdir(src):
        return None, "каталог не найден: %s" % src
    md = os.path.join(src, "SKILL.md")
    if not os.path.isfile(md):
        return None, "в каталоге нет SKILL.md"
    meta, err = _parse_skill_md(md)
    if not meta:
        return None, err or "навык не прошёл проверку"
    root = skills_root(config_dir_hint, create=True)
    if not root:
        return None, "каталог навыков недоступен"
    dst = os.path.join(root, meta["name"])
    try:
        if os.path.abspath(dst) != os.path.abspath(src):
            if os.path.isdir(dst):
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
    except Exception as e:  # noqa: BLE001
        return None, "copy: %s: %s" % (type(e).__name__, e)
    return _parse_skill_md(os.path.join(dst, "SKILL.md"))
