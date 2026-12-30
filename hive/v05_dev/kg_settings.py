"""kg_settings.py — бэкэнд экрана «Настройки» для hive 0.5.0 (задача 199251a8, пункт 0 ТЗ).

ТЗ человека: «добавить кнопку настройки, при нажатии открывается экран с отображаемыми
настройками (каталог для работы, разрешённые инструменты, логины и пароли для жиры\\конфлюенса\\
itcrm, также можно указать новый ключ-токен и указать модели, которые могут использоваться
при работе в нескольких режимах)».

Почему отдельным модулем: в 0.4.4 часть этого УЖЕ есть в agent_tab.py (_js_agent_settings_save,
_js_integ_get/_js_integ_save/_js_integ_test, _js_agent_models, _js_agent_tools), но логика
размазана по UI-классу и не тестируется. Здесь — чистая логика без pywebview: её можно покрыть
тестами и подключить к существующим _js_* методами в 2 строки на метод.

Принципы (обязательные):
  1. Секреты НИКОГДА не отдаются наружу целиком: get_all() возвращает маску, запись — только
     непустого нового значения (пустая строка = «не менять»), как mask_secret() в 0.4.4.
  2. Запись конфига — атомарная (tmp + os.replace): полуживой config.json роняет весь агент.
  3. Всё валидируется ДО записи (каталог, URL, модель, level). Ошибка = человекочитаемая строка.
  4. Неизвестные ключи конфига СОХРАНЯЮТСЯ (мы не пересобираем config.json с нуля).
  5. «Изменено, но не сохранено» — отдельный слой overrides: UI может жить в черновике,
     а config.json меняется только по явному «Сохранить» (иначе одна опечатка ломает загрузку).
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time

__version__ = "0.1"

LEVELS = ("basic", "mid", "high")

# v0.5.0 S7 (199251a8; спек bravo c282, раздел «1. Режимы» / решение Q1).
# Канон имён = basic|mid|high: ровно CHECK(level) в schema_v2.sql и LEVELS
# очереди kg_queue.py. «medium» из спека принят АЛИАСОМ к «mid» — вторую
# шкалу плодить нельзя (иначе очередь и настройки разойдутся).
MODE_ALIASES = {"basic": "basic", "mid": "mid", "medium": "mid", "high": "high"}
MODE_DEFAULT = "basic"          # дефолт = экономия (Q1); high — только явным выбором
MODE_MIN_AGENTS = {"basic": 1, "mid": 2, "high": 3}        # обязательные agent_N
MODE_MAX = {                                             # (агенты, воркеры, оркестратор)
    "basic": (1, 2, False),   # 0.9.6 d7152571: человек — базовый ≤2 воркера
    "mid":   (2, 4, False),   # 0.9.6 d7152571: средний ≤4
    "high":  (3, 4, True),    # 0.9.6 d7152571: высокий ≤4 + доп-рой
}

# 0.9.20 (HTQ 19676504): ПЕРЕУПАКОВКА мультиагентности — уровни остаются для
# обратной совместимости, но лимиты теперь считаются от СПИСКА АГЕНТОВ
# (app_settings['agents']), а не от level.
AGENTS_MAX = 5
MIN_AGENTS_CHOICES = (1, 2, 3, 4, 5)      # select «мин. кол-во агентов на задачу»
WORKERS_ENABLED_DEFAULT = False        # гейт воркеров: по умолчанию ВЫКЛ


def max_parallel_from_agents(agents) -> int:
    """0.9.20: max_parallel основных = max(1, min(5, count(agents where enabled))).

    Источник — app_settings['agents'], НЕ level. Пустой/мусорный вход -> 1.
    """
    n = 0
    for a in (agents or []):
        if isinstance(a, dict) and a.get("enabled", True):
            n += 1
    return max(1, min(AGENTS_MAX, n))


def min_agents_norm(v) -> int:
    """0.9.20: min_agents задачи = 1..5 (иначе 1). Никогда не бросает."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 1
    return n if n in MIN_AGENTS_CHOICES else 1
# v0.5.2 (1f2e9eab s5, GO человека 21.12 HR b98c39cf Q1): «средний» = ОДИН агент
# + ДВЕ модели (основная + вторая для ПРОВЕРКИ КАЧЕСТВА), а не два агента.
# Ключи слотов agent_1/agent_2 СОХРАНЕНЫ (старые config.json обязаны читаться),
# но семантика agent_2 в mid — не второй агент, а модель-ревьювер; агентов в
# mid теперь ровно один (MODE_AGENT_COUNT), и UI обязан это показывать подписями.
MODE_AGENT_COUNT = {"basic": 1, "mid": 1, "high": 3}
MODE_SLOT_LABELS = {
    "basic": {"agent_1": "модель агента"},
    "mid": {"agent_1": "агент \u00b7 основная модель",
            "agent_2": "вторая модель \u00b7 проверка качества"},
    "high": {"agent_1": "исполнитель 1", "agent_2": "исполнитель 2",
             "agent_3": "исполнитель 3", "orchestrator": "координатор (обязателен)"},
}
# v0.5.2 (1f2e9eab s4, GO человека Q1 B/C): часть каталога моделей НЕ годится
# агенту (только зрение/только текст+длинные контексты) — UI обязан это показывать,
# иначе человек выберет vision-модель в слот исполнителя и получит тихую деградацию.
MODEL_ROLE_TAGS = {
    # «зрение» в каталоге aihive пишется и как vision, и как -vl- (qwen-vl-max):
    # с одним токеном 'vision' VL-модели оставались бы без метки (поймано тестом).
    "vision": ("vision", "vl-", "_vl", "зрение"),
    "no_agent": ("embed", "rerank", "bge", "whisper", "tts", "stt"),
}
# v0.5.2 (s4, GO Q3): лимиты = ДОП. ОПЦИЯ. Снятая отметка = лимиты не применяются
# (default выключен: «сначала для меня, лимиты позже»). Поля не удаляем — они
# живут в <details> «экспертные» (f00446b) и ждут включения.
LIMITS_ENABLED_KEY = "agent.limits_enabled"
INTEGRATIONS = ("jira", "confluence", "itcrm", "zabbix")   # «жиры\конфлюенс\itcrm» + имеющийся zabbix
# 0.9.18 P-INT (HTQ a2b42ef8): «жиры\конфлюенс\itcrm» + имеющийся zabbix
# LEGACY = прежние 4 секции верхнего уровня: НЕ трогаем (их читают инструменты-
# alias'ы jira_*/zabbix_*/itcrm_*/confluence_* — нулевая регрессия).
# Произвольные интеграции живут в app_settings в секции integrations.<name>.*
# (DPAPI для password/token авто — settings_store.is_secret_key).
LEGACY_INTEGRATIONS = INTEGRATIONS
INTEGRATIONS_PREFIX = "integrations"
_INTEG_NAME_RE = re.compile(r"^[a-z0-9_]{2,32}$")
_URL_RE = re.compile(r"^https?://[^\s]+$", re.I)


def dynamic_integrations(cfg: dict | None = None) -> tuple:
    """Имена интеграций для UI/валидации: 4 legacy + ключи секции integrations.*.

    Порядок: legacy первыми (привычная раскладка экрана), новые — по алфавиту.
    Тихая неудача = только legacy (экран жив, регрессии нет).
    """
    names = list(LEGACY_INTEGRATIONS)
    try:
        sec = (cfg or {}).get(INTEGRATIONS_PREFIX) or {}
        if isinstance(sec, dict):
            for k in sorted(sec.keys()):
                k = str(k)
                if k and k not in names:
                    names.append(k)
    except Exception:  # noqa: BLE001
        pass
    return tuple(names)


def _skills_dir_view(cfg: dict | None = None) -> dict:
    """0.9.18 P-SKILLS-DIR: что UI показывает про каталог навыков.

    configured = что записано в БД (skills.dir);
    effective  = он же, если каталог реально существует;
    is_default = True, когда настройки нет (навыки ищутся по прежним 3 кандидатам,
                 и человек видит временный путь _MEIxxxx — кнопка «Инициализация»).
    """
    out = {"configured": "", "effective": "", "is_default": True}
    try:
        sec = (cfg or {}).get("skills") or {}
        d = str(sec.get("dir") or "").strip() if isinstance(sec, dict) else ""
        out["configured"] = d
        out["is_default"] = not bool(d)
        out["effective"] = d if (d and os.path.isdir(d)) else ""
    except Exception:  # noqa: BLE001
        pass
    return out


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())


