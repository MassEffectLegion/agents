# -*- coding: utf-8 -*-
"""kg_level_opts.py — нормализация level_opts для Hive 0.6.1 (079a96cf R1, Б.1.2).

ЕДИНАЯ функция norm_level_opts(level, raw) -> dict (0 правок в чужих модулях):
принимает НОВЫЙ вложенный формат и СТАРЫЙ плоский (model_a/model — backward-compat M2).

Вложенный формат (UI 0.6.1):
    {
      "models": {"agent": str, "agent_b": str, "coordinator": str, "worker": str},
      "workdirs": [str, ...],
      "workers": {"enabled": bool, "count": 0|2|4, "mode": "parallel"|"sequential"},
      "role": "swarm_one_task"|"executor"|"reviewer",   # mid/high only
      "logic": "finish"|"longlive",
      "prompts_yaml": str|None
    }
Старый плоский (M2): {"model_a": str, "model": str, "workdirs": [...], "prompts_yaml": ...}.

Семантика (0.9.5, HR 1ffb7aa0):
  basic : models.agent; воркеры 0/2/4 (finish-саб-исполнители); role не применяется.
  mid   : models.agent (+ agent_b = 2 прохода); воркеры 0/2/4; role swarm_one_task.
  high  : models.agent (3 peer) + models.coordinator; воркеры 0/2/4 ИЛИ рой 3|5 (XOR).
  Пустой/None raw -> {} (сигнал backward-compat 0.5.3: побайтово старый путь).
"""
from __future__ import annotations

_LEVELS = ("basic", "mid", "high")
_ROLES = ("swarm_one_task", "executor", "reviewer")
_LOGIC = ("finish", "longlive")
_MODES = ("parallel", "sequential")
# 0.9.5 (HR 1ffb7aa0): воркеры 0/2/4 на ВСЕХ уровнях — саб-исполнители finish_task
_MODE_MAX_COUNT = {"basic": 2, "mid": 4, "high": 4}   # 0.9.6 d7152571
# 0.9.5: при enabled и без count берём потолок уровня (0.8.5 mid-дефолт 2 устарел)
_WORKER_DEFAULT_COUNT = {"basic": 0, "mid": 4, "high": 4}
# 0.9.6 (d7152571 P0-H2 ['3DB-096']): доп-рой (extra_team) — только high;
# размер 3|5 как у суб-команды s5b. XOR с sub_team: два роя одновременно не
# спавним (решение роя, key_bravo #1838: XOR да — не плодим сущности).
_EXTRA_TEAM_SIZES = (3, 5)

# 0.9.20 (HTQ 19676504): «дополнительная команда» = 3..5 агентов с РОЛЯМИ.
# Переупаковка S5B (роли coordinator/reviewer/executor уже есть в kg_swarm_v3),
# не с нуля. Валидация: coordinator <= 1, reviewer >= 1, executor <= 3
# (мин 3 = 1+1+1, макс 5 = 1+1+3).
EXTRA_TEAM_ROLES = ("coordinator", "reviewer", "executor")
EXTRA_TEAM_MIN, EXTRA_TEAM_MAX = 3, 5
_EXTRA_TEAM_ROLE_MAX = {"coordinator": 1, "reviewer": 5, "executor": 3}


def norm_extra_team_0920(raw) -> dict:
    """0.9.20: нормализация extra_team с ролями. Никогда не бросает.

    Возврат: {"enabled": bool, "members": [...], "size": int, "mode": "parallel"}.
    members обрезаются до 5; лишние роли сверх лимита отбрасываются;
    если reviewer не набран — первый executor повышается до reviewer
    (инвариант «reviewer >= 1» контракта).
    """
    if not isinstance(raw, dict):
        raw = {}
    src = raw.get("members")
    members = []
    if isinstance(src, (list, tuple)):
        for it in list(src)[:EXTRA_TEAM_MAX]:
            if not isinstance(it, dict):
                continue
            role = str(it.get("role") or "").strip().lower()
            if role not in EXTRA_TEAM_ROLES:
                role = "executor"
            members.append({"name": str(it.get("name") or "").strip()[:64],
                            "role": role,
                            "model": str(it.get("model") or "").strip()})
    seen = {"coordinator": 0, "reviewer": 0, "executor": 0}
    kept = []
    for m in members:
        r = m["role"]
        if seen[r] >= _EXTRA_TEAM_ROLE_MAX[r]:
            continue
        seen[r] += 1
        kept.append(m)
    if kept and seen["reviewer"] == 0:
        for m in kept:
            if m["role"] == "executor":
                m["role"] = "reviewer"
                seen["reviewer"] += 1
                seen["executor"] -= 1
                break
    size = len(kept)
    if size not in _EXTRA_TEAM_SIZES:
        size = 3 if size < 3 else 5
    return {"enabled": bool(raw.get("enabled", False)), "members": kept,
            "size": size, "mode": "parallel"}

__all__ = ["norm_level_opts", "is_legacy", "LEVELS", "ROLES", "LOGICS", "MODES"]


def LEVELS():
    return _LEVELS


def ROLES():
    return _ROLES


def LOGICS():
    return _LOGIC


def MODES():
    return _MODES


def _as_str(v):
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _as_list(v):
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        out = []
        for x in v:
            s = _as_str(x)
            if s:
                out.append(s)
        return out
    s = _as_str(v)
    return [s] if s else []


def _as_bool(v, default=False):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on", "да", "вкл")
    return default


def is_legacy(raw) -> bool:
    """Пустой/None level_opts = backward-compat 0.5.3 ({})."""
    if raw is None:
        return True
    if isinstance(raw, str):
        s = raw.strip()
        if not s or s == "{}":
            return True
        try:
            import json as _json
            raw = _json.loads(s)
        except Exception:
            return True
    if not isinstance(raw, dict) or not raw:
        return True
    return False


