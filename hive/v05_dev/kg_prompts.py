# -*- coding: utf-8 -*-
"""kg_prompts.py — системные промты hive по режиму и роли (v0.5.2, 1f2e9eab s5).

GO человека 21.12 (HR b98c39cf, п.5): «YAML-промты системные — остаются в коде
(их просто должно быть больше одного на сейчас); пользовательские промты —
отдельная задача». Отсюда границы модуля:

  * промты = файлы v05_dev/prompts/<mode>.<role>.yaml (правятся без правки кода,
    но едут в бандле exe — datas уже включает v05_dev целиком);
  * парсер — own stdlib mini-YAML (ключ: значение + block scalar '|'). PyYAML в
    frozen-сборке НЕТ (kg_paths.py: «сторонних библиотек внутри нет»), тянуть
    либу ради шести файлов = раздувать exe;
  * если файла/папки нет — молчаливый EMPTY запрещён: отдаём встроенный
    FALLBACK (= прежний SYSTEM_PROMPT из agent_loop) и честный source=
    'builtin:basic.agent'. Прежнее поведение агента сохраняется всегда.

Матрица (GO Q1): режим basic = 1 агент/1 модель; mid = 1 агент-исполнитель +
вторая модель ПРОВЕРКИ КАЧЕСТВА (роль reviewer, слот agent_2); high = рой
(исполнители + координатор + ревьювер). Плейсхолдеры {curly} — только в
user_task_template (его подставляет вызывающая сторона).

Запуск проверки: python v05_dev/test_mid_dual_model_yaml.py
"""
from __future__ import annotations

import io
import os

__version__ = "0.1"
__all__ = ["MODES", "ROLES", "MODE_ALIASES", "FALLBACK_PROMPT", "FALLBACK_ID",
           "parse_simple_yaml", "load_docs", "resolve", "render_user_task",
           "prompts_dir_candidates"]

MODES = ("basic", "mid", "high")
ROLES = ("agent", "worker", "coordinator", "reviewer")
# вторая шкала имён запрещена (канон = CHECK level в schema_v2 и очередь):
# «medium» — только алиас, как в kg_settings.MODE_ALIASES.
MODE_ALIASES = {"basic": "basic", "mid": "mid", "medium": "mid", "high": "high"}

FALLBACK_ID = "builtin:basic.agent"
# Дословно = SYSTEM_PROMPT agent_loop.py до s5: отсутствие YAML не меняет
# поведение агента (обратная совместимость сборок 0.4.4–0.5.1).
FALLBACK_PROMPT = """Ты — агент внутри клиента hive. У тебя есть инструменты (tools).
Правила:
- Работай только в разрешённых каталогах (PathGuard вернёт DENIED иначе).
- Для чтения больших файлов используй read_local_file_chunked (чанками).
- run_python_script требует подтверждения пользователя — предупреждай заранее.
- Не выдумывай данные: если инструмент вернул ошибку — сообщи и предложи шаг.
- Секреты/токены не печатай в ответах.
- Доступы (Jira/Zabbix/Confluence/ITCRM) НЕ выдумывай и НЕ проси пароль в чате:
  сначала credential_status — что настроено и чего не хватает; если не хватает —
  credential_setup (значение вводит человек в маскированное поле UI, в config.json
  его пишет харнес, ты значение не получаешь) либо позови человека на вкладку
  «Интеграции» той же вкладки «Агент». Проверка живьём — credential_check.
- Заверши задачу коротким итогом: что сделано, где результат."""


def parse_simple_yaml(text: str) -> dict:
    """Мини-YAML: скаляры `key: value` и block scalar `key: |` (+ один уровень
    вложенных карт). Комментариев внутри значений не поддерживаем — и не обещаем.

    Почему не ре. YAML — в frozen exe нет PyYAML; свой парсер = ~60 строк,
    полностью под контролем и тестируется без внешних зависимостей.
    """
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: dict = {}
    stack = [(-1, out)]          # (отступ, словарь) — один уровень здесь и не нужен, но дёшево
    i, n = 0, len(lines)

    def indent_of(s: str) -> int:
        return len(s) - len(s.lstrip(" \t"))

    while i < n:
        raw = lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        ind = indent_of(raw)
        while len(stack) > 1 and ind <= stack[-1][0]:
            stack.pop()
        target = stack[-1][1]
        if ":" not in stripped:
            i += 1
            continue
        key, _, rest = stripped.partition(":")
        key = key.strip()
        rest = rest.strip()
        if rest in ("|", "|-", "|+", ">"):
            # block scalar: собираем строки с бо́льшим отступом
            block, base = [], None
            i += 1
            while i < n:
                bl = lines[i]
                if bl.strip() == "":
                    block.append("")
                    i += 1
                    continue
                bi = indent_of(bl)
                if bi <= ind:
                    break
                if base is None:
                    base = bi
                block.append(bl[base:] if bi >= base else bl.lstrip(" \t"))
                i += 1
            while block and block[-1] == "":
                block.pop()
            target[key] = "\n".join(block) + ("\n" if rest != "|-" else "")
            continue
        if rest == "":
            child: dict = {}
            target[key] = child
            stack.append((ind, child))
            i += 1
            continue
        val = rest
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        target[key] = val
        i += 1
    return out


