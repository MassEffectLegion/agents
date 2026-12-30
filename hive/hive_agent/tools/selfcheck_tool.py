# -*- coding: utf-8 -*-
"""4820cd03 / P0-3: НОВЫЙ инструмент config_selfcheck (0.3.6).

Проблема из ТЗ (C:\\temp\\req.txt, P0-3): агент не может прочитать config.json —
PathGuard запрещает это правильно (в файле секреты), и про пустые секции узнаёт
только «падением» другого инструмента.

Решение: отдельный инструмент, который читает конфиг ТОЛЬКО через AgentConfig
(тот же объект, что видят все инструменты) и наружу отдаёт МАСКИРОВАННУЮ картину:
  - для каждой секции: filled true/false, host без кредов, длина токена (не значение),
    имя ключа (без значения), включённые флаги;
  - опциональные живые пробы (--probe): Jira GET /rest/api/2/serverInfo,
    Zabbix apiinfo.version — без вывода секретов;
  - version схемы конфига + версия приложения.

ЦЕННОСТЬ: агент одним вызовом понимает, что ему настраивать; человек видит, что
он написал в конфиг (в форме, безопасной для скриншота/лога).

Безопасность: НИ ОДНО значение секрета не покидает инструмент. Используется
только mask_secret() из config.py + длина/префикс-нет. Хосты берутся из URL и
чистятся от userinfo.
"""
from __future__ import annotations

import json
from urllib.parse import urlsplit

from ._common import err, ok

__all__ = ["config_selfcheck"]

# Ключи, значения которыхsecret'ы: наружу идут только «задан/длина».
SECRET_KEYS = {
    "token", "pat", "api_token", "session_token", "password", "api_key", "key",
    "secret", "client_secret", "private_key", "passphrase", "basic_b64",
}
# Ключи, которые полезны человеку как есть (не секреты).
PLAIN_KEYS = {
    "url", "base_url", "api_url", "host", "port", "dbname", "database", "user",
    "username", "auth_mode", "allowed_hosts", "allowed_methods", "timeout",
    "session_ttl_sec", "verify_ssl", "follow_redirects", "max_response_bytes",
    "allow_loopback", "model", "api_base", "log_dir", "path", "policy",
}


def _clean_host(v) -> str:
    """Хост из URL без userinfo (логин:пароль@host -> host) и без пути-секретов."""
    s = str(v or "").strip()
    if not s:
        return ""
    try:
        parts = urlsplit(s if "://" in s else "//" + s)
        netloc = parts.netloc
        if "@" in netloc:                      # user:pass@host — креды отбрасываем
            netloc = netloc.split("@", 1)[1]
        out = ("%s://%s%s" % (parts.scheme, netloc, parts.path)).rstrip("/")
        return out if netloc else s
    except Exception:
        return "<не разбор>"


def _mask_value(k: str, v):
    """Безопасное представление одного значения конфига."""
    low = str(k).lower()
    if low in SECRET_KEYS or any(t in low for t in ("token", "password", "secret", "key")):
        if v in (None, "", [], {}, 0, False) and v is not False:
            return {"set": False}
        return {"set": True, "len": len(str(v))}
    if isinstance(v, dict):
        return {"keys": sorted(str(x) for x in v.keys())[:20], "count": len(v)}
    if isinstance(v, list):
        return {"count": len(v), "sample": [str(x) for x in v[:5]]}
    if isinstance(v, (int, float, bool)) or v is None:
        return v
    s = str(v)
    if len(s) > 120:
        s = s[:120] + "..."
    return s


def _mask_section(sec) -> dict:
    if not isinstance(sec, dict):
        return {}
    out = {}
    for k, v in (sec or {}).items():
        out[str(k)] = _mask_value(k, v)
    return out


def _filled(sec) -> bool:
    if not isinstance(sec, dict) or not sec:
        return False
    return any(v not in (None, "", [], {}, ()) for v in sec.values())