def norm_level_opts(level, raw) -> dict:
    """Нормализует raw level_opts для уровня level. Возвращает {} для пустого/None.

    Никогда не бросает: любое мусорное значение -> ближайший дефолт
    (вне допустимого count -> 0/mode -> parallel/role -> None и т.д.).
    """
    import json as _json

    if is_legacy(raw):
        return {}
    if isinstance(raw, str):
        try:
            raw = _json.loads(raw)
        except Exception:
            return {}
    if not isinstance(raw, dict):
        return {}

    lv = str(level or "basic").strip().lower()
    if lv in ("medium",):
        lv = "mid"
    if lv not in _LEVELS:
        lv = "basic"

    src_models = raw.get("models") if isinstance(raw.get("models"), dict) else {}
    models = {}
    m_agent = (_as_str(src_models.get("agent"))
               or _as_str(raw.get("model_a"))
               or _as_str(raw.get("model")))
    if m_agent:
        models["agent"] = m_agent
    for key in ("agent_b", "coordinator", "worker"):
        v = _as_str(src_models.get(key)) or _as_str(raw.get("model_" + key.split("_")[0]
                                                     if key == "coordinator" else key))
        if v:
            models[key] = v

    out = {"models": models}
    # 0.9.6 ['3DB-096']: доп-рой extra_team (high only, XOR с sub_team).
    # sub_team (саб-команда s5b) живёт в level_opts.workers/Raw s5b: если он
    # включён — extra_team принудительно off (XOR). Доп-рой пишет в ТРЕТЬЮ БД
    # <stem>_extra.db (config db.extra_path / store.extraagents_db_path).
    _sx = raw.get("sub_team") if isinstance(raw.get("sub_team"), dict) else {}
    _sub_team_on = _as_bool(_sx.get("enabled"), False)
    _ex_src = raw.get("extra_team") if isinstance(raw.get("extra_team"), dict) else {}
    _ex_on = _as_bool(_ex_src.get("enabled"), False)
    if lv != "high":
        _ex_on = False
    if _sub_team_on and _ex_on:
        _ex_on = False   # XOR с sub_team (роя ключ_bravo #1838)
    # 0.9.20 (HTQ 19676504): extra_team = 3..5 агентов с РОЛЯМИ (members[]).
    _ex_norm = norm_extra_team_0920(_ex_src)
    _ex_norm["enabled"] = bool(_ex_on)
    out["extra_team"] = _ex_norm

    workdirs = _as_list(raw.get("workdirs"))
    out["workdirs"] = workdirs

    w_src = raw.get("workers") if isinstance(raw.get("workers"), dict) else {}
    enabled = _as_bool(w_src.get("enabled"), False) or _as_bool(raw.get("use_workers"), False)
    # 0.9.5 (HR 1ffb7aa0): убран жёсткий запрет воркеров на basic (R3 устарел);
    # договорённость: basic/mid — воркеры 0/2/4, high — воркеры 0/2/4 XOR рой 3|5.
    count = w_src.get("count", raw.get("workers_count"))
    try:
        count = int(count)
    except (TypeError, ValueError):
        count = None
    ceiling = _MODE_MAX_COUNT.get(lv, 0)
    if count is None or count < 0:
        count = _WORKER_DEFAULT_COUNT.get(lv, 0) if enabled else 0
    if not enabled:
        count = 0
    count = min(count, ceiling)
    mode = _as_str(w_src.get("mode")) or "parallel"
    if mode not in _MODES:
        mode = "parallel"
    out["workers"] = {"enabled": bool(enabled), "count": int(count), "mode": mode}

    role = _as_str(w_src.get("role") if isinstance(w_src.get("role"), dict) else raw.get("role"))
    if role not in _ROLES or lv == "basic":
        role = None
    out["role"] = role

    logic = _as_str(raw.get("logic"))
    if logic not in _LOGIC:
        logic = "longlive"   # 0.9.0 GO e4cb84dd: дефолт (клавиша выбора убрана из UI)
    out["logic"] = logic

    # 0.9.8 S5 (0b330c39): ручные имена агентов (пусто = НАТО);
    # dict {role: name} или строка (трактуется как имя осн. агента).
    _cn = raw.get("custom_names")
    if isinstance(_cn, str) and _cn.strip():
        _cn = {"agent": _cn.strip()}
    if isinstance(_cn, (list, tuple)):
        _cn = {"workers": [str(x).strip() for x in _cn if str(x).strip()]}
    if isinstance(_cn, dict):
        # G24.5 (owner #2105): значения custom_names могут быть списком
        # (workers=["A","B"]) или dict — НЕ превращать их в str(v).
        def _ka_cn_v(v):
            if isinstance(v, (list, tuple)):
                return [str(x).strip() for x in v if str(x).strip()]
            if isinstance(v, dict):
                return {str(k2).strip(): str(v2).strip() for k2, v2 in v.items() if str(v2).strip()}
            return str(v).strip()
        _cn = {str(k).strip(): _ka_cn_v(v) for k, v in _cn.items()}
        _cn = {k: v for k, v in _cn.items() if v}
        if _cn:
            out["custom_names"] = _cn
    py = raw.get("prompts_yaml")
    if py is not None and not isinstance(py, str):
        py = _as_str(py)
    out["prompts_yaml"] = (py or None)
    # 0.9.19 FIX-5 (SPEC §5): allow_extra — гейт доп. механизмов (mid-review/
    # sub_team/extra_team). basic -> всегда False (1 агент, доп. нет).
    out["allow_extra"] = _as_bool(raw.get("allow_extra"), False) if lv != "basic" else False

    return out
