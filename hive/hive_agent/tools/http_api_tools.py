# -*- coding: utf-8 -*-
"""http_tools (часть 2) — публичные инструменты и confirm-policy.

Подмешивается в http_tools через exec в конце файла (см. _apply_part2) либо импортируется
как отдельный модуль и реэкспортируется. Мы идём простым путём: функции этого модуля
регистрируются в tools/__init__.py напрямую (импорт http_api_tools как http_tools_ext).
"""
from __future__ import annotations

import json
import time   # v0.3.6 P0-1 (4820cd03): _zabbix_login использует time.time(); в 0.3.5 импорта не было -> NameError

from .helpers import ok, err, clamp
from . import http_tools as H



# -------------------------------------------- нормализация базы API (P0-2) ---
# Человек часто пишет в jira.base_url ссылку на задачу или UI-страницу
# (https://pm.datafort.ru/browse/SUP-123) — тогда путь склеивался в
# .../browse/SUP-123/rest/api/2/... и Jira отвечала 405/HTML. Режем всё, что не
# является корнем API, и честно сообщаем, что именно срезали.
_UI_PATH_PREFIXES = ("/browse/", "/rest/", "/secure/", "/projects/", "/jira/",
                     "/dashboard/", "/plugins/", "/status/", "/si/", "/login")


def normalize_api_base(base: str) -> tuple:
    """('https://host', ['срезано: /browse/SUP-123']) — только корень схемы+хоста(+префикс).

    Корректный префикс (например https://host/jira) сохраняем: Jira за nginx
    живёт и так. Режем только хвост, начинающийся с UI/API-пути.
    """
    raw = (base or "").strip()
    if not raw:
        return "", []
    notes = []
    out = raw.rstrip("/")
    low = out.lower()
    for pref in _UI_PATH_PREFIXES:
        idx = low.find(pref)
        if idx > 0:                      # есть путь после хоста -> это не корень API
            cut = out[:idx]
            notes.append("отрезано от base_url: %s" % out[idx:])
            out = cut
            break
    out = out.rstrip("/")
    if out != raw.rstrip("/"):
        notes.append("исправленный base_url: %s" % out)
    return out, notes


def _INTEG_NAME_RE_OK(name: str) -> bool:
    """0.9.18 P-INT: имя интеграции = [a-z0-9_]{2,32} (тот же контракт, что в
    v05_dev/kg_settings.py::_INTEG_NAME_RE — дублируем намеренно: пакет
    hive_agent НЕ должен импортировать v05_dev)."""
    import re as _re
    return bool(_re.match(r"^[a-z0-9_]{2,32}$", str(name or "")))


def _safe_url(ctx, r) -> str:
    """URL для текста ошибки; маскирование не должно ронять генератор сообщения."""
    try:
        return H.mask_secrets(ctx, str(r.get("url")))
    except Exception:
        return str(r.get("url") or "?")


def json_expect_error(ctx, r) -> str | None:
    """'ожидали JSON, пришли HTML/не-JSON' -> текст ошибки с диагностикой (P0-2 b)."""
    ctype = str(r.get("content_type") or "").lower()
    if "html" in ctype:
        return ("получен HTML вместо JSON (Content-Type: %s, HTTP %s, url=%s). "
                "Похоже, base_url указывает на UI-страницу (впишите КОРЕНЬ системы, "
                "например https://pm.datafort.ru — без /browse/...) либо сессия истекла "
                "и сервер вернул страницу логина. Проверьте токен/права и выполните "
                "config_selfcheck." % (r.get("content_type"), r.get("status"),
                                        _safe_url(ctx, r)))
    if "json" in ctype and r.get("json") is None:
        return ("Content-Type заявляет JSON, но тело не распарсилось (HTTP %s, url=%s)"
                % (r.get("status"), _safe_url(ctx, r)))
    return None


# ----------------------------------------------------- confirm-policy (P1) ---