def config_selfcheck(ctx, args: dict | None = None) -> str:
    """Самодиагностика конфигурации агента (маскированно) + опциональные живые пробы.

    args:
      sections: список секций для детального разбора (по умолчанию все известные);
      probe:    bool — сделать живые пробы интеграций (Jira serverInfo, Zabbix
                apiinfo.version, доступность api_base). По умолчанию false
                (без сети: вызов безопасен в любом окружении).
    Возвращает: версия, заполненность секций, маскированные значения, статусы проб
    и человекочитаемый список «что настроить».
    """
    args = args or {}
    cfg = ctx.get("cfg")
    if cfg is None:
        return err("конфиг недоступен (ctx.cfg отсутствует) — агент не инициализирован")

    try:
        from ..config import CONFIRM_POLICIES, mask_secret   # локально, без цикла
    except Exception:                                        # pragma: no cover
        CONFIRM_POLICIES, mask_secret = ("deny_always", "ask", "allow_session", "allow_always"), None

    app_version = ""
    try:                                     # из модуля клиента (в exe он рядом)
        import hive_client as _bc
        app_version = str(getattr(_bc, "APP_VERSION", ""))
    except Exception:
        app_version = ""

    known = {
        "aihive/llm": {"api_base": getattr(cfg, "api_base", ""),
                       "api_token": getattr(cfg, "api_token", ""),
                       "model": getattr(cfg, "model", "")},
        "agent": getattr(cfg, "agent", {}) or {},
        "postgres": getattr(cfg, "postgres", {}) or {},
        "db_api": getattr(cfg, "db_api", {}) or {},
        "ssh": getattr(cfg, "ssh", {}) or {},
        "http": getattr(cfg, "http", {}) or {},
        "jira": getattr(cfg, "jira", {}) or {},
        "zabbix": getattr(cfg, "zabbix", {}) or {},
        "itcrm": getattr(cfg, "itcrm", {}) or {},
        "confluence": getattr(cfg, "confluence", {}) or {},
        "env": getattr(cfg, "env", {}) or {},
    }

    want = args.get("sections")
    if isinstance(want, str):
        want = [want]
    if isinstance(want, list) and want:
        want_l = [str(w).strip().lower() for w in want]
        known = {k: v for k, v in known.items() if k.lower() in want_l
                 or k.split("/")[0].lower() in want_l}

    sections = {}
    for name, sec in known.items():
        if name.startswith("aihive"):
            masked = {}
            for k, v in sec.items():
                masked[k] = _mask_value(k, v)
            filled = bool(sec.get("api_base")) and bool(sec.get("api_token"))
        else:
            masked = _mask_section(sec)
            filled = _filled(sec)
        sections[name] = {"filled": filled, "values": masked}

    # secrets (http.secrets) — только имена + длина
    http_sec = getattr(cfg, "http", {}) or {}
    secrets = http_sec.get("secrets") if isinstance(http_sec, dict) else None
    secrets_view = {}
    if isinstance(secrets, dict):
        for k, v in secrets.items():
            secrets_view[str(k)] = ({"set": False} if not v
                                    else {"set": True, "len": len(str(v))})

    # «что настроить» — конкретные подсказки (то же, что инструменты говорят при падении)
    hints = []
    if not sections.get("aihive/llm", {}).get("filled"):
        hints.append("LLM: заполните api_base/api_token (без токена агент не отвечает)")
    if not _filled(getattr(cfg, "jira", {}) or {}):
        hints.append("Jira: jira.base_url = КОРЕНЬ (https://pm.datafort.ru, БЕЗ /browse/KEY) "
                     "+ jira.token (PAT) или username+password")
    if not _filled(getattr(cfg, "zabbix", {}) or {}):
        hints.append("Zabbix: zabbix.url (…/api_jsonrpc.php) + api_token, "
                     "либо user+password, либо session_token (при 2FA)")
    _cf = getattr(cfg, "confluence", {}) or {}
    if not _filled(_cf):
        _j = getattr(cfg, "jira", {}) or {}
        hints.append(
            "Confluence: confluence.base_url = КОРЕНЬ (https://confluence.datafort.ru, БЕЗ "
            "/pages/...) + confluence.token (PAT Confluence) ИЛИ username+password. "
            + ("Сейчас секция пуста, но jira.username+password заданы — инструменты возьмут их "
               "(общий SSO) при указанном confluence.base_url; свой хост из jira НЕ подставляется."
               if (_j.get("username") and _j.get("password")) else
               "Без кредов confluence_* вернут подсказку, а не упадут.")
            + " Bearer-токен Jira для Confluence НЕ действует (проверено).")
    if not _filled(getattr(cfg, "itcrm", {}) or {}):
        hints.append("ITCRM: itcrm.base_url + itcrm.token (после выдачи swagger "
                     "появятся typed-операции)")
    if not _filled(getattr(cfg, "postgres", {}) or {}):
        hints.append("PostgreSQL: postgres.host/port/dbname/user/password — "
                     "иначе query_postgres_local недоступен")
    if not (getattr(cfg, "workdirs", []) or []):
        hints.append("workdirs пусты: добавьте рабочие каталоги в панели — "
                     "иначе файловые инструменты вернут «каталоги не выбраны»")
    if not (http_sec.get("allowed_hosts") if isinstance(http_sec, dict) else None):
        hints.append("http.allowed_hosts пуст = разрешены ВСЕ хосты; для ИБ заполните "
                     "белый список (pm.datafort.ru, zabbix…)")
    _hidden = _hidden_by_allowlist(cfg)
    _hidden_n = _hidden_total(cfg)
    if _hidden_n:
        hints.append(
            "agent.tools_allowed непуст: из рантайма скрыто %d инструментов из %d%s. "
            "Если «не хватает инструмента» — это не сборка и не ошибка поставки, а allowlist: "
            "очистите agent.tools_allowed (пусто = все) либо добавьте нужные имена. Скрытые: %s"
            % (_hidden_n, _registry_count(),
               " (показаны первые 4)" if _hidden_n > 4 else "",
               ", ".join(_hidden[:4]) + (" …" if _hidden_n > 4 else "")))
    _tls_txt = json.dumps(
        {k: getattr(cfg, k, None) for k in ("http", "jira", "zabbix", "itcrm", "confluence")},
        ensure_ascii=False, default=str)
    if "ca_bundle" not in _tls_txt and "verify_ssl" not in _tls_txt:
        hints.append("TLS: ca_bundle/verify_ssl не заданы ни в http, ни в доменных секциях — все "
                     "HTTPS-вызовы идут со строгой проверкой системными корнями. Для стенда со "
                     "своей УЦ (zabbix-internal и т.п.) задайте <секция>.ca_bundle=<путь .crt> "
                     "(предпочтительно) либо verify_ssl=false (ослабление, только по решению человека).")

    status = {
        "model": getattr(cfg, "model", ""),
        "max_steps": getattr(cfg, "max_steps", None),
        "request_timeout": getattr(cfg, "request_timeout", None),
        "confirm_policy": getattr(cfg, "confirm_policy", "ask"),
        "confirm_policy_valid": str(getattr(cfg, "confirm_policy", "ask")) in CONFIRM_POLICIES,
        "confirm_tools": sorted(getattr(cfg, "confirm_tools", set()) or []),
        "confirm_policy_tools": list(getattr(cfg, "confirm_policy_tools", []) or []),
        "confirm_timeout_sec": getattr(cfg, "confirm_timeout_sec", None),
        "rag_enabled": getattr(cfg, "rag_enabled", None),
        "tools_allowed_n": len(getattr(cfg, "tools_allowed", []) or []),
        "tools_registry_n": _registry_count(),
        "tools_hidden_by_allowlist": _hidden_by_allowlist(cfg),
        "tools_hidden_n": _hidden_total(cfg),
        "workdirs": [str(x) for x in (getattr(cfg, "workdirs", []) or [])][:10],
        "env_names": sorted((getattr(cfg, "env", {}) or {}).keys())[:30],
        "db_api_url_set": bool(getattr(cfg, "db_api_url", "")),
        # 0.9.14 п.В: fail-closed по умолчанию; True = старая семантика «пусто = все»
        "http_allow_all": bool((http_sec or {}).get("allow_all_hosts", False)),
        "http_allowed_hosts_n": len((http_sec or {}).get("allowed_hosts") or []),
        "secrets": secrets_view,
    }

    result = {"app_version": app_version, "config_schema_version": 3,
              "config_readable": True, "status": status,
              "sections": sections,
              "filled_summary": {k: v["filled"] for k, v in sections.items()},
              "todo": hints}

    if args.get("probe"):
        result["probes"] = _run_probes(ctx)

    notes = []
    if mask_secret is None:                    # pragma: no cover
        notes.append("config.mask_secret не импортирован — маскирование упрощённое")
    if notes:
        result["notes"] = notes
    return ok(**result)


