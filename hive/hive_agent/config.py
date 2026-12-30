# -*- coding: utf-8 -*-
"""config.py — загрузка config.json (portable) + AgentConfig.

Секреты (api_token/api_key, пароли, ключи) читаются ТОЛЬКО отсюда и не логируются.
Канон: f4469eda_s2v2_tools.md §0.4, f4469eda_s2v2_final.md §6.3.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

__all__ = ["AgentConfig", "load_config", "mask_secret", "DEFAULT_API_BASE", "CONFIRM_POLICIES"]

DEFAULT_API_BASE = "https://api.aihive.dfcloud.ru/v1"

# v0.3.4 (99446aca): четыре уровня отношения к потенциально опасным действиям.
CONFIRM_POLICIES = ("deny_always", "ask", "allow_session", "allow_always")


def mask_secret(v) -> str:
    if not v:
        return "<нет>"
    s = str(v)
    if s.lower().startswith("sk-"):
        return "sk-****"
    return "****(len=%d)" % len(s)


def load_config(path: str) -> dict:
    """Прочитать config.json. Отсутствие файла -> {} (инструменты вернут «конфиг не задан»).

    0.9.17 P1 (замечание человека №1): после однократной миграции ИСТОЧНИК ПРАВДЫ —
    таблица app_settings (SQLite, hive_agent/settings_store.py). config.json остаётся
    DUMP-ом для отката и НЕ читается. БД нет / app_settings пуст / слой упал ->
    читаем config.json как раньше (нулевая регрессия для longlive, RAG, MCP,
    workers, yaml-skills).
    """
    if not path or not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    try:
        from . import settings_store as _ss
        _eff = _ss.effective_config(path, data)
        if _eff:
            return _eff
    except Exception:  # noqa: BLE001 — слой настроек НЕ должен ломать загрузку конфига
        pass
    return data


@dataclass
class AgentConfig:
    model: str = "qwen3.8-flash-df"
    # v0.4.2 (9686f513): модель ЗРЕНИЯ для подключаемой библиотеки desktop (vision_locate/
    # vision_describe). Берётся из корневой секции config.json; пустое = используем model.
    vision_model: str = ""
    vision_fallbacks: list = field(default_factory=list)
    workdirs: list = field(default_factory=list)
    max_steps: int = 20
    max_tokens: int = 500000  # 0.9.17 P10 (GO человека ff2efdbb): дефолт 0.5M
    # v0.5.2 (1f2e9eab s6, замечание F): логика завершения задачи.
    #   "once"     - успешный finish_task завершает цикл («сделал -> финализировал ->
    #                цикл закончился»); артефакты при этом проверены харнесом.
    #   "longlive" - по умолчанию (обратная совместимость старых config.json): цикл
    #                живёт как раньше, сон решает пустая очередь задач (kg_queue).
    task_mode: str = "longlive"
    # v0.5.2 (1f2e9eab s5, GO человека Q1): режим работы и ВТОРАЯ модель проверки
    # качества. mid = ОДИН агент (основная модель) + quality_model (слот agent_2),
    # которая проверяет финальный черновик. mode/role выбирают и YAML-системный
    # промт (v05_dev/prompts). Старые конфиги без секции modes = basic/agent/"" —
    # прежнее поведение сохраняется железно.
    mode: str = "basic"
    role: str = "agent"
    quality_model: str = ""
    # v0.5.2 (1f2e9eab s4, GO человека Q3): лимиты/бюджет = ДОП. ОПЦИЯ, по
    # умолчанию ВЫКЛЮЧЕНА («на данной версии ПО лимитов и ограничений нет»).
    # Снятый флаг = бюджет задачи не применяется (s4-учёт расхода продолжается:
    # считать != ограничивать). max_steps остаётся техническим предохранителем
    # цикла (не «лимит из настроек») — иначе выключенные лимиты превратились бы
    # в бесконечный цикл.
    limits_enabled: bool = False
    # v0.4.4 (646a286d): бюджет контекста задачи в токенах (оценка ~4 симв/токен).
    # Раньше ограничения не было вовсе: история росла линейно и на длинных задачах
    # упиралась в окно модели (ошибка API вместо результата). 0 = трим выключен.
    max_context_tokens: int = 450000
    # 0.9.7 (key_alfa, G4): порог рестарта longlive-цикла — процент окна контекста
    # (1..99; 0 = выкл) и доп. порог по токенам (0 = выкл). Пишутся экраном
    # «Цикл longlive» (kg_settings.set_limits); ранее НИКЕМ не читались.
    cycle_restart_percent: int = 80
    # сколько последних сообщений не подвергать сжатию
    context_keep_tail: int = 12
    cycle_restart_tokens: int = 0
    # потолок длины tool-результата, попадающего в контекст модели (0 = без потолка,
    # как было до 0.4.4). В БД сессии по-прежнему лежит полная версия.
    max_tool_result_chars: int = 8000
    temperature: float = 0.2
    request_timeout: int = 120
    retry_max: int = 3
    retry_backoff: tuple = (1, 2, 4)
    confirm_tools: set = field(default_factory=lambda: {"run_python_script"})
    # v0.3.4 (99446aca): срок ожидания ответа на «разрешить инструмент» (0 = ждать
    # бессрочно) и политика опасных действий (см. CONFIRM_POLICIES). Starые config.json
    # без этих ключей = 120 секунд + «всегда спрашивать» (прежнее поведение).
    confirm_timeout_sec: int = 120
    confirm_policy: str = "ask"
    # инструменты, которым человек сказал «разрешить всегда» (agent.confirm_policy_tools)
    confirm_policy_tools: list = field(default_factory=list)
    # v0.4.4 (646a286d): разрешить агенту sqlite-доступ к ЕГО СОБСТВЕННОЙ базе
    # (hive.db рядом с exe) — нужно для само-диагностики и починки памяти.
    # Выключается человеком: agent.sqlite_self_access=false. Чтение config.json
    # по-прежнему невозможно (PathGuard), пароли агент не видит.
    sqlite_self_access: bool = True
    sqlite_allow: list = field(default_factory=list)
    rag_enabled: bool = True
    rag_top_k: int = 5
    rerank_enabled: bool = False
    #0.7.1(HR85a31beb N6): выбор моделей/сервера RAG клиентом (опция).
    # Пусто = не переопределять (агент берёт model/dim из store.rag_settings(),
    # rerank = bge-reranker-df, сервер = cfg.api_base).
    rag_model: str = ""
    rerank_model: str = ""
    rag_api_base: str = ""
    api_base: str = DEFAULT_API_BASE
    api_token: str = ""
    # опциональные секции (не секреты в коде; берутся из config.json)
    postgres: dict = field(default_factory=dict)
    db_api: dict = field(default_factory=dict)
    db_api_url: str = ""
    ssh: dict = field(default_factory=dict)
    ssh_home: dict = field(default_factory=dict)
    # v0.3.2 (f89fbdcb): интеграции REST (Jira/Zabbix/ITCRM) + политика http.
    # Секции НЕ содержат секретов в коде — только то, что положил человек в config.json.
    http: dict = field(default_factory=dict)
    jira: dict = field(default_factory=dict)
    zabbix: dict = field(default_factory=dict)
    itcrm: dict = field(default_factory=dict)
    # v0.4.1 (9686f513, P0-3): Confluence (техдоки). base_url + token | username+password
    confluence: dict = field(default_factory=dict)
    # 0.9.18 P-INT (HTQ a2b42ef8): произвольные интеграции из app_settings
    # (integrations.<name>.*). Значения-секреты приходят уже DPAPI-unprotected
    # (settings_store.is_secret_key), в лог/вывод НЕ пишутся.
    integrations: dict = field(default_factory=dict)
    # v0.4.2 (9686f513): подключаемые библиотеки (GO человека 15.12, HR dd699a5e).
    # enabled/dirs/allow_untrusted/trusted_hashes/disabled/only — см. plugins/loader.py
    plugins: dict = field(default_factory=dict)
    # v0.4.2 (9686f513): настройки подключаемой библиотеки browser (CDP).
    browser: dict = field(default_factory=dict)
    # v0.3.3 (81679b76): переменные среды из UI («указание переменных сред для
    # жиры/заббикса в интерфейсе»). Значения = секреты: в лог/вывод не пишутся.
    env: dict = field(default_factory=dict)
    agent: dict = field(default_factory=dict)
    log_dir: str = "logs"
    db_path: str = "hive.db"
    # 0.9.1 (P1): суб-БД для саб-агентов (пусто = <db_path stem>_sub.db).
    sub_db_path: str = ""
    # 0.9.6 (d7152571 P0-H2 ['3DB-096']): БД доп-агентов (доп-рой extra_team).
    # Пусто = <db_path stem>_extra.db. Три БД: main + workers(sub) + extra.
    extra_db_path: str = ""
    # v0.3.0 (f89fbdcb): allowlist инструментов для UI-выключателя.
    # Пусто = все инструменты реестра (обратная совместимость).
    tools_allowed: list = field(default_factory=list)
    # 0.9.3 (47aa6c4c, вариант B): активный НАВЫК (skills/*.yaml) — промпт-блок
    # поверх режима×роли + опциональный tools_allow (сужение набора). Пусто = нет.
    skill: str = ""
    # v0.9.3 (47aa6c4c): MCP-серверы (секция mcp config.json).
    # Дублирует svc.cfg['mcp'] для-loop-кода; пустая секция = MCP выключен.
    mcp: dict = field(default_factory=dict)


    @property
    def api_key(self) -> str:
        """Alias для api_token (используется rag_tools/db_api_tools/ssh_tools)."""
        return self.api_token

    @api_key.setter
    def api_key(self, value: str):
        self.api_token = value or ""

    @classmethod
    def from_dict(cls, cfg: dict, model: str = None, workdirs: list = None) -> "AgentConfig":
        cfg = cfg or {}
        agent = cfg.get("agent", {}) or {}
        c = cls()
        c.api_base = (cfg.get("api_base") or cfg.get("api_url")
                          or DEFAULT_API_BASE)
        c.vision_model = str(cfg.get("vision_model") or "")
        c.vision_fallbacks = list(cfg.get("vision_fallbacks") or [])
        # api_token может быть в корневой секции или в aihive
        aihive = cfg.get("aihive", {}) or {}
        c.api_token = (cfg.get("api_token") or cfg.get("token")
                       or aihive.get("api_key") or aihive.get("api_token") or "")
        c.postgres = cfg.get("postgres", {}) or {}
        c.db_api = cfg.get("db_api", {}) or {}
        # db_api_url: корневая секция или db_api.url
        c.db_api_url = (cfg.get("db_api_url") or c.db_api.get("url") or "")
        c.ssh = cfg.get("ssh", {}) or {}
        c.ssh_home = cfg.get("ssh_home", {}) or {}
        c.http = cfg.get("http", {}) or {}
        # 0.9.14 п.В compat: 0.9.13 и старше НЕ знали allow_all_hosts и имели
        # семантику «пустой allowed_hosts = разрешено всё». 0.9.14 — fail-closed
        # (пусто = только хосты интеграций). Чтобы старые конфиги НЕ потеряли
        # доступ «на лету», при отсутствии ЯВНОГО флага ставим True (поведение
        # как было). Новые конфиги (config.example.json) несут false.
        if isinstance(c.http, dict) and "allow_all_hosts" not in c.http:
            c.http = dict(c.http)
            c.http["allow_all_hosts"] = True
        c.jira = cfg.get("jira", {}) or {}
        c.zabbix = cfg.get("zabbix", {}) or {}
        c.itcrm = cfg.get("itcrm", {}) or {}
        c.confluence = cfg.get("confluence", {}) or {}
        # 0.9.18 P-INT: секция произвольных интеграций (app_settings / dump)
        _ints = cfg.get("integrations", {}) or {}
        c.integrations = {str(k): (v if isinstance(v, dict) else {})
                          for k, v in _ints.items()} if isinstance(_ints, dict) else {}
        c.plugins = cfg.get("plugins", {}) or {}
        c.browser = cfg.get("browser", {}) or {}
        # confirm_tools: человек может расширить/сузить список в agent.confirm_tools
        ct = agent.get("confirm_tools")
        if isinstance(ct, list) and ct:
            c.confirm_tools = set(str(x) for x in ct)
        c.agent = agent
        c.log_dir = agent.get("log_dir", "logs")
        db = cfg.get("db")
        c.db_path = db.get("path", "hive.db") if isinstance(db, dict) else "hive.db"
        if isinstance(db, dict):
            c.sub_db_path = str(db.get("sub_path", "") or "")
            # 0.9.6 ['3DB-096']: третья БД — доп-агенты (extra_path, как sub_path)
            c.extra_db_path = str(db.get("extra_path", "") or "")
        c.max_steps = int(agent.get("max_steps", 20))
        c.max_tokens = int(agent.get("max_tokens", 500000))
        # v0.5.2: неизвестное значение = longlive, а не падение конфига
        _tm = str(agent.get("task_mode", "longlive") or "longlive").strip().lower()
        c.task_mode = _tm if _tm in ("once", "longlive") else "longlive"
        # v0.5.2 (s5, GO Q1): режим/роль/вторая модель. Источник — секция modes
        # (её пишет экран «Настройки»: active + slots.<mode>.agent_N). Шкала одна
        # с очередью и настройками: basic|mid|high, «medium» — только алиас.
        # Вторая шкала имён запрещена (урок S7: настройки и очередь разошлись бы).
        _modes = cfg.get("modes") if isinstance(cfg.get("modes"), dict) else {}
        _alias = {"basic": "basic", "mid": "mid", "medium": "mid", "high": "high"}
        _md = str(_modes.get("active") or agent.get("mode") or "basic").strip().lower()
        c.mode = _alias.get(_md, "basic")
        _role = str(agent.get("role") or "agent").strip().lower()
        c.role = _role if _role in ("agent", "worker", "coordinator", "reviewer") else "agent"
        _slots = {}
        _ms = _modes.get("slots")
        if isinstance(_ms, dict) and isinstance(_ms.get(c.mode), dict):
            _slots = _ms[c.mode]
        # quality_model — только у mid (GO Q1: вторая модель ИМЕННО для проверки
        # качества; в high за качество отвечает роль reviewer, а не слот mid).
        c.quality_model = str(_slots.get("agent_2") or "") if c.mode == "mid" else ""
        # v0.4.4 (646a286d): обратная совместимость — старые конфиги = 450k
        try:
            c.max_context_tokens = max(0, int(agent.get("max_context_tokens", 450000)))
            # 0.9.7 G4: потребитель настроек «Цикл longlive»
            try:
                c.cycle_restart_percent = int(agent.get("cycle_restart_percent", 80) or 0)
            except (TypeError, ValueError):
                c.cycle_restart_percent = 80
            if c.cycle_restart_percent and not (1 <= c.cycle_restart_percent <= 99):
                c.cycle_restart_percent = 80
            try:
                c.cycle_restart_tokens = max(0, int(agent.get("cycle_restart_tokens", 0) or 0))
            except (TypeError, ValueError):
                c.cycle_restart_tokens = 0
        except (TypeError, ValueError):
            c.max_context_tokens = 450000
        try:
            c.context_keep_tail = max(4, int(agent.get("context_keep_tail", 12)))
        except (TypeError, ValueError):
            c.context_keep_tail = 12
        try:
            c.max_tool_result_chars = max(0, int(agent.get("max_tool_result_chars", 8000)))
        except (TypeError, ValueError):
            c.max_tool_result_chars = 8000
        c.request_timeout = int(agent.get("request_timeout", 120))
        # v0.3.4 (99446aca): TTL подтверждения + политика «опасных действий».
        try:
            c.confirm_timeout_sec = max(0, int(agent.get("confirm_timeout_sec", 120)))
        except (TypeError, ValueError):
            c.confirm_timeout_sec = 120
        pol = str(agent.get("confirm_policy") or "ask").strip().lower()
        c.confirm_policy = pol if pol in CONFIRM_POLICIES else "ask"
        cpt = agent.get("confirm_policy_tools")
        c.confirm_policy_tools = [str(x) for x in cpt] if isinstance(cpt, list) else []
        c.sqlite_self_access = bool(agent.get("sqlite_self_access", True))
        sa = agent.get("sqlite_allow")
        c.sqlite_allow = [str(x) for x in sa] if isinstance(sa, list) else []
        # s4 (GO Q3): по умолчанию выключено; старые конфиги = выключено тоже
        c.limits_enabled = bool(agent.get("limits_enabled", False))
        c.rag_enabled = bool(agent.get("rag_enabled", True))
        c.rerank_enabled = bool(agent.get("rerank_enabled", False))
        #0.7.1: переопределения моделей/сервера RAG от клиента (опция)
        c.rag_model = str(agent.get("rag_model", "") or "").strip()
        c.rerank_model = str(agent.get("rerank_model", "") or "").strip()
        c.rag_api_base = str(agent.get("rag_api_base", "") or "").strip()
        ta = agent.get("tools_allowed")
        c.tools_allowed = [str(x) for x in ta] if isinstance(ta, list) else []
        # 0.9.3 (47aa6c4c): активный навык (валидация на подключении — в цикле)
        c.skill = str(agent.get("skill", "") or "").strip()
        # v0.9.3 (47aa6c4c): секция mcp (серверы MCP-мостов)
        c.mcp = cfg.get("mcp") or {}
        # v0.3.3 (81679b76): env-переменные. Источник — верхнеуровневая секция
        # "env" (её пишет UI-панель «Интеграции и переменные среды») либо
        # agent.env. Пустые значения пропускаем: пустая строка в UI = «не
        # задано», а не «сделать пусто».
        raw_env = cfg.get("env")
        if not isinstance(raw_env, dict):
            raw_env = agent.get("env")
        if isinstance(raw_env, dict):
            c.env = {str(k): str(v) for k, v in raw_env.items()
                     if v not in (None, "")}
        # 0.9.13 D2 (r286): legacy chat_model из UI «Настройки»
        if not model:
            model = str(cfg.get("model") or cfg.get("chat_model") or "").strip() or None
        if model:
            c.model = model
        if workdirs is not None:
            c.workdirs = list(workdirs)
        # 0.9.13 A (r286): fallback на agent.workdirs из config.json — раньше
        # диспетчер autostart и selfcheck теряли workdirs (сессии wd=[] -> PathGuard
        # блокировал все файловые инструменты = «агент не может выполнить задачу»)
        if not c.workdirs:
            _wd = (cfg.get("agent") or {}).get("workdirs")
            if isinstance(_wd, list):
                c.workdirs = [str(x) for x in _wd if str(x).strip()]
        return c