WRITE_POLICY = {
    # инструмент -> callable(args) -> bool (True = нужно подтверждение пользователя)
    "http_request": lambda a: str(a.get("method", "GET")).upper() not in H.READ_METHODS,
    "api_dry_run": lambda a: False,
    "jira_search": lambda a: False,
    "jira_get": lambda a: False,
    "jira_create": lambda a: True,
    # jira_transition без transition_id = GET списка переходов (чтение) — не спрашиваем
    "jira_transition": lambda a: str(a.get("transition_id") or a.get("transition") or "").strip()
                         not in ("", "list"),
    "jira_comment": lambda a: True,
    "zabbix_api": lambda a: str(a.get("method", "")).split(".")[-1] not in (
        "get", "exists", "version.get") and not str(a.get("method", "")).endswith(".get"),
    "itcrm_request": lambda a: str(a.get("method", "GET")).upper() not in H.READ_METHODS,
    # v0.4.1 (9686f513 P0-3): Confluence. read — тихо; write — подтверждение.
    # confluence_labels без add/remove = показ меток (чтение) — не спрашиваем.
    "confluence_search": lambda a: False,
    "confluence_get": lambda a: False,
    "confluence_create": lambda a: True,
    "confluence_update": lambda a: a.get("dry_run") is not True,
    "confluence_attach": lambda a: True,
    "confluence_labels": lambda a: bool(a.get("add") or a.get("remove")),
}


CONFIRM_SCOPE = {
    # "" — никогда не спрашиваем; "write" — только не-GET/запись; "always" — всегда
    "api_dry_run": "",
    "jira_search": "", "jira_get": "",
    "jira_create": "always", "jira_comment": "always",
    "jira_transition": "write",
    "http_request": "write", "zabbix_api": "write", "itcrm_request": "write",
    # 0.9.18 P-INT: произвольная интеграция — read без вопроса, write с вопросом
    "integration_call": "write",
    # v0.4.1 (9686f513 P0-3): Confluence — пустая строка = спрашиваем никогда
    "confluence_search": "", "confluence_get": "",
    "confluence_create": "always", "confluence_update": "always",
    "confluence_attach": "always", "confluence_labels": "write",
}


def _plugin_destructive(name: str) -> bool:
    """True, если имя инструмента помечено destructive в загруженном плагине."""
    try:
        from ..plugins import loader as _pl
        for p in _pl.get_plugins({}):
            if name in (p.get("destructive") or []):
                return True
    except Exception:
        return False
    return False


def confirm_marks():
    """UI-отметки: имя -> "" | "always" | "write" (единый источник истины)."""
    return dict(CONFIRM_SCOPE)


def needs_confirmation(name: str, args: dict | None = None) -> bool:
    """Динамический гейт подтверждений: read — без вопроса, write — спрашиваем.

    v0.4.2 (9686f513): инструменты из подключаемых библиотек помечены в реестре
    плагинов как destructive (клик мышью, ввод текста, браузерный write) — для них
    спрашиваем всегда, даже если ядро про них ничего не знает.
    """
    fn = WRITE_POLICY.get(name)
    if fn is None:
        return _plugin_destructive(name)
    try:
        return bool(fn(args or {}))
    except Exception:
        return True


# --------------------------------------------------------- http_request -----

def http_request(ctx, args: dict) -> str:
    """Универсальный REST-запрос (Jira/Zabbix/ITCRM/GitLab/любой внутренний API).

    args: method, url, headers{}, params{}, json{}, body(str), timeout,
          follow_redirects, save_to, max_output_chars.
    Секреты в headers/json/url — плейсхолдеры {{имя}} из config.http.secrets.
    """
    try:
        method = str(args.get("method", "GET")).upper()
        r = H._request(ctx, method, args.get("url"), ssl_section=args.get("ssl_section"),
                       headers=args.get("headers"), params=args.get("params"),
                       json_body=args.get("json"), body=args.get("body"),
                       timeout=args.get("timeout"),
                       follow=args.get("follow_redirects"))
        out = H._shape_result(ctx, r, args)
        out["method"] = method
        if r["status"] >= 400:
            return json.dumps({"ok": False, "error": "HTTP %s" % r["status"], **out},
                              ensure_ascii=False)
        return ok(**out)
    except Exception as ex:
        return err(H.mask_secrets(ctx, "%s: %s" % (type(ex).__name__, ex)))