def mask(value, keep: int = 4) -> str:
    """'abcd...xy' — как mask_secret() в config.py 0.4.4 (значение не покидает UI)."""
    s = "" if value is None else str(value)
    if not s:
        return ""
    if len(s) <= keep + 2:
        return "*" * len(s)
    return s[:keep] + "…" + s[-2:] + f"(len={len(s)})"


class SettingsError(ValueError):
    """Человекочитаемая ошибка валидации (не трейсбек)."""


# ------------------------------------------------------------------ helpers


def _get_path(obj: dict, dotted: str, default=None):
    cur = obj
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def _set_path(obj: dict, dotted: str, value) -> None:
    parts = dotted.split(".")
    cur = obj
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    if value is None:
        cur.pop(parts[-1], None)
    else:
        cur[parts[-1]] = value


def strip_json_noise(raw: str) -> str:
    """Убирает комментарии // и /* */ и хвостовые запятые, НЕ трогая содержимое строк.

    Наивный re.sub("^\\s*//", ...) ломается на inline-комментариях
    ('"url": "https://x", // note') и сносит `https://` внутри значений — поэтому
    здесь конечный автомат по символам: вне строки комментарии вырезаем, внутри строки
    всё оставляем как есть.
    """
    out = []
    i, n = 0, len(raw)
    in_str = False
    esc = False
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "/":
            while i < n and raw[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    text = "".join(out)
    return re.sub(r",(\s*[}\]])", r"\1", text)


def load_json(path: str) -> dict:
    """Толерантное чтение config.json: BOM + комментарии (в т.ч. inline) + хвостовые запятые.

    ВАЖНО: config.example.json в 0.4.4 НЕ является валидным JSON (json.loads падает:
    line 29 col 243), поэтому строгий json.loads для конфигов пользователя использовать
    нельзя — правка конфика руками (комментарий/запятая) иначе роняет весь агент.
    """
    if not os.path.isfile(path):
        return {}
    raw = open(path, "r", encoding="utf-8-sig").read()
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        pass
    try:
        return json.loads(strip_json_noise(raw))
    except Exception as ex:  # noqa: BLE001
        raise SettingsError(f"config.json не разбирается как JSON: {ex}") from ex


def atomic_write_json(path: str, data: dict) -> None:
    #0.7.1(HR85a31beb N5): пустой путь = осмысленная ошибка вместо
    # FileNotFoundError «.cfg_*.tmp -> ''» (tmp писался в случайный каталог).
    path = str(path or "").strip()
    if not path:
        raise SettingsError("config.json: путь не задан (запуск без --config?)")
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".cfg_", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        if os.path.isfile(path):
            try:
                bak = path + ".bak_" + time.strftime("%Y%m%d_%H%M%S")
                with open(path, "rb") as src, open(bak, "wb") as dst:
                    dst.write(src.read())
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


# ------------------------------------------------------------------ сервис


class SettingsService:
    """Слой настроек: чтение (с масками), валидация, черновик, явное сохранение."""

    SECRET_KEYS = ("token", "password", "api_token", "session_token", "pat", "secret")

    def __init__(self, config_path: str, *, workdirs_root: str | None = None,
                 available_models: list[str] | None = None,
                 core_tools: list[str] | None = None,
                 pending_tools: list[dict] | None = None):
        self.config_path = config_path
        self.workdirs_root = workdirs_root
        # v0.5.3 (HTQ fc3aa491): defended-нормализация (UI мог дать list[dict])
        self.available_models = self._norm_models(available_models)
        self.core_tools = list(core_tools or [])
        self.pending_tools = list(pending_tools or [])
        # ВАЖНО: конструктор НЕ должен падать на битом конфиге. Иначе пользователь,
        # неудачно поправивший config.json руками, не сможет открыть экран настроек,
        # чтобы его починить (в 0.4.4 именно так и ронялась загрузка агента).
        self.broken_error: str = ""
        try:
            self.cfg: dict = load_json(config_path)
        except SettingsError as ex:
            self.cfg = {}
            self.broken_error = str(ex)
        self.overrides: dict = {}     # черновик UI (не записан в файл)

    # ---------- состояние для UI ----------
    def effective(self) -> dict:
        """cfg + overrides (то, что реально применится при старте агента)."""
        merged = json.loads(json.dumps(self.cfg, ensure_ascii=False))
        for k, v in self.overrides.items():
            _set_path(merged, k, v)
        return merged

    def get_view(self) -> dict:
        """Один вызов = весь экран настроек (секреты замаскированы)."""
        cfg = self.effective()
        integ = {}
        # 0.9.18 P-INT: имена динамические (legacy 4 + integrations.<name> из БД).
        # Блок: cfg[name] (legacy) либо cfg["integrations"][name] (произвольная).
        for name in dynamic_integrations(cfg):
            block = _get_path(cfg, name, {}) or {}
            if not block:
                block = _get_path(cfg, "%s.%s" % (INTEGRATIONS_PREFIX, name), {}) or {}
            integ[name] = {
                "url": block.get("url", "") if isinstance(block, dict) else "",
                "user": (block.get("user") or block.get("username") or "") if isinstance(block, dict) else "",
                "password_set": bool(block.get("password") if isinstance(block, dict) else False),
                "token_set": bool(block.get("token") if isinstance(block, dict) else False),
                "password_mask": mask(block.get("password") if isinstance(block, dict) else ""),
                "token_mask": mask(block.get("token") if isinstance(block, dict) else ""),
            }
        models = {
            "available": self.available_models,
            # v0.5.2 (s4, GO Q1 B/C): метки [vision]/[не для агента] — UI слотов
            # режимов обязан показывать то, что вкладка «Агент» показывает уже
            # сейчас; иначе человек ставит vision-модель в слот исполнителя.
            "tags": {m: self.model_tags(m) for m in self.available_models},
            "chat_model": _get_path(cfg, "chat_model", ""),
            "vision_model": _get_path(cfg, "vision_model", ""),
            "gen_model": _get_path(cfg, "gen_model", ""),
            # п.7 ТЗ: модели по режимам работы агента
            "by_level": {
                lv: _get_path(cfg, f"levels.{lv}", {}) or {} for lv in LEVELS
            },
        }
        tools_allowed = _get_path(cfg, "agent.tools_allowed", []) or []
        # 0.9.3 (47aa6c4c): MCP-статусы + активный навык для экрана расширений.
        # Тихие при любых ошибках (нет моста/пакета = прежний экран).
        mcp_servers = []
        skill = ""
        try:
            from hive_agent.mcp import bridge as _mb
            mcp_servers = _mb.servers_view()
        except Exception:  # noqa: BLE001
            mcp_servers = []
        # 0.9.18 P-VIS: видимость подключаемых библиотек (браузер/рабочий стол).
        # Паттерн mcp_servers выше: ЛЮБАЯ ошибка -> пустая секция, экран жив.
        # Порт CDP проверяем коротким connect (0.3 c) — это и есть «подключён».
        plugins_status = {}
        try:
            _bcfg = _get_path(cfg, "browser", {}) or {}
            if not isinstance(_bcfg, dict):
                _bcfg = {}
            try:
                _bport = int(_bcfg.get("attach_port") or 9222)
            except (TypeError, ValueError):
                _bport = 9222
            _bup = False
            try:
                import socket as _sock
                _s = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
                _s.settimeout(0.3)
                _bup = (_s.connect_ex(("127.0.0.1", _bport)) == 0)
                _s.close()
            except Exception:  # noqa: BLE001
                _bup = False
            plugins_status = {
                "browser": {
                    "cdp_running": bool(_bup),
                    "attach_port": _bport,
                    "allow_attach": bool(_bcfg.get("allow_attach", True)),
                    "allow_launch": bool(_bcfg.get("allow_launch", True)),
                    "mode": "attach" if _bup else "",
                },
                "desktop": {
                    # desktop-плагин секции конфига не имеет: доступен на Windows
                    "available": (os.name == "nt"),
                    "vision_model": str(_get_path(cfg, "vision_model", "") or ""),
                },
            }
        except Exception:  # noqa: BLE001
            plugins_status = {}
        try:
            skill = str(_get_path(cfg, "agent.skill", "") or "")
        except Exception:  # noqa: BLE001
            skill = ""
        # 0.9.3: список навыков (с карантинами) — один вызов view для всего экрана
        skills_list = []
        try:
            from hive_agent import skills as _sk
            _hint = None
            try:
                _hint = os.path.dirname(str(self.config_path or "")) or None
            except Exception:  # noqa: BLE001
                _hint = None
            skills_list = _sk.list_skills(_hint)
        except Exception:  # noqa: BLE001
            skills_list = []
        return {
            "version": __version__,
            "config_path": self.config_path,
            "config_broken": self.broken_error,
            "workdirs": _get_path(cfg, "agent.workdirs", []) or [],
            "log_dir": _get_path(cfg, "agent.log_dir", "logs"),
            "sqlite_path": _get_path(cfg, "agent.sqlite_path", ""),
            "sub_db_path": _get_path(cfg, "agent.sub_db_path", ""),
            "token_mask": mask(_get_path(cfg, "token", "")),
            "token_set": bool(_get_path(cfg, "token", "")),
            "api_url": _get_path(cfg, "api_url", ""),
            "profile": _get_path(cfg, "agent.profile", "custom"),
            "tools_allowed": tools_allowed,
            "tools_all": self.core_tools,
            "tools_hidden": sorted(set(self.core_tools) - set(tools_allowed)) if tools_allowed else [],
            # ТЗ: «в интерфейсе будет отображаться информация что инструменты агента доступны,
            # но активированы» (т.е. созданы — но ещё НЕ включены)
            "agent_tools_pending": [
                {"name": t.get("name"), "file": t.get("file"), "sha256_16": (t.get("sha256") or "")[:16],
                 "purpose": t.get("purpose", ""), "status": t.get("status", "pending")}
                for t in self.pending_tools
            ],
            # 0.9.3 (47aa6c4c): экран расширений — MCP-статусы + активный навык
            "mcp_servers": mcp_servers,
            # 0.9.18 P-VIS: браузер/рабочий стол (тихая неудача -> {})
            "plugins_status": plugins_status,
            "skill": skill,
            "skills": skills_list,
            "skill_active": skill,
            # 0.9.18 P-SKILLS-DIR: каталог навыков из БД (пусто = прежний поиск)
            "skills_dir": _skills_dir_view(cfg),
            "integrations": integ,
            "models": models,
            # S7 (199251a8): режим работы + слоты моделей (один combo в UI)
            "modes": self.modes_view(),
            "limits": {
                "max_steps": _get_path(cfg, "agent.max_steps", 20),
                "max_tokens": _get_path(cfg, "agent.max_tokens",
                              _get_path(cfg, "max_tokens", 4096)),
                "max_cost_rub": _get_path(cfg, "agent.max_cost_rub", None),
                "max_minutes": _get_path(cfg, "agent.max_minutes", None),
                "readonly_mode": bool(_get_path(cfg, "agent.readonly_mode", False)),
                # s4 (GO Q3): чекбокс «лимиты работают» (по умолчанию выключен)
                "limits_enabled": self.limits_enabled(),
                # 0.9.4 (SOW HR 1ffb7aa0): порог рестарта longlive-цикла
                "max_context_tokens": _get_path(cfg, "agent.max_context_tokens", 450000),
                "cycle_restart_percent": _get_path(cfg, "agent.cycle_restart_percent", 80),
                "cycle_restart_tokens": _get_path(cfg, "agent.cycle_restart_tokens", 0),
            },
            # 0.9.14 п.6: секция «Интерфейс» (слайдер масштаба шрифта в UI)
            "ui": {
                "font_scale": float(_get_path(cfg, "ui.font_scale", 1.0) or 1.0),
            },
            "dirty": sorted(self.overrides.keys()),
        }

    # ---------- мутации (валидация ДО записи) ----------
    def set_workdirs(self, dirs: list[str], create_missing: bool = False) -> dict:
        cleaned = []
        for d in dirs or []:
            s = str(d or "").strip().strip('"')
            if not s:
                continue
            if not os.path.isabs(s):
                raise SettingsError(f"путь должен быть абсолютным: {s}")
            if not os.path.isdir(s):
                if not create_missing:
                    raise SettingsError(f"каталог не существует: {s}")
                try:
                    os.makedirs(s, exist_ok=True)
                except OSError as ex:
                    raise SettingsError(f"не создать каталог {s}: {ex}") from ex
            cleaned.append(os.path.normpath(s))
        if not cleaned:
            raise SettingsError("нужен хотя бы один каталог для работы")
        self.overrides["agent.workdirs"] = cleaned
        return {"workdirs": cleaned}

    def set_token(self, token: str) -> dict:
        s = (token or "").strip()
        if not s or s == self.cfg.get("token"):
            return {"token_changed": False}
        if len(s) < 8:
            raise SettingsError("токен слишком короткий (<8 симв.) — похоже на обрезанный")
        if " " in s:
            raise SettingsError("токен содержит пробел — скопируйте значение целиком")
        self.overrides["token"] = s
        return {"token_changed": True, "token_mask": mask(s)}

    def set_api_url(self, url: str) -> dict:
        s = (url or "").strip().rstrip("/")
        if not s:
            raise SettingsError("не задан адрес API")
        if not _URL_RE.match(s):
            raise SettingsError(f"адрес API не похож на http(s)://…: {s}")
        if s.startswith("http://") and "localhost" not in s and "127.0.0.1" not in s:
            raise SettingsError("открытый текст http:// для внешнего API запрещён — используйте https://")
        self.overrides["api_url"] = s
        return {"api_url": s}

    def set_model(self, slot: str, model: str, level: str | None = None) -> dict:
        if slot not in ("chat_model", "vision_model", "gen_model"):
            raise SettingsError(f"неизвестный слот модели: {slot}")
        m = (model or "").strip()
        if not m:
            raise SettingsError("модель не выбрана")
        if self.available_models and m not in self.available_models:
            raise SettingsError(f"модель '{m}' нет среди доступных ({len(self.available_models)} шт.)")
        if level:
            if level not in LEVELS:
                raise SettingsError(f"режим должен быть один из {LEVELS}")
            cur = dict(_get_path(self.effective(), f"levels.{level}", {}) or {})
            cur[slot] = m
            self.overrides[f"levels.{level}"] = cur
            return {"level": level, slot: m}
        self.overrides[slot] = m
        return {slot: m}

    def set_level_models(self, level: str, chat_model: str = "", model_b: str = "",
                         workers: int = 1, mode: str = "serial") -> dict:
        """п.7 ТЗ: для режима задаются основная модель, вторая модель и число воркеров."""
        if level not in LEVELS:
            raise SettingsError(f"режим должен быть один из {LEVELS}")
        # 0.9.6 (d7152571): матрица человека — basic ≤2, mid ≤4, high ≤4
        if level == "basic" and (workers or 1) > 2:
            raise SettingsError("в базовом режиме максимум 2 воркера(ов)")
        if level == "mid" and (workers or 1) > 4:
            raise SettingsError("в среднем режиме максимум 4 воркера(ов)")
        if level == "high" and (workers or 1) > 4:
            raise SettingsError("в высоком режиме максимум 4 воркера(ов)")
        if mode not in ("serial", "parallel"):
            raise SettingsError("mode должен быть serial|parallel")
        for label, val in (("основная", chat_model),):
            if val and self.available_models and val not in self.available_models:
                raise SettingsError(f"{label} модель '{val}' нет в списке доступных")
        if model_b and self.available_models and model_b not in self.available_models:
            raise SettingsError(f"вторая модель '{model_b}' нет в списке доступных")
        # 0.9.7.1 R4 (d7152571, HR 0134cbcb): запрет снят — человек: «мне никто
        # не должен мешать ставить одну и ту же модель на разные роли» (одна
        # модель на agent и agent_b/проверку — разрешено, выбор за человеком).
        self.overrides[f"levels.{level}"] = {
            "chat_model": chat_model or _get_path(self.effective(), "chat_model", ""),
            "second_model": model_b,
            "workers": int(workers or 1),
            "mode": mode,
        }
        return {"level": level, **self.overrides[f"levels.{level}"]}

    # ---------- S7 (199251a8): режимы работы и слоты моделей ----------
    def _mode_norm(self, mode) -> str:
        key = str(mode or "").strip().lower()
        if key not in MODE_ALIASES:
            raise SettingsError(f"неизвестный режим '{mode}' (есть: basic|medium|high)")
        return MODE_ALIASES[key]

    @staticmethod
    def _norm_models(raw):
        # v0.5.3 (HTQ fc3aa491): list[str] имён моделей из list[str|dict] (формат /v1/models).
        names = []
        for m in raw or []:
            if isinstance(m, dict):
                n = m.get("id") or m.get("name") or m.get("model") or ""
            else:
                n = m or ""
            n = str(n).strip()
            if n and n not in names:
                names.append(n)
        return names

    def _mode_check_model(self, label: str, val) -> str:
        # v0.5.3: слот мог прийти словарём (config руками/UI) -> .strip() падал;
        # приводим к имени модели.
        if isinstance(val, dict):
            val = val.get("id") or val.get("name") or val.get("model") or ""
        m = str(val or "").strip()
        if self.available_models and m and m not in self.available_models:
            raise SettingsError(
                f"слот {label}: модели '{m}' нет среди доступных "
                f"({len(self.available_models)} шт.)")
        return m

    def mode_plan(self, mode=None) -> dict:
        """Что режим реально значит: модели по слотам, воркеры, оркестратор.

        LLM-транспорт ОДИН на все слоты (решение Q2): api_url+token из этих же
        настроек — здесь только флаг token_set, секрета в плане нет и быть не может.
        """
        cfg = self.effective()
        mode = self._mode_norm(mode) if mode not in (None, "") else self._mode_norm(
            _get_path(cfg, "modes.active", MODE_DEFAULT) or MODE_DEFAULT)
        raw = dict(_get_path(cfg, f"modes.slots.{mode}", {}) or {})
        max_a, max_w, need_orch = MODE_MAX[mode]
        min_a = MODE_MIN_AGENTS[mode]
        agents, seen = [], {}
        for i in range(1, max_a + 1):
            m = self._mode_check_model(f"agent_{i}", raw.get(f"agent_{i}", ""))
            if not m:
                if i <= min_a:
                    raise SettingsError(
                        f"режим {mode}: не заполнен обязательный слот agent_{i}")
                continue
            # 0.9.7.1 R4 (d7152571, HR 0134cbcb): одинаковые модели в слотах
            # agent_N больше НЕ ошибка («одна и та же модель на разные
            # роли» — выбор человека). Дубли СОХРАНЯЕМ в agents: mid-режим
            # берёт quality_model из agents[1] (роль quality-check),
            # при agent_1==agent_2 ревью-модель обязана остаться той же.
            seen[m] = i
            agents.append(m)
        if len(agents) < min_a:
            raise SettingsError(f"режим {mode}: нужно {min_a} модель в слотах, задано {len(agents)}")
        try:
            n_w = int(raw.get("workers") or 0)
        except (TypeError, ValueError):
            raise SettingsError(f"workers должно быть числом, получено {raw.get('workers')!r}") from None
        if n_w < 0:
            raise SettingsError("workers не может быть отрицательным")
        if n_w > max_w:
            raise SettingsError(f"в режиме {mode} максимум {max_w} воркера(ов)")
        base = agents[0]
        # v0.5.2 (s4, GO Q1 «опциональное использование двух воркеров как
        # саб-агентов»): включены ли воркеры вообще. Выключенные НЕ валидируем
        # жёстко и НЕ включаем в параллель — слоты-имена могут остаться от
        # прошлой галочки (UI хранит черновик).
        workers_on = bool(raw.get("workers_on", n_w > 0))
        if not workers_on:
            n_w_eff = 0
            workers = []
        else:
            n_w_eff = n_w
            workers = [self._mode_check_model(f"worker_{i}", raw.get(f"worker_{i}", "") or base)
                       for i in range(1, n_w + 1)]
        orch = self._mode_check_model("orchestrator", raw.get("orchestrator", ""))
        if need_orch and not orch:
            raise SettingsError("режим high: не задан слот orchestrator")
        # v0.5.2 (s5, GO Q1): mid = ОДИН агент + вторая модель проверки качества.
        # agents (исполнители) — одна модель; agent_2 уходит в quality_model.
        quality_model = agents[1] if (mode == "mid" and len(agents) > 1) else ""
        executors = [agents[0]] if mode == "mid" else list(agents)
        roles = {}
        for _i, _m in enumerate(agents):
            roles["agent_%d" % (_i + 1)] = ("quality-check"
                                            if (mode == "mid" and _i == 1) else "executor")
        for _i in range(1, n_w + 1):
            roles["worker_%d" % _i] = "worker"
        if orch:
            roles["orchestrator"] = "coordinator"
        return {
            "mode": mode,
            "agents": executors,
            "agents_count": MODE_AGENT_COUNT[mode],
            "quality_model": quality_model,
            "roles": roles,
            "workers": workers,
            "workers_count": n_w_eff,
            "workers_configured": n_w,   # что человек наслюшал слотами (UI-черновик)
            "workers_enabled": workers_on,
            "orchestrator": orch,
            "parallel": n_w_eff > 1,     # параллельные группы шагов (task_plans.parallel_group)
            "llm_endpoints": 1,           # ОДИН aihive API на все слоты (Q2)
            "api_url": _get_path(cfg, "api_url", ""),
            "token_set": bool(_get_path(cfg, "token", "")),
        }

    def mode_warnings(self, mode=None) -> list:
        """Не блокирующие предупреждения UI (спек S7 п.2: «бюджет не задан»)."""
        cfg = self.effective()
        mode = self._mode_norm(mode) if mode not in (None, "") else self._mode_norm(
            _get_path(cfg, "modes.active", MODE_DEFAULT) or MODE_DEFAULT)
        warn = []
        # v0.5.2 (s4, GO Q3): лимиты — доп. опция и по умолчанию ВЫКЛЮЧЕНЫ.
        # Пилить «бюджет не задан» при выключенных лимитах = врать человеку
        # (предупреждение о том, что он сознательно не включал).
        if self.limits_enabled() and mode != "basic":
            if not _get_path(cfg, "agent.max_cost_rub", None):
                warn.append(f"режим {mode}: бюджет max_cost_rub не задан — "
                            "расход на воркеров не ограничена")
            if not _get_path(cfg, "agent.max_minutes", None):
                warn.append(f"режим {mode}: лимит max_minutes не задан")
        return warn

    def modes_view(self) -> dict:
        """Секция «modes» для экрана настроек (не падает, если слоты пусты)."""
        cfg = self.effective()
        active = _get_path(cfg, "modes.active", MODE_DEFAULT) or MODE_DEFAULT
        # алиас из конфига («medium») показываем канонично («mid») — иначе UI и
        # очередь (CHECK level IN basic|mid|high) начнут жить в двух шкалах
        _a = str(active).strip().lower()
        if _a in MODE_ALIASES:
            active = MODE_ALIASES[_a]
        slots_raw = {m: (_get_path(cfg, f"modes.slots.{m}", {}) or {}) for m in LEVELS}
        configured = any(bool(v) for v in slots_raw.values())
        # активный режим мог быть вписан в config.json руками: экран обязан
        # открыться и объяснить причину, а не упасть с KeyError (урок 0.4.4 про
        # битый config.json — настройки должны открываться, чтобы их починить)
        if str(active).strip().lower() not in MODE_ALIASES:
            return {
                "active": active, "configured": configured, "hint": "",
                "default": MODE_DEFAULT, "aliases": dict(MODE_ALIASES),
                "limits": {m: {"agents_min": MODE_MIN_AGENTS[m], "agents_max": MODE_MAX[m][0],
                               "workers_max": MODE_MAX[m][1],
                               "agents_count": MODE_AGENT_COUNT[m],
                               "slot_labels": dict(MODE_SLOT_LABELS[m]),
                               "orchestrator_required": MODE_MAX[m][2]} for m in LEVELS},
                "slots": slots_raw, "plan": {},
                "plan_error": f"неизвестный режим '{active}' в настройках (есть: basic|medium|high)",
                "warnings": [],
            }
        try:
            plan = self.mode_plan(active)
            plan_err, hint = "", ""
        except SettingsError as ex:
            plan = {}
            if configured:
                plan_err, hint = str(ex), ""
            else:
                # режим ещё НЕ настраивали: это не ошибка, а стартовое состояние
                plan_err = ""
                hint = ("режим не настроен: выберите модели по слотам "
                        f"(для '{active}' нужно минимум {MODE_MIN_AGENTS[active]})")
        try:
            warns = self.mode_warnings(active) if not plan_err else []
        except SettingsError as ex:      # в конфиге руками вписан левый режим:
            warns, plan_err = [], str(ex)  # экран обязан открыться, но показать причину
        return {
            "orchestration": self.orchestration_view(),
            "active": active,
            "configured": configured,
            "hint": hint,
            "default": MODE_DEFAULT,
            "aliases": dict(MODE_ALIASES),
            # 0.9.20 (HTQ 19676504): лимиты мультиагентности — от agents[], не от level.
            "limits": {m: {"agents_min": MODE_MIN_AGENTS[m], "agents_max": MODE_MAX[m][0],
                            "workers_max": MODE_MAX[m][1],
                            "agents_count": MODE_AGENT_COUNT[m],
                            "slot_labels": dict(MODE_SLOT_LABELS[m]),
                            "orchestrator_required": MODE_MAX[m][2],
                            "min_agents_choices": list(MIN_AGENTS_CHOICES),
                            "max_parallel_from_agents": max_parallel_from_agents(
                                _get_path(self.effective(), "agents", [])),
                            "workers_enabled": bool(_get_path(
                                self.effective(), "workers_enabled",
                                WORKERS_ENABLED_DEFAULT))}
                       for m in LEVELS},
            "slots": slots_raw,
            "plan": plan,
            "plan_error": plan_err,
            "warnings": warns,
        }

    def set_modes(self, mode=None, slots: dict | None = None, workers=None) -> dict:
        """Выбор режима (combo) и моделей по слотам. Пустое значение = НЕ менять.

        slots: {"agent_1":..,"agent_2":..,"agent_3":..,"worker_1":..,"orchestrator":..}
        В черновике (overrides); в config.json уходит только по save().
        """
        cfg = self.effective()
        mode = self._mode_norm(mode) if mode not in (None, "") else self._mode_norm(
            _get_path(cfg, "modes.active", MODE_DEFAULT) or MODE_DEFAULT)
        max_a, max_w, _ = MODE_MAX[mode]
        cur = dict(_get_path(cfg, f"modes.slots.{mode}", {}) or {})
        prev_slots = self.overrides.get(f"modes.slots.{mode}")
        prev_active = self.overrides.get("modes.active")
        # s4 (GO Q1): «использовать воркеров» решается ДО валидации имён: флаг и
        # имена приходят одной пачкой. Порядок источников: явный workers_on в
        # slots -> аргумент workers -> workers в slots -> прежний черновик.
        _incoming = slots or {}
        if "workers_on" in _incoming:
            _workers_on_incoming = bool(_incoming.get("workers_on"))
        else:
            _w_hint = workers
            if _w_hint is None:
                _w_hint = _incoming.get("workers", _incoming.get("workers_count"))
            if _w_hint is None:
                _workers_on_incoming = bool(cur.get("workers_on",
                                                    int(cur.get("workers") or 0) > 0))
            else:
                try:
                    _workers_on_incoming = int(_w_hint or 0) > 0
                except (TypeError, ValueError):
                    raise SettingsError(
                        f"workers должно быть числом, получено {_w_hint!r}") from None
        for k, v in (slots or {}).items():
            key = str(k).strip()
            if key.startswith("slot_"):        # алиас из спека bravo (c282)
                key = key[5:]
            if key in ("workers", "workers_count"):
                continue
            if key.startswith("agent_"):
                idx = key.split("_", 1)[1]
                if not idx.isdigit() or not (1 <= int(idx) <= 3):
                    raise SettingsError(f"неизвестный слот: {key}")
                if int(idx) > max_a:
                    raise SettingsError(f"в режиме {mode} максимум {max_a} агент(ов)")
            elif key.startswith("worker_"):
                # s4 (GO Q1): воркеры выключены — слоты worker_* НЕ валидируем и
                # НЕ сохраняем (имя из снятого черновика не должно валить
                # сохранение настроек; включённые валидируются как раньше).
                if not _workers_on_incoming:
                    continue
                idx = key.split("_", 1)[1]
                if not idx.isdigit() or not (1 <= int(idx) <= max_w):
                    raise SettingsError(f"в режиме {mode} максимум {max_w} воркера(ов)")
            elif key == "workers_on":
                # v0.5.2 (s4, GO Q1): чекбокс «использовать воркеров» — флаг, а
                # не модель: валидация имён моделей к нему неприменима.
                cur["workers_on"] = bool(v)
                continue
            elif key != "orchestrator":
                raise SettingsError(f"неизвестный слот: {key}")
            m = self._mode_check_model(key, v)
            if m:
                cur[key] = m
        if workers is None and isinstance(slots, dict):
            for alias in ("workers", "workers_count"):
                if alias in slots:
                    workers = slots[alias]
                    break
        if workers is not None:
            cur["workers"] = int(workers)
        # автозаполнение: обязательный agent_1 берётся из текущей chat_model
        # (честно: берём УЖЕ настроенную модель, а не выдумываем имя)
        # D1-фикс: подставляем chat_model ТОЛЬКО если слот реально пуст
        # (раньше условие `mode not in cur` было истинным всегда и молча затирало
        # выбранный пользователем agent_1 — валидация дублей не работала).
        if not cur.get("agent_1"):
            cur["agent_1"] = _get_path(cfg, "chat_model", "")
        self.overrides[f"modes.slots.{mode}"] = cur
        self.overrides["modes.active"] = mode
        try:
            plan = self.mode_plan(mode)
        except SettingsError:
            # D2-фикс: откат к ПРЕЖНЕМУ черновику, а не «удалить всё» (иначе
            # одна опечатка в workers стирала уже аккуратно собранные слоты).
            if prev_slots is None:
                self.overrides.pop(f"modes.slots.{mode}", None)
            else:
                self.overrides[f"modes.slots.{mode}"] = prev_slots
            if prev_active is None:
                self.overrides.pop("modes.active", None)
            else:
                self.overrides["modes.active"] = prev_active
            raise
        return {"mode": mode, "slots": cur, "plan": plan,
                "warnings": self.mode_warnings(mode)}

    def set_integration(self, name: str, *, url: str | None = None, user: str | None = None,
                        password: str | None = None, token: str | None = None) -> dict:
        # 0.9.18 P-INT: произвольные имена. 4 legacy — как раньше (секция верхнего
        # уровня); новое имя — в секцию integrations.<name> (валидация regex).
        name = str(name or "").strip().lower()
        if name not in LEGACY_INTEGRATIONS and not _INTEG_NAME_RE.match(name):
            raise SettingsError(
                "имя интеграции: только a-z0-9_ длиной 2..32 (получено: %r); "
                "легаси: %s" % (name, ", ".join(LEGACY_INTEGRATIONS)))
        cur = dict(_get_path(self.effective(), name, {}) or {})
        if not cur:
            cur = dict(_get_path(self.effective(),
                                 "%s.%s" % (INTEGRATIONS_PREFIX, name), {}) or {})
        if url is not None:
            u = url.strip()
            if u and not _URL_RE.match(u):
                raise SettingsError(f"{name}: url не похож на http(s)://…: {u}")
            cur["url"] = u
        if user is not None:
            cur["user"] = user.strip()
        # пустая строка = «не менять» (UI показывает маску, а не значение)
        if password:
            cur["password"] = password
        if token:
            cur["token"] = token
        # 0.9.18 P-INT: legacy -> overrides[name]; произвольная -> overrides[
        # "integrations.<name>"] (один ключ без точек внутри -> _set_path не нужен).
        _key = name if name in LEGACY_INTEGRATIONS else "%s.%s" % (INTEGRATIONS_PREFIX, name)
        self.overrides[_key] = cur
        return {"integration": name, "key": _key, "url": cur.get("url", ""),
                "user": cur.get("user", ""),
                "password_set": bool(cur.get("password")), "token_set": bool(cur.get("token"))}

    def remove_integration(self, name: str) -> dict:
        """0.9.18 P-INT: удалить произвольную интеграцию (черновик).

        Legacy-4 НЕ удаляем: их читают инструменты-alias'ы (jira_search,
        zabbix_api, itcrm_request, confluence_*) — удаление сломало бы их.
        Пишем целиком секцию integrations (read-modify-write), снимая точечные
        overrides по этому имени.
        """
        name = str(name or "").strip().lower()
        if name in LEGACY_INTEGRATIONS:
            raise SettingsError(
                "легаси-интеграцию '%s' удалить нельзя (её читают инструменты-alias'ы)" % name)
        if not _INTEG_NAME_RE.match(name):
            raise SettingsError("нет такой интеграции: %r" % (name,))
        eff = self.effective()
        sec = dict(_get_path(eff, INTEGRATIONS_PREFIX, {}) or {})
        key = "%s.%s" % (INTEGRATIONS_PREFIX, name)
        if name not in sec and not _get_path(eff, key, None):
            raise SettingsError("интеграция '%s' не найдена" % name)
        sec.pop(name, None)
        self.overrides[INTEGRATIONS_PREFIX] = sec
        self.overrides.pop(key, None)
        self.overrides.pop(name, None)
        return {"removed": name, "remaining": sorted(sec.keys())}

    # ---------- 0.9.18 P-MCP: MCP-серверы в app_settings ----------
    # app_settings — key-value с dotted-путями, поэтому сервер ложится как
    # mcp.servers.<name>.{name,transport,command,url,args,enabled} (ОБЪЕКТ).
    # McpConfig.from_dict принимает и объект, и массив (см. ханк #8).
    def _mcp_store(self):
        """SettingsStore над app_settings (None, если путь к БД не определить)."""
        try:
            from hive_agent import settings_store as _ss
            dbp = _ss.default_db_path(self.config_path)
            if not dbp:
                return None
            return _ss.SettingsStore(dbp)
        except Exception:  # noqa: BLE001
            return None

    def mcp_add(self, name, transport="stdio", command="", url="", args=None,
                enabled=True) -> dict:
        """0.9.18 P-MCP: добавить/обновить MCP-сервер в app_settings.

        Валидация ДО записи; имя — как SERVER_NAME_RE в hive_agent/mcp/config.py.
        Секретов не пишем (env-секреты MCP запрещены и в самом McpConfig).
        """
        nm = str(name or "").strip().lower()
        if not re.match(r"^[a-z0-9][a-z0-9_-]{0,31}$", nm):
            raise SettingsError("имя MCP-сервера: ^[a-z0-9][a-z0-9_-]{0,31}$ "
                                "(латиница, цифры, _ и -)")
        tr = str(transport or "stdio").strip().lower()
        if tr not in ("stdio", "http"):
            raise SettingsError("transport: только stdio или http")
        cmd = str(command or "").strip()
        u = str(url or "").strip()
        if tr == "stdio" and not cmd:
            raise SettingsError("stdio: нужен command")
        if tr == "http":
            if not u:
                raise SettingsError("http: нужен url")
            if not _URL_RE.match(u):
                raise SettingsError("http: url не похож на http(s)://…")
        al = [str(a) for a in (args or []) if str(a)]
        store = self._mcp_store()
        if store is None:
            raise SettingsError("app_settings недоступна (путь к БД не определён)")
        try:
            base = "mcp.servers." + nm
            flat = {base + ".name": nm, base + ".transport": tr,
                    base + ".command": cmd, base + ".url": u,
                    base + ".args": al, base + ".enabled": bool(enabled)}
            n = store.set_many(flat)
        finally:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass
        out = {"ok": True, "name": nm, "transport": tr, "written": n}
        if tr == "http":
            out["warning"] = ("http-транспорт в 0.9.17 McpConfig не поддержан "
                              "(validate_server_spec требует command) — сервер будет failed")
        return out

    def mcp_remove(self, name) -> dict:
        """0.9.18 P-MCP: удалить MCP-сервер (все ключи mcp.servers.<name>.*)."""
        nm = str(name or "").strip().lower()
        if not nm:
            raise SettingsError("не задано имя MCP-сервера")
        store = self._mcp_store()
        if store is None:
            raise SettingsError("app_settings недоступна (путь к БД не определён)")
        removed = 0
        try:
            pref = "mcp.servers." + nm + "."
            for k in list(store.all_flat().keys()):
                if k.startswith(pref) and store.delete(k):
                    removed += 1
        finally:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass
        if not removed:
            raise SettingsError("MCP-сервер не найден: " + nm)
        return {"ok": True, "name": nm, "removed": removed}

    def set_skills_dir(self, path: str, init_examples: bool = False) -> dict:
        """0.9.18 P-SKILLS-DIR: каталог навыков человека (app_settings skills.dir).

        Пустая строка = сброс (возврат к прежнему порядку skills_dirs).
        init_examples=True -> mkdir + 3 примера (security/doc_writer/postgres_expert)
        ПРЯМО в выбранный каталог (не в <каталог>/skills: skills_dirs кладёт
        skills.dir как ГОТОВЫЙ корень навыков, см. hive_agent/skills.py).
        Запись — черновик overrides (как остальные set_*), config.json/БД трогает
        только явное «Сохранить».
        """
        p = str(path or "").strip().strip('"').rstrip("\\/")
        if not p:
            self.overrides["skills.dir"] = ""
            return {"skills_dir": "", "reset": True, "created": []}
        if not os.path.isdir(p):
            try:
                os.makedirs(p, exist_ok=True)
            except Exception as ex:  # noqa: BLE001
                raise SettingsError("каталог создать недоступно: %s (%s: %s)"
                                    % (p, type(ex).__name__, ex))
        made = []
        if init_examples:
            try:
                from hive_agent import skills as _sk
                for k in ("security", "doc_writer", "postgres_expert"):
                    d = os.path.join(p, k)
                    fp = os.path.join(d, "SKILL.md")
                    try:
                        os.makedirs(d, exist_ok=True)
                        if not os.path.isfile(fp):
                            with open(fp, "w", encoding="utf-8", newline="\n") as f:
                                f.write(_sk._example_md(k))
                        made.append(k)
                    except Exception:  # noqa: BLE001
                        continue
            except Exception:  # noqa: BLE001
                made = []
        self.overrides["skills.dir"] = p
        return {"skills_dir": p, "created": made, "examples": bool(init_examples)}

    def set_tools_allowed(self, tools: list[str]) -> dict:
        if not tools:
            raise SettingsError("нельзя разрешить ноль инструментов — агент станет беспомощным")
        unknown = sorted({t for t in tools if self.core_tools and t not in self.core_tools
                          and t not in [p.get("name") for p in self.pending_tools]})
        if unknown:
            raise SettingsError("нет таких инструментов: " + ", ".join(unknown[:8]))
        self.overrides["agent.tools_allowed"] = sorted(set(tools))
        return {"tools_allowed": len(set(tools))}

    def set_limits_enabled(self, enabled) -> dict:
        """v0.5.2 (s4, GO Q3): лимиты как доп. опция. Выключенные лимиты НЕ
        применяются исполнителем (s4_budget/цикл читают этот флаг), поля остаются
        настроенными на будущее. По умолчанию — выключены (в старом конфиге ключа
        нет -> False), что совпадает с «на данной версии лимитов нет».
        """
        self.overrides[LIMITS_ENABLED_KEY] = bool(enabled)
        return {"limits_enabled": bool(enabled)}

    def limits_enabled(self) -> bool:
        return bool(_get_path(self.effective(), LIMITS_ENABLED_KEY, False))

    def model_tags(self, model_name: str) -> list:
        """Метки модели для UI-слотов: [vision] / [не для агента] (GO Q1 B/C).
        Эвристика по имени — каталога метаданных от aihive API нет; метки
        подсказывают, не запрещают (запрет — задача каталога моделей)."""
        s = str(model_name or "").lower()
        tags = []
        if any(t in s for t in MODEL_ROLE_TAGS["vision"]):
            tags.append("vision")
        if any(t in s for t in MODEL_ROLE_TAGS["no_agent"]):
            tags.append("no_agent")
        return tags

    def set_limits(self, **kw) -> dict:
        lim = dict(_get_path(self.effective(), "agent", {}) or {})
        # 0.9.20 (HTQ 19676504): гейт воркеров. workers_enabled=False (дефолт)
        # -> воркеры выключены, код воркеров НЕ удалён (откат = флаг True).
        if not bool(_get_path(self.effective(), "workers_enabled",
                              WORKERS_ENABLED_DEFAULT)):
            kw.pop("workers", None)
            kw.pop("workers_count", None)
            kw.pop("use_workers", None)
        # 0.9.19 FIX-0 (SPEC §0, P0): max_tokens 200000 -> 1000000.
        # В 0.9.18 правку из PATCH_MANIFEST_0918 НЕ применили -> человек видел
        # «SettingsError: max_tokens вне диапазона 256…200000». Единое значение
        # во ВСЕХ 4 местах (kg_settings/agent_api/index.html/agent_tab) — стык FIX-0.
        # ВНИМАНИЕ: max_context_tokens остаётся 2000000 (не путать с 200000).
        for key, (lo, hi) in {"max_steps": (1, 500), "max_tokens": (256, 1000000),
                                "max_context_tokens": (16384, 2000000)}.items():
            if key in kw and kw[key] is not None:
                try:
                    v = int(kw[key])
                except (TypeError, ValueError):
                    raise SettingsError(f"{key} — целое число") from None
                if not (lo <= v <= hi):
                    raise SettingsError(f"{key} вне диапазона {lo}…{hi}")
                lim[key] = v
        for key in ("max_cost_rub", "max_minutes"):
            if key in kw and kw[key] is not None:
                try:
                    v = float(kw[key])
                except (TypeError, ValueError):
                    raise SettingsError(f"{key} — число") from None
                if v <= 0:
                    raise SettingsError(f"{key} должен быть > 0")
                lim[key] = v
        if "readonly_mode" in kw:
            lim["readonly_mode"] = bool(kw["readonly_mode"])
        # 0.9.4 (SOW HR 1ffb7aa0): порог рестарта longlive-цикла. Основные
        # агенты — longlive (шаги намеренно вне памяти рестарта): вместо
        # «макс. шагов/токенов» агент перезапускает цикл при заданном
        # проценте окна контекста (1–99, пусто = 80) и/или по токенам
        # (>= 0; пусто/0 = порог выключен).
        for key, lo, hi in (("cycle_restart_percent", 1, 99), ("cycle_restart_tokens", 0, 2000000)):
            if key in kw:
                if kw[key] in (None, ""):
                    self.overrides.pop("agent." + key, None)
                    lim.pop(key, None)
                    continue
                try:
                    v = int(kw[key])
                except (TypeError, ValueError):
                    raise SettingsError(f"{key} — целое число") from None
                if not (lo <= v <= hi):
                    raise SettingsError(f"{key} вне диапазона {lo}…{hi}")
                lim[key] = v
        for k in ("max_steps", "max_tokens", "max_context_tokens", "max_cost_rub", "max_minutes", "readonly_mode",
                  "cycle_restart_percent", "cycle_restart_tokens"):
            if k in lim:
                self.overrides["agent." + k] = lim[k]
        return {k: lim.get(k) for k in ("max_steps", "max_tokens", "max_context_tokens", "max_cost_rub",
                                       "max_minutes", "readonly_mode",
                                       "cycle_restart_percent", "cycle_restart_tokens")}

    def set_sqlite_path(self, path: str) -> dict:
        p = (path or "").strip().strip('"')
        if not p:
            raise SettingsError("не задан путь к БД")
        if not os.path.isabs(p):
            raise SettingsError("путь к БД должен быть абсолютным")
        d = os.path.dirname(p)
        if not os.path.isdir(d):
            raise SettingsError(f"каталог БД не существует: {d}")
        if os.path.exists(p) and os.path.getsize(p) > 0:
            try:
                load_json.__doc__  # noqa: B018  (безопастный no-op)
                import sqlite3
                con = sqlite3.connect("file:" + p.replace("?", "%3F") + "?mode=ro", uri=True, timeout=5)
                try:
                    con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
                finally:
                    con.close()
            except Exception as ex:  # noqa: BLE001
                raise SettingsError(f"файл БД не читается как sqlite: {ex}") from ex
        # 0.9.4 ФИКС-B (HR 1ffb7aa0 «задачи не сохраняются»): пишем ДВА ключа —
        # db.path (его читают очередь/доска/db_init: _v05_db_path) и legacy
        # agent.sqlite_path (старые чтения сохраняются).
        np = os.path.normpath(p)
        self.overrides["db.path"] = np
        self.overrides["agent.sqlite_path"] = np
        return {"sqlite_path": np}

    def set_sub_db_path(self, path: str) -> dict:
        """0.9.0 P1: путь суб-БД саб-агентов (пусто = авто <основная>_sub.db).

        Валидация мягче основной: пустое значение = авто (легально), иначе —
        абсолютный путь, каталог существует (или создастся позже db_init).
        """
        p = (path or "").strip().strip('"')
        if not p:
            # сброс на авто == удалить override (0.9.4 ФИКС-B: оба ключа)
            self.overrides.pop("agent.sub_db_path", None)
            self.overrides.pop("db.sub_path", None)
            return {"sub_db_path": ""}
        if not os.path.isabs(p):
            raise SettingsError("путь к суб-БД должен быть абсолютным")
        d = os.path.dirname(p)
        if not os.path.isdir(d):
            raise SettingsError(f"каталог суб-БД не существует: {d}")
        self.overrides["agent.sub_db_path"] = os.path.normpath(p)
        self.overrides["db.sub_path"] = os.path.normpath(p)
        return {"sub_db_path": os.path.normpath(p)}

    # 0.9.14 п.6 (HR 153b2681): секция «Интерфейс» — масштаб шрифта.
    # Фронт (agent.js collectSettingsPayload) шлёт p.ui = {font_scale: 0.5..2.0};
    # раньше apply_payload не знал про "ui" -> значение терялось (слайдер жил
    # только live-в CSS var --fs и сбрасывался при следующем settings_view).
    def set_ui(self, ui: dict) -> dict:
        fs = (ui or {}).get("font_scale")
        if fs is None:
            raise SettingsError("ui: нет font_scale")
        try:
            fs = round(float(fs), 3)
        except (TypeError, ValueError):
            raise SettingsError("ui.font_scale: ожидается число") from None
        if not (0.5 <= fs <= 2.0):
            raise SettingsError("ui.font_scale: вне диапазона 0.5-2.0")
        self.overrides["ui.font_scale"] = fs
        return {"ui.font_scale": fs}

    # ---------- v0.5.3 (HTQ fc3aa491): логика работы агентов (ТЗ человека) ----------
    # «рой = обработка за раз ОДНОЙ активной задачи» (serial) ИЛИ
    # «параллельная работа peer-2-peer до 9 задач» (peer2peer).
    # Здесь — настройка и объяснение для UI; сам многозадачный цикл агента это
    # отдельная большая задача (вне объёма 0.5.3, чтобы не обещать клиенту
    # «параллельно», когда по факту всё ещё последовательно).
    # 0.8.1 (R5, HR 1fe4d90e): максимум АКТИВНЫХ задач — до 9 (как в очереди БД
    # «в работе»; в UX «Задач параллельно» ставим потолок 9)
    ORCH_MODES = {"serial": 1, "peer2peer": 9}
    ORCH_ALIASES = {"serial": "serial", "sequence": "serial", "one": "serial",
                    "queue": "serial", "последовательно": "serial",
                    "peer2peer": "peer2peer", "p2p": "peer2peer",
                    "parallel": "peer2peer", "рой": "peer2peer"}

    def _orch_norm(self, mode) -> str:
        key = str(mode or "").strip().lower()
        if key not in self.ORCH_ALIASES:
            raise SettingsError("неизвестная логика работы '" + str(mode) +
                                "' (есть: serial | peer2peer)")
        return self.ORCH_ALIASES[key]

    def set_orchestration(self, mode=None, parallel_tasks=None) -> dict:
        """Выбор логики: serial (1 задача за раз) или peer2peer (до 9 параллельно)."""
        cfg = self.effective()
        mode_explicit = mode is not None and mode != ""
        if not mode_explicit:
            mode = self._orch_norm(_get_path(cfg, "agent.orchestration", "serial"))
        else:
            mode = self._orch_norm(mode)
        max_tasks = self.ORCH_MODES[mode]
        if parallel_tasks is None or parallel_tasks == "":
            # пустое = «не менять»; но если человек ЯВНО сменил режим, берём
            # максимум режима (ТЗ: «peer-2-peer на 3 задачи»), иначе смена режима
            # без счётчика выглядит сломанной.
            if mode_explicit:
                n = max_tasks
            else:
                n = _get_path(cfg, "agent.parallel_tasks", None)
                n = int(n) if n else (max_tasks if mode == "peer2peer" else 1)
        else:
            try:
                n = int(parallel_tasks)
            except (TypeError, ValueError):
                raise SettingsError("parallel_tasks — целое число") from None
        if n < 1:
            raise SettingsError("parallel_tasks не может быть меньше 1")
        if n > max_tasks:
            # Режим важнее счётчика: UI отдаёт остаток предыдущего режима
            # (поставили peer2peer с 3 задачами, затем вернули serial) — при
            # жёсткой ошибке вся кнопка «Применить» падала из-за правила
            # «ошибка в секции = ничего не применено». Значение ограничиваем
            # лимитом режима и честно возвращаем итог в ответе.
            n = max_tasks
        if mode == "serial":
            n = 1
        self.overrides["agent.orchestration"] = mode
        self.overrides["agent.parallel_tasks"] = n
        return {"orchestration": mode, "parallel_tasks": n, "max_tasks": max_tasks}

    def orchestration_view(self) -> dict:
        """Секция «логика работы агентов» для экрана настроек."""
        cfg = self.effective()
        try:
            mode = self._orch_norm(_get_path(cfg, "agent.orchestration", "serial"))
        except SettingsError:
            mode = "serial"
        try:
            n = int(_get_path(cfg, "agent.parallel_tasks", 0) or 0) or (
                self.ORCH_MODES[mode] if mode == "peer2peer" else 1)
        except (TypeError, ValueError):
            n = 1
        return {"mode": mode, "parallel_tasks": n,
                "max_tasks": self.ORCH_MODES[mode],
                "options": [
                    {"value": "serial", "label": "одна активная задача за раз (последовательно)",
                     "max_tasks": 1},
                    {"value": "peer2peer", "label": "рой: параллельно до 9 задач (peer-2-peer)",
                     "max_tasks": 9},
                ],
                "note": ("режим ведения задач: serial — агент ведёт одну задачу за раз; "
                         "peer2peer — до девяти задач параллельно (планировщик очереди). "
                         "Скорость внутри одной задачи задаётся разделом "
                         "«Режим работы агента» (уровень и воркеры)")
                }

    # ---------- единая точка входа для UI ----------
    def apply_payload(self, payload: dict) -> dict:
        """Один вызов из pywebview вместо 9 методов. Возвращает {"changed": [...], "skipped": [...]}.

        Секции: workdirs, token, api_url, model{slot,level?}, level{name,...},
                modes{active,slots,workers} (S7: режим + слоты моделей),
                integration{name,...}, tools_allowed, limits, sqlite_path.
        Ошибка валидации в ЛЮБОЙ секции = ничего не применено (всё проверяется на копии),
        поэтому человек не может «получить половину настроек».
        """
        if not isinstance(payload, dict) or not payload:
            raise SettingsError("пустой payload")
        saved_ov, saved_cfg = dict(self.overrides), self.cfg
        applied, skipped, recognized = [], [], []
        try:
            if "orchestration" in payload:
                recognized.append("orchestration")
                _o = payload["orchestration"] or {}
                self.set_orchestration(_o.get("mode"), _o.get("parallel_tasks"))
                applied.append("orchestration")
            if "workdirs" in payload:
                recognized.append("workdirs")
                self.set_workdirs(payload["workdirs"], bool(payload.get("create_missing")))
                applied.append("workdirs")
            if "token" in payload:
                recognized.append("token")
                if self.set_token(payload["token"])["token_changed"]:
                    applied.append("token")
                else:
                    skipped.append("token")   # тот же токен - НЕ ошибка
            if payload.get("api_url"):
                recognized.append("api_url")
                self.set_api_url(payload["api_url"]); applied.append("api_url")
            m = payload.get("model") or {}
            if m.get("model"):
                recognized.append("model")
                self.set_model(m.get("slot", "chat_model"), m["model"], m.get("level"))
                applied.append("model")
            lv = payload.get("level") or {}
            if lv.get("name"):
                recognized.append("level:" + lv["name"])
                self.set_level_models(lv["name"], lv.get("chat_model", ""), lv.get("second_model", ""),
                                      lv.get("workers", 1), lv.get("mode", "serial"))
                applied.append("level:" + lv["name"])
            md = payload.get("modes") or {}
            if md.get("active") or md.get("slots") or md.get("workers") is not None:
                recognized.append("modes")
                self.set_modes(md.get("active"), md.get("slots"), md.get("workers"))
                applied.append("modes")
            it = payload.get("integration") or {}
            if it.get("name"):
                recognized.append("integration:" + it["name"])
                self.set_integration(it["name"], url=it.get("url"), user=it.get("user"),
                                     password=it.get("password"), token=it.get("token"))
                applied.append("integration:" + it["name"])
            if payload.get("tools_allowed"):
                recognized.append("tools_allowed")
                self.set_tools_allowed(payload["tools_allowed"]); applied.append("tools_allowed")
            lim = dict(payload.get("limits") or {})
            # v0.5.2 (s4, GO Q3): limits_enabled — отдельный флаг, set_limits
            # про него не знает (неизвестные ключи он молча игнорирует, и чекбокс
            # потерялся бы без единой ошибки).
            if "limits_enabled" in lim:
                _le = lim.pop("limits_enabled")
                recognized.append("limits_enabled")
                self.set_limits_enabled(_le); applied.append("limits_enabled")
            if lim:
                recognized.append("limits")
                self.set_limits(**lim); applied.append("limits")
            if payload.get("sqlite_path"):
                recognized.append("sqlite_path")
                self.set_sqlite_path(payload["sqlite_path"]); applied.append("sqlite_path")
            if "sub_db_path" in payload:
                recognized.append("sub_db_path")
                self.set_sub_db_path(payload["sub_db_path"]); applied.append("sub_db_path")
            # 0.9.14 п.6: секция «Интерфейс» (масштаб шрифта, ui.font_scale)
            if "ui" in payload:
                recognized.append("ui")
                self.set_ui(payload["ui"] or {}); applied.append("ui")
            # ВАЖНО: «распознано, но не изменилось» (например, вбит тот же токен) - НЕ ошибка.
            # Ошибка - только когда payload вообще не понят: иначе UI не смог бы «просто сохранить».
            if not recognized:
                self.overrides, self.cfg = saved_ov, saved_cfg
                raise SettingsError("нет ни одного распознанного раздела настроек")
            return {"changed": applied, "skipped": skipped, "recognized": recognized}
        except SettingsError:
            # атомарность: откатываем ВСЕ частичные правки черновика
            self.overrides, self.cfg = saved_ov, saved_cfg
            raise

    # ---------- сохранение ----------
    def discard(self) -> None:
        self.overrides.clear()

    def save(self) -> dict:
        """Явное сохранение черновика в config.json (атомарно, с бэкапом)."""
        #0.7.1(HR85a31beb N5): честный ответ вместо FileNotFoundError при пустом пути
        if not str(self.config_path or "").strip():
            return {"saved": False,
                    "reason": "путь config.json не задан (запуск без --config?)"}
        if not self.overrides:
            return {"saved": False, "reason": "нет изменений"}
        data = json.loads(json.dumps(self.cfg, ensure_ascii=False))
        # 0.9.6 (d7152571, P0-B-deep v2 key_alfa NEW-T9b): ДИСК — источник истины.
        # Снимок self.cfg только восполняет отсутствующие ключи (setdefault):
        # иначе записи внешних писателей (agent_settings_set/engine, db_init/db.path)
        # затираются СТАРЫМИ значениями из снимка при следующем save().
        try:
            _fresh = load_json(self.config_path)
            if isinstance(_fresh, dict):
                _snap = data
                data = _fresh
                for _k, _v in _snap.items():
                    data.setdefault(_k, _v)
        except Exception:  # noqa: BLE001
            pass
        keys = sorted(self.overrides.keys())
        for k in keys:
            _set_path(data, k, self.overrides[k])
        _set_path(data, "_meta.settings_updated_at", now())
        _set_path(data, "_meta.settings_updated_keys", keys)
        atomic_write_json(self.config_path, data)
        self.cfg = data
        self.overrides.clear()
        return {"saved": True, "keys": keys, "config_path": self.config_path}

    # ---------- сброс опасного состояния (аварийная кнопка UI) ----------
    def repair_and_save(self) -> dict:
        """Если config.json повреждён (ручная правка) — чиним разбираемость и сохраняем.

        Возвращает список исправлений. Используется как «сбросить настройки к рабочим»,
        потому что битый config.json в 0.4.4 ронял загрузку агента целиком.
        """
        fixes = []
        if not str(self.config_path or "").strip():
            return {"repaired": False,
                    "fixes": ["путь config.json не задан (запуск без --config?)"]}
        try:
            self.cfg = load_json(self.config_path)
            self.broken_error = ""
            if fixes:
                atomic_write_json(self.config_path, self.cfg)
                return {"repaired": True, "fixes": fixes}
        except SettingsError:
            raw = open(self.config_path, "r", encoding="utf-8-sig", errors="replace").read()
            cleaned = strip_json_noise(raw)
            # считаем скобки только вне строк (иначе https:// в значении собьёт баланс)
            depth = 0
            bal = 0
            in_str = False
            esc = False
            for ch in cleaned:
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        in_str = False
                    continue
                if ch == '"':
                    in_str = True
                elif ch in "{[":
                    bal += 1
                elif ch in "}]":
                    bal -= 1
            depth = max(bal, 0)
            if depth > 0:
                cleaned += "}" * depth
                fixes.append(f"добавлено закрывающих скобок: {depth}")
            try:
                self.cfg = json.loads(cleaned)
                fixes.append("убраны комментарии/хвостовые запятые")
            except Exception as ex:  # noqa: BLE001
                raise SettingsError(f"config.json не восстанавливается автоматически: {ex}") from ex
        if not (_get_path(self.cfg, "agent.workdirs") or []):
            _set_path(self.cfg, "agent.workdirs", [self.workdirs_root or os.getcwd()])
            fixes.append("задан каталог работы по умолчанию")
        self.broken_error = ""
        atomic_write_json(self.config_path, self.cfg)
        return {"repaired": True, "fixes": fixes}