def prompts_dir_candidates(explicit: str | None = None) -> list:
    """Каталоги-кандидаты с prompts/ — тот же порядок, что у store._v2_schema_dirs:
    явный > dev-дерево (рядом с модулем) > frozen-распаковка > каталог exe."""
    import sys
    here = os.path.dirname(os.path.abspath(__file__))
    cands = []
    if explicit:
        cands.append(explicit)
    cands += [os.path.join(here, "prompts"),
              os.path.join(os.getcwd(), "v05_dev", "prompts")]
    meipass = getattr(sys, "_MEIPASS", "") or ""
    if meipass:
        cands.insert(0, os.path.join(meipass, "v05_dev", "prompts"))
    if getattr(sys, "frozen", False):
        try:
            cands.insert(0, os.path.join(os.path.dirname(
                os.path.abspath(sys.executable)), "v05_dev", "prompts"))
        except Exception:  # noqa: BLE001
            pass
    return cands


def load_docs(prompts_dir: str | None = None) -> tuple:
    """(каталог|None, {id: doc}) — doc из YAML; кривой файл пропускаем, не падая."""
    for d in prompts_dir_candidates(prompts_dir):
        if not d or not os.path.isdir(d):
            continue
        docs = {}
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".yaml"):
                continue
            p = os.path.join(d, fn)
            try:
                with io.open(p, encoding="utf-8") as f:
                    doc = parse_simple_yaml(f.read())
                if doc.get("prompt") or doc.get("template"):
                    docs.setdefault(doc.get("id") or fn[:-5], doc)
            except Exception:  # noqa: BLE001 — битый YAML не роняет агента
                continue
        if docs:
            return d, docs
    return None, {}


def norm_mode(mode) -> str:
    return MODE_ALIASES.get(str(mode or "").strip().lower(), "basic")


def norm_role(role) -> str:
    r = str(role or "").strip().lower()
    return r if r in ROLES else "agent"


def resolve(mode="basic", role="agent", docs: dict | None = None,
            prompts_dir: str | None = None) -> dict:
    """Системный промт режим×роль. Всегда возвращает непустой промпт.

    {id, name, prompt, source} ; source: 'file:<путь>' | 'builtin:basic.agent'
    (fallback = прежнее поведение, отсутствие файлов не меняет сборку).
    """
    mode, role = norm_mode(mode), norm_role(role)
    if docs is None:
        _, docs = load_docs(prompts_dir)
        prompts_dir = None
    key = "%s.%s" % (mode, role)
    doc = docs.get(key)
    if doc and str(doc.get("prompt") or "").strip():
        return {"id": doc.get("id") or key, "name": doc.get("name") or key,
                "prompt": doc["prompt"].strip("\n"), "source": "yaml"}
    # нет роли для режима — попробуй агента этого же режима (basic.worker -> basic.agent)
    fallback_key = "%s.agent" % mode
    doc = docs.get(fallback_key)
    if doc and str(doc.get("prompt") or "").strip():
        return {"id": doc.get("id") or fallback_key,
                "name": doc.get("name") or fallback_key,
                "prompt": doc["prompt"].strip("\n"), "source": "yaml"}
    return {"id": FALLBACK_ID, "name": "встроенный промт (YAML не найден)",
            "prompt": FALLBACK_PROMPT, "source": "builtin"}


def render_user_task(fields: dict | None = None, docs: dict | None = None,
                     prompts_dir: str | None = None) -> str:
    """Постановка задачи по шаблону user_task_template (GO п.5: задачи клиентов —
    в шаблон; UI-редактор промтов — отдельная задача). Неизвестные плейсхолдеры
    сохраняются как есть (opus-безопасно: молча не теряем чужие токены)."""
    if docs is None:
        _, docs = load_docs(prompts_dir)
    doc = docs.get("user_task_template") or {}
    tpl = str(doc.get("template") or "").strip()
    if not tpl:
        # YAML недоступен — честный плоский вариант, а не падение
        tpl = ("Задача: {title}\nУровень: {level}\nКонтекст: {context}\n"
               "Ожидаемый результат (артефакт): {artifact}\n"
               "Ограничения: {limits}\nСрок: {deadline}")
    fields = fields or {}
    out = tpl
    for k, v in fields.items():
        out = out.replace("{%s}" % k, "" if v is None else str(v))
    return out