def api_dry_run(ctx, args: dict) -> str:
    """Предпросмотр запроса БЕЗ отправки: что именно агент собрался сделать."""
    try:
        method = str(args.get("method", "GET")).upper()
        url = str(args.get("url", ""))
        okk, url2, e = H.check_url(ctx, url)
        hdrs = H.resolve_secrets(ctx, args.get("headers") or {})
        body = args.get("json")
        if body is None and args.get("body"):
            body = args.get("body")
        body = H.resolve_secrets(ctx, body)
        shown = {
            "would_send": okk,
            "method": method,
            "url": H.mask_secrets(ctx, url2 or url),
            "headers": json.loads(H.mask_secrets(ctx, json.dumps(hdrs, ensure_ascii=False)))
            if hdrs else {},
            "params": json.loads(H.mask_secrets(ctx, json.dumps(H.resolve_secrets(ctx, args.get("params") or {}), ensure_ascii=False))),
            "body": json.loads(H.mask_secrets(ctx, json.dumps(body, ensure_ascii=False)))
            if body is not None else None,
            "requires_confirmation": method not in H.READ_METHODS,
            "allowed_hosts": (H._http_section(ctx).get("allowed_hosts") or [])[:20],
        }
        if not okk:
            shown["deny_reason"] = e
        return ok(dry_run=shown, note="запрос НЕ отправлен")
    except Exception as ex:
        return err("%s: %s" % (type(ex).__name__, ex))


# --------------------------------------------------------------- Jira ------

def _jira_base(ctx) -> tuple:
    sec = H._section(ctx, "jira")
    raw_base = (sec.get("base_url") or sec.get("url") or "").strip()
    base, notes = normalize_api_base(raw_base)
    if not base:
        return None, err("конфиг не задан: jira — укажите jira.base_url в config.json "
                         "(КОРЕНЬ системы, например https://jira.company.ru — не ссылку "
                         "на задачу /browse/KEY), при необходимости jira.token")
    if notes:
        # нормализовали за человека: тихо молчать нельзя, иначе он не поймёт,
        # почему URL в логах отличается от строки в конфиге
        base_notes = notes
    else:
        base_notes = []
    auth = {}
    if sec.get("token") or sec.get("pat"):
        auth["Authorization"] = "Bearer {{%s}}" % ("jira_token" if sec.get("token") else "jira_pat")
    elif sec.get("username") and sec.get("password"):
        # Basic: логин из конфига, пароль — из secrets (jira_password); b64 собираем
        # на месте, значение в вывод не попадает (маскируется как секрет).
        auth["Authorization"] = "Basic {{jira_basic_b64}}"
    return {"base": base, "auth": auth, "sec": sec, "notes": base_notes}, None


def _jira_call(ctx, method, path, args, json_body=None, params=None):
    cfgj, e = _jira_base(ctx)
    if e:
        return e
    url = cfgj["base"] + (path if path.startswith("/") else "/" + path)
    headers = dict(cfgj["auth"])
    headers["Accept"] = "application/json"
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    try:
        r = H._request(ctx, method, url, headers=headers, params=params, json_body=json_body, ssl_section="jira",
                       timeout=args.get("timeout"))
    except Exception as ex:
        return err(H.mask_secrets(ctx, "jira: %s" % ex))
    out = H._shape_result(ctx, r, args)
    if cfgj.get("notes"):
        out["base_url_normalized"] = cfgj["notes"]
    if r["status"] >= 400:
        hint = ""
        if r["status"] in (400, 404, 405, 415):
            hint = (" Проверьте jira.base_url: должен быть КОРЕНЬ системы "
                    "(https://pm.datafort.ru), а не ссылка на задачу /browse/KEY.")
        return json.dumps({"ok": False, "error": "Jira HTTP %s.%s" % (r["status"], hint),
                           **out}, ensure_ascii=False)
    bad = json_expect_error(ctx, r)          # P0-2 b: HTML вместо JSON = ошибка
    if bad:
        return json.dumps({"ok": False, "error": "Jira: %s" % bad, **out},
                          ensure_ascii=False)
    return ok(**out)