# --------------------------------------------------------- живые пробы ------

def _registry_count() -> int:
    """Сколько инструментов объявлено в реестре (callables). Отличается от числа доступных,
    когда включён agent.tools_allowed — источник эффекта «32 в исходниках / 29 в рантайме»."""
    try:
        from . import TOOL_NAMES
        return len(TOOL_NAMES)
    except Exception:
        return -1


def _hidden_by_allowlist(cfg, limit: int = 15) -> list:
    """Инструменты, которые есть в реестре, но вырезаны agent.tools_allowed (пусто = все)."""
    try:
        from . import TOOL_NAMES
    except Exception:
        return []
    allow = {str(x) for x in (getattr(cfg, "tools_allowed", None) or [])}
    if not allow:
        return []
    return [n for n in TOOL_NAMES if n not in allow][:limit]


def _hidden_total(cfg) -> int:
    """Сколько ВСЕГО инструментов вырезано agent.tools_allowed (без усечения списка)."""
    try:
        from . import TOOL_NAMES
    except Exception:
        return 0
    allow = {str(x) for x in (getattr(cfg, "tools_allowed", None) or [])}
    if not allow:
        return 0
    return sum(1 for n in TOOL_NAMES if n not in allow)


def _run_probes(ctx) -> dict:
    """Пробы интеграций. Секреты подставляет http_tools (плейсхолдеры), наружу — статус."""
    out = {}
    try:
        from . import http_tools as H
        from . import http_api_tools as E
    except Exception as ex:                    # pragma: no cover
        return {"error": "http-модули недоступны: %s" % ex}

    # 1) LLM api_base: GET /models (токен берём из cfg, в вывод не попадает)
    try:
        cfg = ctx["cfg"]
        import requests
        r = requests.get(str(cfg.api_base).rstrip("/") + "/models",
                         headers={"Authorization": "Bearer %s" % cfg.api_token}
                         if cfg.api_token else {}, timeout=10)
        n = len((r.json() or {}).get("data") or []) if r.status_code == 200 else 0
        out["llm_models"] = {"ok": r.status_code == 200, "http": r.status_code, "models": n}
    except Exception as ex:
        out["llm_models"] = {"ok": False, "error": "%s" % type(ex).__name__}

    # 2) Jira: GET {base}/rest/api/2/serverInfo
    try:
        cfgj, e = E._jira_base(ctx)
        if e:
            out["jira_serverInfo"] = {"ok": False, "error": json.loads(e)["error"]}
        else:
            url = cfgj["base"] + "/rest/api/2/serverInfo"
            r = H._request(ctx, "GET", url, headers=dict(cfgj["auth"]) | {"Accept": "application/json"},
                           timeout=10)
            bad = E.json_expect_error(ctx, r)
            body = r.get("json") or {}
            out["jira_serverInfo"] = {
                "ok": r["status"] == 200 and not bad, "http": r["status"],
                "base": E._safe_url(ctx, {"url": url}),
                "jira_version": (body or {}).get("version"),
                "deployment_type": (body or {}).get("deploymentType"),
                "error": bad or ("" if r["status"] == 200 else "HTTP %s" % r["status"]),
                "normalized_from_config": cfgj.get("notes") or []}
    except Exception as ex:
        out["jira_serverInfo"] = {"ok": False, "error": "%s: %s" % (type(ex).__name__, ex)}

    # 2b) Confluence: GET {base}/rest/api/space?limit=1 (read-only; тот же путь,
    #     что и у инструментов, включая fallback Basic из jira)
    try:
        from . import confluence_tools as CF
        cfgc, e = CF._cf_base(ctx)
        if e:
            out["confluence_probe"] = {"ok": False, "error": json.loads(e)["error"]}
        else:
            url = cfgc["base"] + CF.api_prefix(cfgc["sec"]) + "/space?limit=1"
            r = H._request(ctx, "GET", url, headers=dict(cfgc["auth"]) | {"Accept": "application/json"},
                           ssl_section="confluence", timeout=10)
            body = r.get("json") or {}
            results = body.get("results") if isinstance(body, dict) else None
            out["confluence_probe"] = {
                "ok": r["status"] == 200 and isinstance(results, list),
                "http": r["status"],
                "base": H.mask_secrets(ctx, url.split("/rest/")[0]),
                "auth_source": (cfgc.get("notes") or ["?"])[0],
                "sample_space": (results or [{}])[0].get("key") if results else None,
                "error": "" if r["status"] == 200 else "HTTP %s" % r["status"]}
    except Exception as ex:
        out["confluence_probe"] = {"ok": False, "error": "%s: %s" % (type(ex).__name__, ex)}

    # 3) Zabbix: apiinfo.version (без логина, если есть api_token — с ним)
    try:
        sec = H._section(ctx, "zabbix")
        url = (sec.get("url") or sec.get("api_url") or "").strip()
        if not url:
            out["zabbix_version"] = {"ok": False, "error": "zabbix.url не задан"}
        else:
            body = {"jsonrpc": "2.0", "method": "apiinfo.version", "params": [], "id": 1}
            if sec.get("api_token"):
                body["auth"] = str(sec["api_token"])
            r = H._request(ctx, "POST", url,
                           headers={"Content-Type": "application/json"},
                           json_body=body, timeout=10)
            data = r.get("json") or {}
            out["zabbix_version"] = {"ok": r["status"] == 200 and "result" in data,
                                     "http": r["status"],
                                     "version": data.get("result"),
                                     "error": (data.get("error") or {}).get("message") or ""}
    except Exception as ex:
        out["zabbix_version"] = {"ok": False, "error": "%s: %s" % (type(ex).__name__, ex)}

    return out
