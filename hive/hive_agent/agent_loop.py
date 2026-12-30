# -*- coding: utf-8 -*-
"""hive_agent/agent_loop.py — AgentLoop: задача -> LLM -> tools -> ответ.

Канон: f4469eda_s2v2_agentloop.md.
- non-streaming /v1/chat/completions, tools=[21 схем], tool_choice=auto
- retry 429/5xx (backoff 1/2/4с), Stop=threading.Event
- finish_reason='tool_calls'; arguments=json-строка (try/except)
- usage: prompt/completion/total + cached/reasoning (оба варианта полей)
- max_steps=20; один активный поток; события в queue.Queue (poll-паттерн)
- confirm-гейт run_python_script (блокирующий confirm_cb)
"""
from __future__ import annotations

import json
import queue
import threading
import time
import traceback
import weakref
from dataclasses import dataclass

from . import tools as tools_registry
from .config import AgentConfig

SYSTEM_PROMPT = """Ты — агент внутри клиента hive. У тебя есть инструменты (tools).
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

# 0.9.17 P9(в): правило отчёта человеку. Добавляется и к встроенному SYSTEM_PROMPT,
# и к YAML-промту (см. _system_prompt: return text + _REPORT_PROMPT_BLOCK) — иначе
# при загрузке YAML-промта режим×роль правило терялось бы.
_REPORT_PROMPT_BLOCK = (
    "\n\n# ОТЧЁТ ЧЕЛОВЕКУ (0.9.17 P9)\n"
    "- По завершении задачи ВСЕГДА вызывай report_to_human(text=<итог: что сделано, "
    "где результат>, kind=\"report\") — итог попадёт человеку в панель «Вопросы» "
    "(human_request). Обычный текст ответа НЕ заменяет report_to_human.\n"
    "- Нужно решение или ответ человека — report_to_human(text=<вопрос>, "
    "kind=\"question\"): инструмент запишет вопрос в human_request и подождёт ответ "
    "до 300 с. Не выдумывай ответ за человека.\n"
)
SYSTEM_PROMPT = SYSTEM_PROMPT + _REPORT_PROMPT_BLOCK


class StopRequested(Exception):
    pass


class ToolError(Exception):
    pass


@dataclass
class UsageAccumulator:
    prompt: int = 0
    completion: int = 0
    total: int = 0
    cached: int = 0
    reasoning: int = 0
    llm_latency_ms: int = 0
    steps: int = 0

    def add(self, usage: dict, latency_ms: int) -> None:
        self.prompt += usage.get("prompt_tokens", 0) or 0
        self.completion += usage.get("completion_tokens", 0) or 0
        self.total += usage.get("total_tokens", 0) or 0
        d = usage.get("completion_tokens_details") or usage.get("details") or {}
        pd = usage.get("prompt_tokens_details") or {}
        self.cached += pd.get("cached_tokens", 0) or d.get("cached_tokens", 0) or 0
        self.reasoning += d.get("reasoning_tokens", 0) or 0
        self.llm_latency_ms += latency_ms
        self.steps += 1

    def tok_s(self) -> float:
        if not self.llm_latency_ms:
            return 0.0
        return round(self.completion / (self.llm_latency_ms / 1000), 1)

    def as_dict(self) -> dict:
        return {"prompt": self.prompt, "completion": self.completion,
                "total": self.total, "cached": self.cached,
                "reasoning_tokens": self.reasoning, "tok_s": self.tok_s(),
                "llm_latency_ms": self.llm_latency_ms, "steps": self.steps}


# 0.9.3 (47aa6c4c, Q-A): реестр живых циклов (weakrefs) — mcp_tools_changed
# запускает пересборку schemas/callables у всех живых AgentLoop.
_LIVE_LOOPS = weakref.WeakSet()

# 0.9.17 P5: предохранитель цикла при limits_enabled=false.
# ТЗ ссылается на «верх валидатора config.py:797 = 500», но в локальном
# hive_agent/config.py (305 стр.) валидатора с потолком нет
# (from_dict: c.max_steps = int(agent.get("max_steps", 20))).
# Поэтому константа живёт здесь; при появлении валидатора в config.py —
# брать значение оттуда. Это НЕ «лимит из настроек», а предохранитель.
_UNLIMITED_STEPS = 500


def _all_live_loops():
    try:
        return list(_LIVE_LOOPS)
    except Exception:  # noqa: BLE001
        return []


class AgentLoop:
    def __init__(self, cfg: AgentConfig, api, store, events: queue.Queue,
                 stop: threading.Event, confirm_cb=None, granted=None,
                 task_id=None, budget=None, role_name=None):
        self.cfg = cfg
        # 0.9.14 п.5: имя+роль участника (из диспетчера) — поле role в
        # событиях _emit: в логах/истории видно, кто что делает.
        self.role_name = role_name
        self.api = api            # ApiClient: post(path, json=..., timeout=...) -> resp
        self.store = store
        self.events = events
        self.stop = stop
        self.confirm_cb = confirm_cb
        self.usage_total = UsageAccumulator()
        # v0.5.0 S4 (199251a8, bravo): бюджет-контроль задачи. task_id — из
        # task_queue (проброс из AgentService); budget — S4Budget (может быть
        # None = бюджет выключен, поведение 0.4.4 сохранено).
        self.task_id = task_id
        self.budget = budget
        # v0.4.2 (9686f513): cfg передаём в реестр — иначе подключаемые библиотеки
        # (браузер/глаза/офис) не попадут в набор инструментов цикла.
        self.schemas, self.callables = tools_registry.registry(cfg)
        # v0.3.0 (f89fbdcb): фильтр по allowlist из UI/конфига (tools_allowed).
        # Пустой список = все инструменты (поведение прежних сборок unchanged).
        # v0.3.4 (99446aca): память «разрешено в этой сессии» для автонажатия.
        # v0.4.1 (9686f513, P2-7): granted — память сессии ОТ AgentService: она
        # переживает пересоздание AgentLoop между запусками задачи (в 0.4.0 память
        # жила внутри цикла, и «разрешить на сессию» умирало вместе с ним).
        self._policy_granted = set(granted or [])
        # P2-7: инструменты, одобренные «пакетом» в ТЕКУЩЕМ шаге (набор tool_calls
        # одного ответа модели). Сбрасывается в начале каждого шага.
        self._batch_tools = set()
        _allow = set(getattr(cfg, "tools_allowed", None) or [])
        if _allow:
            self.schemas = [s for s in self.schemas
                            if s.get("function", {}).get("name") in _allow]
            self.callables = {k: v for k, v in self.callables.items() if k in _allow}
        # 0.9.3 (47aa6c4c, вариант B): НАВЫК может дополнительно СУЗИТЬ набор
        # инструментов (tools_allow в skills/*.yaml). Пусто = не ограничивать.
        # Действует ПОВЕРХ allowlist — пересечение (набор не расширяется никогда).
        # 0.9.17 P8-бэк: навык может прийти ИЗ ОЧЕРЕДИ ЗАДАЧ (task_queue.skill) —
        # проброс task.skill -> cfg.skill ДО сужения tools_allow и ДО _system_prompt
        # (там cfg.skill уже читается, 0.9.3). Нет таблицы/колонки -> навыка нет.
        try:
            if not str(getattr(cfg, "skill", "") or "").strip() and task_id is not None:
                _sk_row = store.query_one("SELECT skill FROM task_queue WHERE id=?",
                                          (str(task_id),))
                if _sk_row and str(_sk_row).strip():
                    cfg.skill = str(_sk_row).strip()
        except Exception:  # noqa: BLE001
            pass
        _skill = str(getattr(cfg, "skill", "") or "").strip()
        if _skill:
            try:
                from . import skills as _skills
                meta, _err = _skills.load_skill(_skill)
                # 0.9.17 P6-бэк: навык = КАТАЛОГ (skills/<name>/SKILL.md) или
                # legacy yaml; meta несёт prompt + dir (каталог навыка) + path.
                self._skill_meta = meta or {}
                tow = [t for t in ((meta or {}).get("tools_allow") or []) if t]
                if tow:
                    tow_set = set(tow)
                    self.schemas = [s for s in self.schemas
                                    if s.get("function", {}).get("name") in tow_set]
                    self.callables = {k: v for k, v in self.callables.items()
                                      if k in tow_set}
            except Exception:  # noqa: BLE001
                pass
        self._t_start = time.monotonic()
        # 0.9.3 (47aa6c4c, Q-A): регистрация живого цикла (слабая ссылка)
        try:
            _LIVE_LOOPS.add(self)
        except Exception:  # noqa: BLE001
            pass

    # ---------- 0.9.17 P3: имя агента для колонок agent ----------
    def _agent_name(self) -> str:
        """Имя агента для messages.agent / tool_events.agent.

        Источник — РЕАЛЬНЫЙ контекст цикла: role_name (диспетчер, 0.9.14 п.5),
        иначе cfg.role (agent|worker|coordinator|reviewer), иначе 'agent'.
        """
        rn = str(getattr(self, "role_name", "") or "").strip()
        if rn:
            return rn
        rl = str(getattr(self.cfg, "role", "") or "").strip()
        return rl or "agent"

    # ---------- события ----------
    def _emit(self, etype: str, **payload) -> None:
        if self.task_id is not None:
            payload.setdefault("task_id", self.task_id)
        # 0.9.14 п.5: роль участника в каждом событии (кто это делает)
        if getattr(self, "role_name", None):
            payload.setdefault("role", self.role_name)
        self.events.put({"type": etype, **payload})

    def _check_stop(self) -> None:
        if self.stop.is_set():
            raise StopRequested()

    def _sleep_interruptible(self, delay: float) -> None:
        end = time.monotonic() + delay
        while time.monotonic() < end:
            self._check_stop()
            time.sleep(min(0.2, max(0.0, end - time.monotonic())))

    # ---------- confirm (UI-колбэк + политика, v0.3.4 / 99446aca) ----------
    def _wait_confirm(self, tool_call_id: str, name: str, args: dict,
                      meta: dict | None = None) -> bool:
        if self.confirm_cb is None:
            return False
        try:
            return bool(self.confirm_cb(tool_call_id, name, args, meta))
        except TypeError:
            # колбэк старой версии (3 аргумента) — работать не должен был бы, но
            # пасть из-за расширения сигнатуры хуже, чем не показать кнопку пакета
            return bool(self.confirm_cb(tool_call_id, name, args))

    def _confirm_decide(self, name: str) -> str:
        """'deny' | 'allow' | 'ask' по cfg.confirm_policy (4 уровня из вкладки «Агент»).

        deny_always    — опасные действия отклоняются молча, диалога нет;
        ask            — спрашиваем каждый раз (поведение прежних сборок);
        allow_session  — после первого «разрешить на сессию» этот инструмент в этой
                         сессии больше не спрашиваем;
        allow_always   — автонажатие: не спрашиваем вовсе (в ленте — пометка).
        Отдельное «разрешить всегда» по конкретному инструменту
        (cfg.confirm_policy_tools, пишется в config.json) работает при любой политике,
        кромe deny_always — запрет всегда главнее.
        """
        pol = str(getattr(self.cfg, "confirm_policy", "ask") or "ask").strip().lower()
        if pol == "deny_always":
            self._emit("auto_approved", name=name, level="denied",
                       reason="политика «всегда запрещать»")
            return "deny"
        if pol == "allow_always":
            self._auto_approved(name, "policy", "политика «разрешить всегда»")
            return "allow"
        # v0.4.1 (9686f513, P2-7): РАЗНЫЕ источники автонажатия теперь видны
        # отдельным событием auto_approved с причиной. Раньше всё сливалось в одну
        # строку «thinking», и человек в ленте не видел, ПОЧЕМУ опасное действие
        # прошло без вопроса, — молчаливое автонажатие выглядит как самоуправство.
        granted_always = set(getattr(self.cfg, "confirm_policy_tools", None) or [])
        if name in granted_always:
            self._auto_approved(name, "profile", "в списке «разрешить всегда» (config)")
            return "allow"
        if name in self._policy_granted:
            self._auto_approved(name, "session", "выбрано «разрешить на сессию»")
            return "allow"
        if name in self._batch_tools:
            self._auto_approved(name, "batch", "пакет текущего шага")
            return "allow"
        return "ask"

    def _auto_approved(self, name: str, level: str, reason: str) -> None:
        """Заметное событие: действие прошло БЕЗ вопроса — и почему именно."""
        self._emit("auto_approved", name=name, level=level, reason=reason)

    def reload_mcp(self):
        """0.9.3 (47aa6c4c, Q-A): пересобрать MCP-часть schemas/callables.

        Вызывается по событию mcp_tools_changed (сервер отдал свежий tools/list):
        старые mcp:* записи убираются, новые добавляются; allowlist из
        cfg.tools_allowed соблюдается как при старте. Тихая при любых ошибках.
        """
        try:
            from .mcp import bridge as mcp_bridge
            sch, call = mcp_bridge.tools_pair(None)
        except Exception:  # noqa: BLE001
            return
        _allow = getattr(self.cfg, "tools_allowed", None) or []
        if _allow:
            names_ok = set(_allow)
            sch = [s for s in (sch or [])
                   if ((s or {}).get("function") or {}).get("name") in names_ok]
            call = {k: v for k, v in (call or {}).items() if k in names_ok}
        self.schemas = [s for s in self.schemas
                        if not str(((s or {}).get("function") or {}).get("name") or "")
                        .startswith("mcp:")]
        self.callables = {k: v for k, v in self.callables.items()
                          if not str(k).startswith("mcp:")}
        have = {((s or {}).get("function") or {}).get("name") for s in self.schemas}
        for s in sch or []:
            n = ((s or {}).get("function") or {}).get("name")
            if n and n not in have:
                self.schemas.append(s)
                have.add(n)
        for n, fn in (call or {}).items():
            self.callables.setdefault(n, fn)

    def batch_grant_many(self, names) -> int:
        """P2-7: «разрешить всё в этом шаге» — ровно для текущего набора tool_calls.

        Кандидатов считает сам AgentLoop (_write_names), UI их не придумывает:
        иначе кнопка обещала бы больше, чем разрешает. НЕ политика: в начале
        следующего шага _batch_tools сбрасывается, и тот же инструмент будет
        спрошен снова. Так «одно подтверждение на пачку» не превращается в
        «забудьте про подтверждения».
        """
        # names — список ВЫЗОВОВ (с дублями); право даём по имени, поэтому оно
        # покрывает все вызовы этого имени в текущем шаге.
        uniq, calls = set(), 0
        for nm in (names or []):
            if not nm:
                continue
            calls += 1
            if nm not in self._batch_tools:
                self._batch_tools.add(nm)
                uniq.add(nm)
        if uniq:
            self._emit("confirm_batch_activated", tools=sorted(uniq),
                       count=len(uniq), calls_covered=calls)
        return len(uniq)

    def grant_tool(self, name: str, kind: str) -> None:
        """UI сообщил о решении человека: kind = 'session' | 'always'."""
        if not name or kind not in ("session", "always"):
            return
        self._policy_granted.add(name)
        if kind == "always":
            cur = list(getattr(self.cfg, "confirm_policy_tools", None) or [])
            if name not in cur:
                self.cfg.confirm_policy_tools = cur + [name]

    # ---------- системный промт и проверка качества (v0.5.2 s5, GO Q1) ----------
    def _kg_prompts(self):
        """kg_prompts из v05_dev: в dev-дереве он соседствует с hive_agent/,
        в frozen onefile — внутри sys._MEIPASS/v05_dev (datas), в portable —
        рядом с exe. PyInstaller НЕ видит импорт внутри try (нет в графе),
        поэтому каталог добавляем в sys.path сами (тот же порядок кандидатов,
        что у store._v2_schema_dirs) + hiddenimports в spec. Нет модуля ->
        None -> прежний SYSTEM_PROMPT (сборка не меняет поведение молча)."""
        try:
            import kg_prompts
            return kg_prompts
        except Exception:  # noqa: BLE001
            pass
        import os as _os
        import sys as _sys
        here = _os.path.dirname(_os.path.abspath(__file__))
        cands = [_os.path.join(_os.path.dirname(here), "v05_dev")]
        _mp = getattr(_sys, "_MEIPASS", "") or ""
        if _mp:
            cands.insert(0, _os.path.join(_mp, "v05_dev"))
        if getattr(_sys, "frozen", False):
            try:
                cands.insert(0, _os.path.join(
                    _os.path.dirname(_os.path.abspath(_sys.executable)), "v05_dev"))
            except Exception:  # noqa: BLE001
                pass
        for d in cands:
            if _os.path.isfile(_os.path.join(d, "kg_prompts.py")) and d not in _sys.path:
                _sys.path.insert(0, d)
                try:
                    import kg_prompts
                    return kg_prompts
                except Exception:  # noqa: BLE001
                    _sys.path.remove(d)
        return None

    def _system_prompt(self) -> str:
        """Системный промт = YAML режим×роль (v05_dev/prompts/*.yaml). YAML нет ->
        встроенный SYSTEM_PROMPT (поведение сборок до s5, молчаливый пустой промт
        запрещён). Событие system_prompt видно в ленте: человек видит, КАКОЙ
        промт реально загрузился (урок s2: «вкладка есть, но не подключена»)."""
        kp = self._kg_prompts()
        if kp is None:
            return SYSTEM_PROMPT
        try:
            doc = kp.resolve(getattr(self.cfg, "mode", "basic"),
                             getattr(self.cfg, "role", "agent"))
        except Exception:  # noqa: BLE001
            return SYSTEM_PROMPT
        text = (doc or {}).get("prompt") or ""
        if not text.strip():
            return SYSTEM_PROMPT
        self._emit("system_prompt", id=doc.get("id"), source=doc.get("source"))
        # 0.9.3 (47aa6c4c, вариант B): НАВЫК — надстройка над режимом×ролью.
        # YAML роли остаётся основой; навык ДОБАВЛЯЕТСЯ отдельным блоком после
        # (событие skill:* — человек видит, какой навык реально подгружен).
        # Навык уже прошёл danger-сканер (skills.danger_scan на загрузке).
        skill_name = str(getattr(self.cfg, "skill", "") or "").strip()
        if skill_name:
            try:
                from . import skills as _skills
                meta, err = _skills.load_skill(skill_name)
                if meta and meta.get("prompt"):
                    # 0.9.17 P6-бэк: тело навыка = промпт (meta['prompt']); путь к
                    # КАТАЛОГУ навыка (meta['dir']) добавляется в промпт — агент
                    # знает, где лежат файлы навыка. meta['path'] сохранён (UI).
                    _sk_dir = str(meta.get("dir") or "").strip()
                    text = text + "\n\n# НАВЫК: " + meta["name"] + "\n" + meta["prompt"]
                    if _sk_dir:
                        text = text + ("\n\n# КАТАЛОГ НАВЫКА: " + _sk_dir +
                                       " (файлы навыка: SKILL.md и другие)")
                    self._emit("system_prompt", id="skill:" + meta["name"],
                               source=_sk_dir or meta.get("path", ""))
                elif err:
                    self._emit("system_prompt", id="skill-error:" + skill_name,
                               source=str(err))
            except Exception:  # noqa: BLE001
                pass
        # 0.9.17 P9(в): правило report_to_human добавляется к ЛЮБОМУ промту
        # (YAML режим×роль тоже) — иначе оно терялось бы при загрузке YAML.
        return text + _REPORT_PROMPT_BLOCK

    def _quality_review_enabled(self) -> bool:
        """Вторая модель проверки качества — только mid и только когда слот заполнен
        (GO Q1). В basic/high такого запроса нет: basic — экономия, high — там
        ревьювер входит в состав роя ролью, а не слотом mid."""
        return (bool(getattr(self.cfg, "quality_model", ""))
                and getattr(self.cfg, "mode", "basic") in ("mid", "high"))

    def _quality_review(self, session_id: str, draft: str, task: str):
        """Один запрос ВТОРОЙ модели (без инструментов): OK / FIX:<что исправить>.

        Возврат None = проверка НЕ состоялась (нет транспорта/промта/сбой сети) —
        финальный ответ НЕ роняем: «не проверил» честнее, чем «уронил результат».
        Вердикт реального ответа ревьювера возвращается всегда (ok/text).
        """
        kp = self._kg_prompts()
        model = getattr(self.cfg, "quality_model", "")
        if kp is None or not model or self.api is None:
            return None
        try:
            rev = kp.resolve(getattr(self.cfg, "mode", "basic"), "reviewer")
            if rev.get("source") != "yaml":
                # builtin-текст = промт АГЕНТА; проверять им нельзя (вердикт был бы
                # выдуман). Для mid.reviewer файл обязателен (тест это фиксирует).
                return None
            payload = {"model": model,
                       "messages": [{"role": "system", "content": rev["prompt"]},
                                    {"role": "user",
                                     "content": "Задача:\n" + (task or "")[:2000] +
                                                "\n\nЧерновик финального ответа:\n"
                                                + (draft or "")[:8000]}],
                       "max_tokens": 400, "temperature": 0.0, "stream": False}
            t0 = time.monotonic()
            r = self.api.post("/chat/completions", json=payload,
                              timeout=self.cfg.request_timeout)
            r.raise_for_status()
            data = r.json()
            lat = int((time.monotonic() - t0) * 1000)
            u = data.get("usage") or {}
            # расход ревьювера — в общую копилку и в БД (иначе «бесплатных»
            # токенов в отчётах больше, чем в жизни)
            self.usage_total.add(u, lat)
            try:
                self.store.append_usage(session_id, 0, model, u, lat)
            except Exception:  # noqa: BLE001
                pass
            text = ((data.get("choices") or [{}])[0]
                    .get("message") or {}).get("content") or ""
            ok = not text.strip().upper().startswith("FIX")
            self._emit("quality_review", model=model, ok=ok, text=text.strip()[:400])
            return {"ok": ok, "text": text.strip()[:600]}
        except Exception:  # noqa: BLE001
            self._emit("thinking", text="проверка качества недоступна — продолжаем без неё")
            return None

    # ---------- LLM ----------
    def _chat_with_retry(self, messages: list) -> dict:
        payload = {"model": self.cfg.model, "messages": messages,
                   "tools": self.schemas, "tool_choice": "auto",
                   "max_tokens": self.cfg.max_tokens,
                   "temperature": self.cfg.temperature, "stream": False}
        last_exc = None
        for attempt in range(self.cfg.retry_max + 1):
            self._check_stop()
            t0 = time.monotonic()
            try:
                r = self.api.post("/chat/completions", json=payload,
                                  timeout=self.cfg.request_timeout)
                r.raise_for_status()
                data = r.json()
                data["_latency_ms"] = int((time.monotonic() - t0) * 1000)
                return data
            except Exception as e:
                last_exc = e
                code = getattr(getattr(e, "response", None), "status_code", None)
                if code == 401:
                    break
                if attempt < self.cfg.retry_max:
                    delay = self.cfg.retry_backoff[min(attempt, len(self.cfg.retry_backoff) - 1)]
                    if code in (429, 500, 502, 503, 504):
                        self._emit("thinking", text=f"HTTP {code}, повтор через {delay}с")
                    else:
                        self._emit("thinking", text=f"сеть/timeout, повтор через {delay}с")
                    self._sleep_interruptible(delay)
                    continue
                break
        if getattr(getattr(last_exc, "response", None), "status_code", None) == 401:
            raise ToolError("Неверный API-токен (проверьте config.json)")
        raise ToolError(f"запрос к LLM не выполнен: {last_exc}")

    # ---------- tool_call ----------
    def _write_names(self, tool_calls: list) -> list:
        """Имена write-вызовов этого шага — кандидаты на пакетное подтверждение."""
        try:
            from .tools import http_api_tools as _ext
        except Exception:
            return []
        # ВАЖНО: без дедупликации по имени — список должен отражать ЧИСЛО
        # write-вызовов шага (10 страниц = 10 вызовов confluence_create -> 10
        # элементов). Иначе UI посчитает «+0» и не покажет кнопку пакета именно
        # в том сценарии, ради которого он сделан (найдено тестом P2-7).
        out = []
        for tc in (tool_calls or []):
            fn = tc.get("function", {}) or {}
            nm = fn.get("name", "")
            try:
                ag = json.loads(fn.get("arguments") or "{}")
            except Exception:
                ag = {}
            if not nm:
                continue
            try:
                if nm in self.cfg.confirm_tools or _ext.needs_confirmation(nm, ag):
                    out.append(nm)
            except Exception:
                pass
        return out

    def _handle_tool_call(self, session_id: str, tc: dict, messages: list,
                          step: int, batch_candidates=None) -> None:
        name = tc.get("function", {}).get("name", "")
        raw_args = tc.get("function", {}).get("arguments") or ""
        tc_id = tc.get("id", "")
        try:
            args = json.loads(raw_args) if raw_args else {}
            if not isinstance(args, dict):
                raise ValueError("arguments не объект")
        except (json.JSONDecodeError, ValueError):
            args = {}
            self._emit("tool_call_result", tool_call_id=tc_id, name=name, ok=False,
                       result="невалидный JSON аргументов", latency_ms=0)
            messages.append({"role": "tool", "tool_call_id": tc_id,
                             "content": "ОШИБКА: аргументы не JSON"})
            self.store.append_tool_event(session_id, tc_id, name, {}, ok=False,
                                         result="invalid JSON arguments", latency_ms=0)
            return

        self._emit("tool_call_start", tool_call_id=tc_id, name=name, args=args)
        # 0.9.17 P3: токены LLM-вызова, породившего этот инструмент, + имя агента
        _p3u = getattr(self, "_p3_usage", None) or {}
        event_id = self.store.append_tool_event(
            session_id, tc_id, name, args,
            prompt_tokens=_p3u.get("prompt_tokens"),
            completion_tokens=_p3u.get("completion_tokens"),
            total_tokens=_p3u.get("total_tokens"),
            agent=getattr(self, "_p3_agent", None))

        # ГЕЙТ подтверждения (v0.3.2): статический список + динамическая
        # write-политика инструментов (http_request не-GET, jira_create/transition/
        # comment, zabbix write, itcrm write). Read-операции вопроса не требуют.
        confirmed_by_user = None
        _dyn = False
        try:
            from .tools import http_api_tools as _http_ext
            _dyn = _http_ext.needs_confirmation(name, args)
        except Exception:
            _dyn = False
        # v0.4.4 (646a286d): write-инструменты extra_tools (sqlite_execute,
        # sqlite_import_csv, file_move, file_delete) спрашивают человека, как
        # run_python_script. Чтение (sqlite_query/schema/backup/export) — без вопроса.
        if not _dyn:
            try:
                from .tools import extra_tools as _xt
                _dyn = name in _xt.WRITE_TOOLS
            except Exception:
                _dyn = False
        # 0.9.3 (47aa6c4c, A2 п.4): MCP-инструменты ВСЕГДА через approve-гейт.
        needs_confirm = ((name in self.cfg.confirm_tools) or _dyn
                         or name.startswith("mcp:"))
        already_confirmed = False
        if needs_confirm:
            # 0.9.3 (47aa6c4c, A4): для mcp:* политика НЕ применяется — всегда
            # ручной approve (decision=once, TTL mcp_confirm_timeout_sec -> deny).
            # allow_always / память сессии / «разрешить всё в шаге» на mcp:* не действуют.
            decision = "ask" if name.startswith("mcp:") else self._confirm_decide(name)
            if decision == "deny":
                self._emit("tool_call_result", tool_call_id=tc_id, name=name, ok=False,
                           result="запрещено политикой («всегда запрещать»)", latency_ms=0)
                messages.append({"role": "tool", "tool_call_id": tc_id,
                                 "content": "ОТКЛОНЕНО политикой безопасности (режим «всегда "
                                            "запрещать опасные действия»). Не повторяй; предложи "
                                            "решение без опасного действия."})
                self.store.finish_tool_event(event_id, False, "denied_by_policy", 0)
                return
            if decision == "allow":
                # автонажатие (allow_always / память сессии / «разрешить всегда»)
                already_confirmed = True
                confirmed_by_user = True
            else:
                # meta для UI (P2-7): какие write-вызовы есть в этом шаге — чтобы
                # кнопка «разрешить всё в этом шаге» была честной, а не вслепую.
                cands = list(batch_candidates or [])
                if name not in cands:
                    cands.append(name)
                meta = {"batch_candidates": cands, "step": step}
                # 0.9.3 (47aa6c4c, A2 п.5): для mcp:<server>/<tool> — разбор на
                # server/tool, чтобы approve-блок показал сервер и инструмент.
                _mcp_srv = _mcp_tool = None
                if name.startswith("mcp:") and "/" in name:
                    _mcp_srv, _mcp_tool = name[4:].split("/", 1)
                self._emit("tool_confirm_required", tool_call_id=tc_id, name=name,
                           args=args, meta=meta,
                           server=_mcp_srv, tool=_mcp_tool)
                allow = self._wait_confirm(tc_id, name, args, meta)
                confirmed_by_user = bool(allow)
                if not allow:
                    self._emit("tool_call_result", tool_call_id=tc_id, name=name, ok=False,
                               result="отклонено пользователем", latency_ms=0)
                    messages.append({"role": "tool", "tool_call_id": tc_id,
                                     "content": "ОТКЛОНЕНО пользователем. Не повторяй без причины."})
                    self.store.finish_tool_event(event_id, False, "rejected", 0)
                    return
                already_confirmed = True

        # v0.3.4 (99446aca): уже подтверждённый цикл-гейтом вызов НЕ должен порождать
        # второй вопрос внутри инструмента (раньше два вопроса на один tool_call_id
        # затирали друг друга в UI и поток агента зависал навсегда).
        ctx = {"cfg": self.cfg, "store": self.store, "api": self.api,
               "session_id": session_id, "step": step, "tool_call_id": tc_id,
               # 0.9.17 P9: task_id — чтобы report_to_human писал human_request.task_id
               "task_id": self.task_id,
               "confirm": (lambda tid, nm, a: self._wait_confirm(tid, nm, a))
               if needs_confirm else None,
               "already_confirmed": already_confirmed,
               "needs_confirm": needs_confirm,
               "grant": self.grant_tool,
               # v0.3.7 (4820cd03, Пакет A): канал запроса значения у человека
               "human_prompt": getattr(self.cfg, "human_prompt", None),
               # v0.4.4 (646a286d): канал безопасной ЗАПИСИ кредита (значение пишет
               # харнес, модель его не видит). Нет провайдера -> credential_setup
               # честно отказывается, а не имитирует запись.
               "cred_write": getattr(self.cfg, "cred_write", None),
               "call_tool": (lambda n, a: self.callables.get(n, lambda c, aa: json.dumps(
                   {"ok": False, "error": "инструмент не найден"}))(ctx, a)),
               "stop": self.stop}

        t0 = time.monotonic()
        result = self.callables.get(name, lambda c, a: json.dumps(
            {"ok": False, "error": f"инструмент не найден: {name}"}))(ctx, args)
        latency = int((time.monotonic() - t0) * 1000)
        try:
            ok_flag = json.loads(result).get("ok", False)
        except Exception:
            ok_flag = False

        shown = result if len(result) <= 20000 else result[:20000]
        self._emit("tool_call_result", tool_call_id=tc_id, name=name, ok=ok_flag,
                   result=shown, latency_ms=latency)
        self.store.finish_tool_event(event_id, ok_flag, result, latency)
        # v0.4.4 (646a286d): в БД сессии — полный результат (для показа человеку),
        # а в контекст модели — обрезанный. Иначе 300 шагов × 20k симв. раздувают
        # prompt-токены и стоимость задачи, хотя модель целиком не читает.
        to_ctx = result
        cap = int(getattr(self.cfg, "max_tool_result_chars", 8000) or 0)
        if cap and len(to_ctx) > cap:
            to_ctx = (to_ctx[:cap] + "\n[... обрезано харнесом: полный результат (%d "
                      "симв.) сохранён в сессии; если нужны детали — перечитай "
                      "источник инструментом, а не проси его повторить]" % len(result))
        messages.append({"role": "tool", "tool_call_id": tc_id, "content": to_ctx})

        # v0.5.2 (1f2e9eab s6): запоминаем ТОЛЬКО успешную финализацию: finish_task сам
        # отказал, если артефактов нет (тогда ok_flag=False и мы сюда не попадаем -
        # цикл продолжает работу).
        if name == "finish_task" and ok_flag:
            try:
                self._finalized = json.loads(result)
            except Exception:  # noqa: BLE001
                self._finalized = None

    # ---------- 0.9.16 P9-FIX-4: дренч ответов человека ----------
    def _drain_human_requests(self, session_id: str, messages: list) -> int:
        """0.9.16 P9: ответы из human_request -> в контекст ПЕРЕД LLM-шагом.

        P9 root cause: human_request был write-only (UI пишет, цикл не читает).
        Здесь — доставляем недопущенные ответы (delivered_at IS NULL) по своей
        задаче и ставим delivered_at. Best-effort: нет таблицы/задачи — 0.
        Возвращает сколько ответов подмешано.
        """
        if self.task_id is None or self.store is None:
            return 0
        rows = []
        try:
            rows = self.store.query_all(
                "SELECT id, human_response FROM human_request"
                " WHERE task_id=? AND human_response IS NOT NULL"
                " AND delivered_at IS NULL ORDER BY id", (str(self.task_id),)) or []
        except Exception:  # noqa: BLE001
            return 0
        n = 0
        for r in rows:
            _ans = str(r.get("human_response") or "").strip()
            if not _ans:
                continue
            messages.append({"role": "user", "content":
                             "[ОТВЕТ ЧЕЛОВЕКА (human_request #" + str(r["id"]) + ")]\n" + _ans})
            n += 1
            try:
                self.store.execute(
                    "UPDATE human_request SET delivered_at=datetime('now') WHERE id=?",
                    (r["id"],))
            except Exception:  # noqa: BLE001
                pass
            self._emit("human_answer_delivered", request_id=r["id"], text=_ans[:200])
        return n

    # ---------- основной цикл ----------
    def run(self, task: str, session_id: str) -> None:
        # v0.5.2 (1f2e9eab s6): финализация относится к конкретной задаче, а инстанс
        # цикла и поток переиспользуются - иначе вторая задача «завершилась», ещё не
        # начавшись.
        self._finalized = None
        try:
            self._run_inner(task, session_id)
        except StopRequested:
            self.store.set_session_status(
                session_id, "stopped", stop_reason="user_stop",
                steps_used=self.usage_total.steps,
                duration_ms=int((time.monotonic() - self._t_start) * 1000))
            self._emit("stopped", reason="user")
        except Exception as e:
            traceback.print_exc()
            self.store.set_session_status(
                session_id, "error", stop_reason=str(e)[:500],
                steps_used=self.usage_total.steps,
                duration_ms=int((time.monotonic() - self._t_start) * 1000))
            self._emit("error", message=str(e), where="agent_loop")
        finally:
            self._emit("usage", **self.usage_total.as_dict())

    # ---------- бюджет контекста (v0.4.4, 646a286d) ----------
    def _est_tokens(self, messages: list) -> int:
        """Грубая оценка токенов: ~4 символа на токен + накладные расходы сообщения.

        Точного токенизатора в поставке нет (и не должно быть — либы раздувают exe),
        поэтому недооценка исключена: ceil + 8 токенов на роль/разделители.
        """
        total = 0
        for m in messages:
            if not isinstance(m, dict):
                continue
            c = m.get("content")
            n = len(c) if isinstance(c, str) else len(json.dumps(c, ensure_ascii=False, default=str)) if c else 0
            for tc in (m.get("tool_calls") or []):
                fn = (tc or {}).get("function") or {}
                n += len(str(fn.get("name") or "")) + len(str(fn.get("arguments") or ""))
            total += (n + 3) // 4 + 8
        return total

    def _cycle_restart_needed(self, messages: list):
        """0.9.7 G4: пора ли перезапустить longlive-цикл с чистым контекстом.

        Возвращает причину ('percent:..'/'tokens:..') или None. Пороги из настроек:
        cycle_restart_percent (% окна max_context_tokens) и cycle_restart_tokens
        (суммарные токены сессии: UsageAccumulator.total). 0 = порог выключен.
        """
        cfg = self.cfg
        pct = int(getattr(cfg, "cycle_restart_percent", 0) or 0)
        budget = int(getattr(cfg, "max_context_tokens", 0) or 0)
        if 1 <= pct <= 99 and budget > 0:
            limit = budget * pct // 100
            if self._est_tokens(messages) >= limit:
                return "percent:%d%%>=%d" % (pct, limit)
        toks = int(getattr(cfg, "cycle_restart_tokens", 0) or 0)
        if toks > 0:
            used = int(getattr(self.usage_total, "total", 0) or 0)
            if used >= toks:
                return "tokens:%d>=%d" % (used, toks)
        return None

    def _fit_context(self, messages: list, step: int) -> int:
        """Сжать историю, если она вылезла за max_context_tokens.

        Порядок (агрессивность растёт постепенно, ничего не теряем зря):
          1) старые tool-результаты (кроме последних keep_tail) заменяем заглушкой —
             модель их уже прочитала и использовала, повторная выдача не нужна;
          2) если всё ещё перебор — удаляем самые старые пары сообщений целиком
             (system-сообщения и ПЕРВОЕ пользовательское сообщение о подряде
             не трогаем никогда — иначе агент забывает, зачем он работает).
        Возвращает сколько токенов сэкономили (0 = ничего не делали).
        """
        budget = int(getattr(self.cfg, "max_context_tokens", 0) or 0)
        if budget <= 0:
            return 0
        est = self._est_tokens(messages)
        if est <= budget:
            return 0
        before = est
        keep_tail = max(6, int(getattr(self.cfg, "context_keep_tail", 12) or 12))
        first_user = None
        for i, m in enumerate(messages):
            if isinstance(m, dict) and m.get("role") == "user":
                first_user = i
                break
        # шаг 1: режем старые tool-результаты
        idx = 0
        limit = len(messages) - keep_tail
        while idx < limit and self._est_tokens(messages) > budget:
            m = messages[idx]
            if isinstance(m, dict) and m.get("role") == "tool":
                old = m.get("content")
                if isinstance(old, str) and len(old) > 120:
                    m["content"] = ("[результат вызова %s сжат харнесом: было %d симв. "
                                    "(экономия контекста задачи); полные данные — в "
                                    "истории сессии, перечитай источник инструментом]"
                                    % (m.get("tool_call_id", "?"), len(old)))
            idx += 1
        # шаг 2: удаляем старые блоки (кроме system и ПЕРВОГО user).
        # Важно: assistant с tool_calls и его tool-ответы удаляются СВЯЗКОЙ —
        # одинокий tool-роль без предыдущего assistant(tool_calls) API отвергает
        # («messages with role 'tool' must be a response to a preceding message
        # with 'tool_calls'»), и задача упала бы вместо работы.
        while self._est_tokens(messages) > budget:
            victim = None
            for i, m in enumerate(messages):
                if not isinstance(m, dict):
                    continue
                if m.get("role") == "system" or i == first_user:
                    continue
                if len(messages) - i <= keep_tail:
                    break
                victim = i
                break
            if victim is None:
                break                      # дальше резать нечего — оставляем как есть
            grp = [victim]
            vm = messages[victim]
            if vm.get("role") == "assistant" and vm.get("tool_calls"):
                ids = {t.get("id") for t in vm["tool_calls"] if isinstance(t, dict)}
                for j in range(victim + 1, len(messages)):
                    mj = messages[j]
                    if isinstance(mj, dict) and mj.get("role") == "tool" \
                            and mj.get("tool_call_id") in ids:
                        grp.append(j)
            for idx in reversed(grp):
                del messages[idx]
            if first_user is not None and first_user > victim:
                first_user -= len(grp)
        after = self._est_tokens(messages)
        saved = max(0, before - after)
        self._emit("context_trim", step=step, before_tokens=before,
                   after_tokens=after, saved_tokens=saved, budget=budget,
                   messages=len(messages))
        return saved

    def _run_inner(self, task: str, session_id: str) -> None:
        # v0.5.2 (s5): промт по режиму×роли (YAML), не один хардкод на все сборки.
        self._system_prompt_id = None
        # 0.9.14 п.7: задача с пустым названием — агент сам его заполняет
        # (первая строка prompt, без LLM-вызова). Обновляем task_queue на месте.
        if self.task_id is not None and self.store is not None:
            try:
                from .store import now_iso as _now_iso_7
                _qrow = self.store.query_one(
                    "SELECT title FROM task_queue WHERE id=?", (str(self.task_id),))
                if _qrow is not None and not str(_qrow["title"] or "").strip():
                    _autot = str(task or "").strip().split("\n")[0][:60]
                    if _autot:
                        self.store.execute(
                            "UPDATE task_queue SET title=?, updated_at=? WHERE id=?",
                            (_autot, _now_iso_7(), str(self.task_id)))
                        self._emit("task_renamed", title=_autot,
                                   reason="автоген при старте (0.9.14 п.7)")
            except Exception:  # noqa: BLE001
                pass  # нет таблицы/поля — задача продолжает работу
        # поток переиспользуется: счётчик проверок обязан умирать вместе с задачей
        # (урок s6 с self._finalized: без сброса вторая задача «проверена» до старта)
        self._quality_passes = 0
        self._task_text = task
        # 0.9.14 п.11 (HR 2ad4c479): каталоги инструментов агента — как у основных
        # агентов: <workdir>/workspace/tools/<task_id>/ (одноразовые скрипты) и
        # <workdir>/tools/ (проверенные, на переиспользование). idempotent.
        try:
            import os as _os11
            for _wd in (getattr(self.cfg, "workdirs", None) or []):
                _wd = str(_wd).strip()
                if not _wd:
                    continue
                _tid = str(self.task_id) if self.task_id is not None else "no_task"
                _os11.makedirs(_os11.path.join(_wd, "workspace", "tools", _tid),
                               exist_ok=True)
                _os11.makedirs(_os11.path.join(_wd, "tools"), exist_ok=True)
        except Exception:  # noqa: BLE001
            pass  # каталоги — сервис, их отсутствие не блокирует задачу
        messages = [{"role": "system", "content": self._system_prompt()}]
        messages += self.store.load_messages(session_id)
        messages.append({"role": "user", "content": task})
        self.store.append_message(session_id, "user", task, step=0)
        # 0.9.14 п.2 (HR 2ad4c479): курсор дренча — id последнего user-сообщения,
        # известного движку. Новые сообщения человека (Queue.inject, step=999)
        # с id больше курсора подмешиваются в контекст на каждом шаге цикла.
        self._last_msg_id = self.store.query_one(
            "SELECT MAX(id) FROM messages WHERE session_id=?", (session_id,)) or 0

        # RAG-контекст (опционально)
        if self.cfg.rag_enabled:
            try:
                rag_res = json.loads(self.callables["rag_search"](
                    {"cfg": self.cfg, "store": self.store, "api": self.api,
                     "session_id": session_id, "step": 0, "tool_call_id": "",
                     "confirm": None, "stop": self.stop},
                    {"query": task, "top_k": self.cfg.rag_top_k}))
                if rag_res.get("ok") and rag_res.get("results"):
                    ctx_text = "\n\n".join(
                        f"[{h.get('heading') or h['source_file']}] {h['text']}"
                        for h in rag_res["results"])
                    messages.insert(1, {"role": "system",
                                        "content": "Контекст из базы знаний:\n" + ctx_text})
            except Exception:
                pass  # RAG недоступен — не блокируем задачу

        # 0.9.17 P5 (БАГ, критично): лимиты работали при limits_enabled=false.
        # ROOT-CAUSE: range(1, self.cfg.max_steps + 1) — всегда 20 (дефолт
        # AgentConfig.max_steps=20, config.py:46) даже когда лимиты выключены
        # (LIVE: сессия f2623bb1, steps_used=20, stop_reason='max_steps').
        # FIX: при выключенных лимитах действует только предохранитель
        # _UNLIMITED_STEPS (не «лимит из настроек»). s4-бюджет и usage не тронуты.
        eff_max_steps = (self.cfg.max_steps
                         if getattr(self.cfg, "limits_enabled", False)
                         else _UNLIMITED_STEPS)
        for step in range(1, eff_max_steps + 1):
            self._check_stop()
            self._emit("thinking", text=f"шаг {step}/{eff_max_steps}: запрос к модели")

            # v0.4.4 (646a286d): бюджет контекста задачи. До этой правки ограничения
            # не было вообще: история росла линейно и на длинной задаче упиралась в
            # окно модели (400/413 от API вместо результата).
            # 0.9.14 п.2 (HR 2ad4c479): дренч «дополнений от человека» (task_inject).
            # Queue.inject пишет user-сообщения (step=999) в ту же сессию, пока
            # задача работает; здесь они подмешиваются в контекст до запроса к
            # модели. Идемпотентно по курсору self._last_msg_id; best-effort:
            # сбой БД не роняет цикл задачи.
            try:
                _inj = self.store.query_all(
                    "SELECT id, content FROM messages WHERE session_id=? "
                    "AND id>? AND role='user' ORDER BY id",
                    (session_id, int(getattr(self, "_last_msg_id", 0) or 0)))
                for _im in _inj:
                    _iid = int(_im["id"])
                    _itxt = str(_im.get("content") or "").strip()
                    if not _itxt:
                        self._last_msg_id = _iid
                        continue
                    _wrapped = ("[ДОПОЛНЕНИЕ ОТ ЧЕЛОВЕКА (id=%d, получено во время работы) — "
                                "учти его в дальнейших шагах]:\n%s") % (_iid, _itxt)
                    messages.append({"role": "user", "content": _wrapped})
                    self._last_msg_id = _iid
                    self._emit("task_injected", msg_id=_iid, text=_itxt[:200])
            except Exception:  # noqa: BLE001
                pass

            # 0.9.16 P9-FIX-4: ответы человека из human_request — ПЕРЕД LLM-шагом
            # (root cause P9: human_request был write-only; цикл их не видел).
            try:
                self._drain_human_requests(session_id, messages)
            except Exception:  # noqa: BLE001
                pass

            self._fit_context(messages, step)

            # 0.9.7 (key_alfa, G4): порог рестарта longlive-цикла — ПОТРЕБИТЕЛЬ
            # настроек «Цикл longlive» (cycle_restart_percent / cycle_restart_tokens).
            # Раньше значения сохранялись в config.json и никем не читались.
            _rs = self._cycle_restart_needed(messages)
            if _rs:
                self.store.set_session_status(
                    session_id, "stopped", stop_reason="cycle_restart",
                    steps_used=step,
                    duration_ms=int((time.monotonic() - self._t_start) * 1000))
                self._emit("cycle_restart", reason=_rs, step=step,
                           est_tokens=self._est_tokens(messages))
                return

            resp = self._chat_with_retry(messages)
            choice = resp["choices"][0]
            msg = choice.get("message") or {}
            finish = choice.get("finish_reason")

            u = resp.get("usage") or {}
            self.usage_total.add(u, resp["_latency_ms"])
            self.store.append_usage(session_id, step, self.cfg.model, u,
                                    resp["_latency_ms"])
            self._emit("usage", **self.usage_total.as_dict())
            # 0.9.17 P3: токены ЭТОГО LLM-вызова + имя агента — в assistant-строку
            # messages и в tool_events (таблица usage НЕ меняется). Значения кладём
            # в self, чтобы _handle_tool_call записал их в tool_events этого шага.
            _p3_prompt = int(u.get("prompt_tokens", 0) or 0)
            _p3_completion = int(u.get("completion_tokens", 0) or 0)
            _p3_total = int(u.get("total_tokens", 0) or 0)
            self._p3_usage = {"prompt_tokens": _p3_prompt,
                              "completion_tokens": _p3_completion,
                              "total_tokens": _p3_total}
            self._p3_agent = self._agent_name()

            # v0.5.0 S4 (199251a8): учёт бюджета задачи. Точка GAP-карты 2C —
            # usage шага уже в БД, счётчик сессии обновлён; проверка не
            # «съедает» оплаченный шаг. budget=None (бюджет выключен) => pass.
            # account_step degrade-safe: БД-сбой НЕ роняет цикл.
            if self.budget is not None:
                bud = self.budget.account_step(
                    session_id, step, u, self.cfg.model, resp["_latency_ms"])
                self._emit("budget", **{
                    "task_id": self.task_id,
                    "cost_rub": bud.get("cost_total_rub"),
                    "step_cost_rub": bud.get("cost_rub"),
                    "exceeded": bud.get("exceeded", False),
                    "reason": bud.get("reason"),
                })
                if bud.get("exceeded"):
                    # graceful stop: шаг оплачен и учтён, дальше не идём.
                    self.store.set_session_status(
                        session_id, "stopped", stop_reason="budget",
                        steps_used=step,
                        duration_ms=int((time.monotonic() - self._t_start) * 1000))
                    self._emit("budget_stopped", reason=bud.get("reason"))
                    return

            if msg.get("reasoning_content"):
                d = u.get("completion_tokens_details") or u.get("details") or {}
                self._emit("reasoning", text=msg["reasoning_content"],
                           tokens=d.get("reasoning_tokens", 0))

            self.store.append_message(session_id, "assistant", msg.get("content"),
                                      reasoning=msg.get("reasoning_content"),
                                      tool_calls=msg.get("tool_calls"),
                                      model=self.cfg.model, finish_reason=finish,
                                      step=step,
                                      # 0.9.17 P3: токены этого LLM-вызова + агент
                                      prompt_tokens=_p3_prompt,
                                      completion_tokens=_p3_completion,
                                      total_tokens=_p3_total,
                                      agent=self._p3_agent)
            messages.append(msg)

            if finish != "tool_calls" or not msg.get("tool_calls"):
                # v0.5.2 (s5, GO Q1): mid = один агент + ВТОРАЯ модель проверки
                # качества. Проверяем ровно ОДИН финальный черновик; FIX -> одно
                # возвращение агенту на исправление (не вечный спор). Ревьювер
                # ничего не трогает руками: у его запроса нет tools.
                if (self._quality_review_enabled()
                        and getattr(self, "_quality_passes", 0) < 1):
                    self._quality_passes += 1
                    verdict = self._quality_review(session_id,
                                                   msg.get("content") or "",
                                                   getattr(self, "_task_text", ""))
                    if verdict is not None and not verdict["ok"]:
                        messages.append({"role": "system",
                                         "content": "Проверка качества (вторая модель) — "
                                                    "исправь и ответь заново:\n"
                                                    + verdict["text"]})
                        continue
                self.store.set_session_status(
                    session_id, "done", stop_reason="done", steps_used=step,
                    duration_ms=int((time.monotonic() - self._t_start) * 1000))
                self._emit("assistant_message", content=msg.get("content") or "",
                           reasoning=msg.get("reasoning_content"))
                self._emit("done", final_text=msg.get("content") or "",
                           steps=step, usage_total=self.usage_total.as_dict())
                return

            # P2-7: пакет живёт ровно в границах одного шага (набора tool_calls из
            # одного ответа модели) — дальше не растягивается.
            self._batch_tools = set()
            write_tools = self._write_names(msg["tool_calls"])
            for tc in msg["tool_calls"]:
                self._check_stop()
                self._handle_tool_call(session_id, tc, messages, step,
                                       batch_candidates=write_tools)

            # v0.5.2 (1f2e9eab s6): «сделал -> финализировал -> цикл закончился».
            # Без лишнего обращения к модели: артефакты уже проверены харнесом, а
            # спросить модель «ну что?» - это лишний шаг, лишние токены и соблазн
            # передумать. В longlive (по умолчанию) НЕ останавливаемся: поведение
            # прежних версий сохраняется.
            _fin = getattr(self, "_finalized", None)
            if _fin and getattr(self.cfg, "task_mode", "longlive") == "once":
                self.store.set_session_status(
                    session_id, "done", stop_reason="finalized", steps_used=step,
                    duration_ms=int((time.monotonic() - self._t_start) * 1000))
                self._emit("done", final_text=_fin.get("summary") or "",
                           steps=step, usage_total=self.usage_total.as_dict(),
                           finalized=True, artifacts=_fin.get("artifacts") or [])
                return

        self.store.set_session_status(session_id, "done", stop_reason="max_steps",
                                      steps_used=eff_max_steps,
                                      duration_ms=int((time.monotonic() - self._t_start) * 1000))
        self._emit("done", final_text="[лимит шагов исчерпан]",
                   steps=eff_max_steps, usage_total=self.usage_total.as_dict())