def jira_search(ctx, args: dict) -> str:
    """JQL-поиск: POST /rest/api/2/search (jql, maxResults, fields, startAt)."""
    jql = args.get("jql") or args.get("query")
    if not jql:
        return err("нужен jql (например: project = SUP AND statusCategory != Done)")
    body = {"jql": jql,
            "maxResults": clamp(args.get("maxResults", 25), 1, 200, 25),
            "startAt": clamp(args.get("startAt", 0), 0, 100000, 0)}
    if args.get("fields"):
        f = args["fields"]
        body["fields"] = f if isinstance(f, list) else [str(f)]
    return _jira_call(ctx, "POST", "/rest/api/2/search", args, json_body=body)


def jira_get(ctx, args: dict) -> str:
    """Просмотр заявки: GET /rest/api/2/issue/{key} (+ fields, expand, comments)."""
    key = (args.get("key") or args.get("issue") or "").strip()
    if not key:
        return err("нужен key заявки (например SUP-123)")
    params = {}
    if args.get("fields"):
        f = args["fields"]
        params["fields"] = ",".join(f) if isinstance(f, list) else str(f)
    if args.get("expand"):
        params["expand"] = str(args["expand"])
    out = _jira_call(ctx, "GET", "/rest/api/2/issue/%s" % key, args, params=params)
    if args.get("comments") and json.loads(out).get("ok"):
        out2 = _jira_call(ctx, "GET", "/rest/api/2/issue/%s/comment" % key, args,
                          params={"maxResults": clamp(args.get("maxResults", 20), 1, 100, 20)})
        try:
            d1 = json.loads(out)
            d1["comments"] = json.loads(out2)
            out = json.dumps(d1, ensure_ascii=False)
        except Exception:
            pass
    return out


def jira_create(ctx, args: dict) -> str:
    """Создание заявки: POST /rest/api/2/issue (project/key, summary, description, issueType)."""
    fields = args.get("fields") if isinstance(args.get("fields"), dict) else {}
    if not fields:
        project = args.get("project") or args.get("project_key")
        summary = args.get("summary")
        if not project or not summary:
            return err("нужны project+summary (или готовый fields{...})")
        fields = {"project": {"key": project}, "summary": summary,
                  "issuetype": {"name": args.get("issue_type") or "Task"}}
        if args.get("description"):
            fields["description"] = args["description"]
        for k in ("assignee", "priority", "labels", "components", "parent"):
            if args.get(k) is not None:
                fields[k] = args[k]
    return _jira_call(ctx, "POST", "/rest/api/2/issue", args, json_body={"fields": fields})


def jira_transition(ctx, args: dict) -> str:
    """Смена статуса: POST /rest/api/2/issue/{key}/transitions {transition:{id}}.
    Без transition_id — список доступных переходов (GET, read-only)."""
    key = (args.get("key") or "").strip()
    if not key:
        return err("нужен key заявки")
    tid = args.get("transition_id") or args.get("transition")
    if tid in (None, "", "list"):
        return _jira_call(ctx, "GET", "/rest/api/2/issue/%s/transitions" % key, args)
    body = {"transition": {"id": str(tid)}}
    if args.get("comment"):
        body["update"] = {"comment": [{"add": {"body": args["comment"]}}]}
    return _jira_call(ctx, "POST", "/rest/api/2/issue/%s/transitions" % key, args, json_body=body)


def jira_comment(ctx, args: dict) -> str:
    """Комментарий: POST /rest/api/2/issue/{key}/comment {body}."""
    key = (args.get("key") or "").strip()
    body = args.get("body") or args.get("comment")
    if not key or not body:
        return err("нужны key и body комментария")
    return _jira_call(ctx, "POST", "/rest/api/2/issue/%s/comment" % key, args,
                      json_body={"body": body})


# ------------------------------------------------------------- Zabbix -----

def _zabbix_login(ctx, sec):
    """Вернуть {"mode","value","auth_mode"}. Приоритет:
       1) api_token  — сервисный токен Zabbix (логин не нужен);
       2) session_token — токен СЕССИИ человека, полученный после ручного логина
          на портале с 2FA (v0.3.3, 81679b76). Агент 2FA НЕ проходит: он
          использует только то, что человек выдал сам и может отозвать.
       3) user+password — user.login с кэшем (без 2FA).
    auth_mode: "body" (5.x/6.0 — поле auth) | "bearer"|"header" (6.0-6.4 — JWT в
    Authorization) — задаётся в config.zabbix.auth_mode.
    """
    if sec.get("api_token"):
        return {"mode": "api_token", "value": str(sec["api_token"]),
                "auth_mode": str(sec.get("auth_mode") or "body")}
    if sec.get("session_token"):
        return {"mode": "session_token", "value": str(sec["session_token"]),
                "auth_mode": str(sec.get("auth_mode") or "body")}
    if sec.get("user") and sec.get("password"):
        key = (sec.get("url"), sec.get("user"))
        with H._login_lock:
            cached = H._login_cache.get(key)
            now = time.time()
            if cached and cached[1] > now:
                return {"mode": "session", "value": cached[0]}
        try:
            r = H._request(ctx, "POST", sec["url"], ssl_section="zabbix",
                           headers={"Content-Type": "application/json"},
                           json_body={"jsonrpc": "2.0", "method": "user.login",
                                      "params": {"user": sec["user"], "password": sec["password"]},
                                      "id": 1}, timeout=sec.get("timeout"))
            data = r["json"] or {}
            if "result" not in data:
                raise RuntimeError(str(data.get("error", {}).get("message", "user.login failed")))
            ttl = int(sec.get("session_ttl_sec", 600))
            with H._login_lock:
                H._login_cache[key] = (data["result"], now + ttl)
            return {"mode": "session", "value": data["result"]}
        except Exception as ex:
            raise RuntimeError("zabbix login: %s" % H.mask_secrets(ctx, str(ex)))
    raise RuntimeError("конфиг zabbix: нужен api_token ИЛИ user+password")


_ZABBIX_READ_OK = (".get", ".exists", "version.get", ".isReadable")


def zabbix_api(ctx, args: dict) -> str:
    """JSON-RPC 2.0 Zabbix: method (например problem.get), params{}, url из config.zabbix."""
    sec = H._section(ctx, "zabbix")
    url = (sec.get("url") or sec.get("api_url") or "").strip()
    if not url:
        return err("конфиг не задан: zabbix — укажите zabbix.url "
                   "(например http://zabbix.company.ru/api_jsonrpc.php) и api_token "
                   "или user+password; при 2FA — session_token из панели "
                   "«Интеграции» (логин на портале выполняет человек)")
    method = (args.get("method") or "").strip()
    if not method:
        return err("нужен method Zabbix (problem.get, trigger.get, host.get, item.set, ...)")
    allow = sec.get("allowed_methods") or []
    if allow and method not in allow:
        return err("метод %s не в zabbix.allowed_methods" % method)
    try:
        auth = _zabbix_login(ctx, sec)
    except Exception as ex:
        return err(str(ex))
    body = {"jsonrpc": "2.0", "method": method,
            "params": H.resolve_secrets(ctx, args.get("params") or {}), "id": 1}
    amode = auth.get("auth_mode") or "body"
    if auth["mode"] in ("api_token", "session_token") and amode == "bearer":
        # Zabbix 6.4+: JWT только в заголовке, поле auth игнорируется
        headers = {"Content-Type": "application/json",
                   "Authorization": "Bearer " + auth["value"]}
    elif auth["mode"] in ("api_token", "session_token"):
        # Zabbix 5.x/6.0: поле auth; часть сборок (6.0-6.2) хочет заголовок —
        # для этого auth_mode="header" (шлём и то, и другое, API это допускает)
        body["auth"] = auth["value"]
        headers = {"Content-Type": "application/json"}
        if amode == "header":
            headers["Authorization"] = "Bearer " + auth["value"]
    else:
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + auth["value"]}
    try:
        r = H._request(ctx, "POST", url, headers=headers, json_body=body, ssl_section="zabbix",
                       timeout=args.get("timeout") or sec.get("timeout"))
    except Exception as ex:
        return err(H.mask_secrets(ctx, "zabbix: %s" % ex))
    out = H._shape_result(ctx, r, args)
    data = r["json"] if isinstance(r["json"], dict) else {}
    if isinstance(data.get("error"), dict):
        out["zabbix_error"] = data["error"]
        return json.dumps({"ok": False, "error": "zabbix: %s" % data["error"].get("message"),
                           **out}, ensure_ascii=False)
    if r["status"] >= 400:
        return json.dumps({"ok": False, "error": "zabbix HTTP %s" % r["status"], **out},
                          ensure_ascii=False)
    return ok(**out)


# -------------------------------------------------------------- ITCRM -----

def itcrm_request(ctx, args: dict) -> str:
    """Универсальная обёртка ITCRM (swagger ещё не выдан): base из config.itcrm + path."""
    sec = H._section(ctx, "itcrm")
    base, base_notes = normalize_api_base((sec.get("base_url") or sec.get("url") or ""))
    if not base:
        return err("конфиг не задан: itcrm — укажите itcrm.base_url (КОРЕНЬ системы, "
                   "без пути к странице) и токен, если нужен. "
                   "После получения swagger появятся typed-операции.")
    path = str(args.get("path") or "")
    if not path:
        return err("нужен path (относительный путь API ITCRM, например /api/v1/tasks)")
    if not path.startswith("/"):
        path = "/" + path
    headers = dict(sec.get("headers") or {})
    if sec.get("token"):
        headers.setdefault("Authorization", "Bearer {{itcrm_token}}")
    method = str(args.get("method", "GET")).upper()
    try:
        r = H._request(ctx, method, base + path, headers=headers, ssl_section="itcrm",
                       params=args.get("params"), json_body=args.get("json"),
                       timeout=args.get("timeout"))
    except Exception as ex:
        return err(H.mask_secrets(ctx, "itcrm: %s" % ex))
    out = H._shape_result(ctx, r, args)
    if base_notes:
        out["base_url_normalized"] = base_notes
    if r["status"] >= 400:
        return json.dumps({"ok": False, "error": "ITCRM HTTP %s" % r["status"], **out},
                          ensure_ascii=False)
    bad = json_expect_error(ctx, r)          # P0-2 b для ITCRM
    if bad:
        return json.dumps({"ok": False, "error": "ITCRM: %s" % bad, **out},
                          ensure_ascii=False)
    return ok(**out)



# ------------------------------------------------- integration_call (0.9.18) -

def _integ_section(ctx, name: str) -> dict:
    """Секция интеграции: integrations.<name> (0.9.18, из БД) либо секция верха.

    0.9.18 P0-FIX (senior alfa rest#30, live-repro): ctx = dict {"cfg": AgentConfig}
    (agent_loop), а НЕ dataclass — getattr(ctx, "integrations") секцию не находил,
    и integration_call ВСЕГДА отвечал «не настроена». Секция живёт на cfg.
    Тихая неудача -> {} (дальше — человекочитаемая ошибка «не настроена»).
    """
    try:
        _cfgx = ctx.get("cfg") if isinstance(ctx, dict) else ctx
        ints = getattr(_cfgx, "integrations", None) or {}
        if isinstance(ints, dict):
            sec = ints.get(name)
            if isinstance(sec, dict) and sec:
                return sec
    except Exception:  # noqa: BLE001
        pass
    try:
        sec = H._section(ctx, name)
        return sec if isinstance(sec, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def integration_call(ctx, args: dict) -> str:
    """0.9.18 P-INT: вызов ЛЮБОЙ интеграции, настроенной человеком в БД.

    args: name, method, path, body(json|str), params, headers, timeout.
    СЕКРЕТОВ В ARGS НЕТ и быть не может: логин/пароль/токен читаются ВНУТРИ из
    секции `integrations.<name>` (app_settings, DPAPI at-rest) и подставляются
    в заголовки здесь же. Значение пароля НЕ приходит от модели, НЕ возвращается
    в ответе и маскируется H.mask_secrets на всех путях вывода.

    Отличие от http_request: URL собирать не надо — берём base_url секции и
    относительный path (как itcrm_request), а учётные данные — из БД, а не из
    config.http.secrets.
    """
    import base64
    name = str((args or {}).get("name") or "").strip().lower()
    if not name:
        return err("нужен name интеграции (например 'gitlab'); настроенные — "
                   "вкладка «Настройки» → «Интеграции»")
    if not _INTEG_NAME_RE_OK(name):
        return err("некорректное имя интеграции: %r (a-z0-9_, 2..32)" % name)
    sec = _integ_section(ctx, name)
    if not isinstance(sec, dict) or not sec:
        return err("интеграция '%s' не настроена: добавьте её в настройках "
                   "(integrations.%s.base_url + логин/пароль или токен)" % (name, name))
    raw_base = (sec.get("base_url") or sec.get("url") or "").strip()
    base, base_notes = normalize_api_base(raw_base)
    if not base:
        return err("конфиг не задан: %s — укажите base_url (КОРЕНЬ системы, "
                   "без пути к странице)" % name)
    path = str(args.get("path") or "")
    if not path:
        return err("нужен path (относительный путь API, например /api/v4/projects)")
    if not path.startswith("/"):
        path = "/" + path
    method = str(args.get("method", "GET")).upper()
    headers = dict(sec.get("headers") or {})
    # --- учётные данные: ТОЛЬКО из секции БД, наружу не отдаём ---------------
    if sec.get("token") or sec.get("pat") or sec.get("api_key"):
        tok = str(sec.get("token") or sec.get("pat") or sec.get("api_key"))
        hdr_name = str(sec.get("token_header") or "Authorization")
        prefix = str(sec.get("token_prefix") or "Bearer")
        headers[hdr_name] = (prefix + " " + tok).strip()
    elif sec.get("username") or sec.get("user"):
        user = str(sec.get("username") or sec.get("user") or "")
        pwd = str(sec.get("password") or sec.get("passwd") or sec.get("pwd") or "")
        if user or pwd:
            b64 = base64.b64encode(("%s:%s" % (user, pwd)).encode("utf-8")).decode("ascii")
            headers["Authorization"] = "Basic " + b64
    try:
        r = H._request(ctx, method, base + path, headers=headers,
                       params=args.get("params"), json_body=args.get("json"),
                       body=args.get("body"), timeout=args.get("timeout"))
    except Exception as ex:
        return err(H.mask_secrets(ctx, "%s: %s" % (name, ex)))
    out = H._shape_result(ctx, r, args)
    out["integration"] = name
    if base_notes:
        out["base_url_normalized"] = base_notes
    if r["status"] >= 400:
        return json.dumps({"ok": False, "error": "%s HTTP %s" % (name, r["status"]),
                           **out}, ensure_ascii=False)
    return ok(**out)
