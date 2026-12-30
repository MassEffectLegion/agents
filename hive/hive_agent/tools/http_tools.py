# -*- coding: utf-8 -*-
"""hive_agent/tools/http_tools.py — HTTP/Jira/Zabbix/ITCRM-инструменты (v0.3.2, f89fbdcb).

GO человека (HR 098082b1, 14.12): «Го на создание инструментов и v0.3.2; все URI и секреты
потом будут предоставлены агенту или в конфигурации заданы. На работе нельзя устанавливать
доп-компоненты Python — агент должен использовать Python и библиотеки из exe».
Поэтому: только stdlib + requests (уже упакован в exe через db_api_tools), НИКАКИХ новых
pip-зависимостей.

Инструменты:
  http_request   — универсальный REST (любой внутренний API: Jira/Zabbix/ITCRM/GitLab);
  api_dry_run    — предпросмотр запроса БЕЗ отправки (секреты замаскированы);
  jira_search / jira_get / jira_create / jira_transition / jira_comment;
  zabbix_api     — JSON-RPC 2.0 (API token или user.login, кэш сессии);
  itcrm_request  — generic-обёртка (база из config.itcrm, swagger ещё не выдан).

Безопасность (обещано в анализе f89fbdcb_tools_analysis_jira_zabbix_itcrm.md):
  1. Секреты ТОЛЬКО из config.json (секция http.secrets и доменные секции). В аргументах
     инструментов — плейсхолдеры {{имя}} / "secret:<имя>", они подставляются здесь же и
     НИКОГДА не попадают в вывод (маскируются mask_secrets).
  2. Белый список хостов http.allowed_hosts (маски/домены). Пусто = «разрешено всё»,
     но link-local/метаданные облака закрыты всегда, loopback — по allow_loopback.
  3. Лимит тела ответа (http.max_response_bytes, default 2 МБ) + таймаут + ограничение
     вывода в контекст (обрезка с сохранением полного тела в logs/).
  4. Write-операции (не-GET) требуют подтверждения пользователя — см. needs_confirmation().
  5. Редиректы: по умолчанию НЕ переходим; при follow_redirects хост проверяется заново.

Контракт: fn(ctx: dict, args: dict) -> str(JSON). Исключений наружу не бросаем.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import threading
import time

from .helpers import ok, err, clamp, save_full_output

import requests

__all__ = [
    "http_request", "api_dry_run",
    "jira_search", "jira_get", "jira_create", "jira_transition", "jira_comment",
    "zabbix_api", "itcrm_request",
    "needs_confirmation", "WRITE_POLICY",
    "resolve_secrets", "mask_secrets", "check_url",
]

# ---------------------------------------------------------------- базовое ---

READ_METHODS = {"GET", "HEAD", "OPTIONS"}
DEFAULT_TIMEOUT = 20
MAX_TIMEOUT = 180
DEFAULT_MAX_BYTES = 2 * 1024 * 1024          # 2 МБ тела ответа
CONTEXT_TEXT_LIMIT = 12000                    # сколько текста уйдёт в контекст LLM
SECRET_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.\-]{1,64})\s*\}\}")

# Закрытые всегда (SSRF-lite): метаданные облака, 0-сеть, link-local v6
_ALWAYS_DENY_NETS = [
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("fe80::/10"),
]
_LOOPBACK_NETS = [ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128")]

_login_cache: dict = {}
_login_lock = threading.Lock()


def _http_section(ctx) -> dict:
    cfg = ctx.get("cfg")
    sec = getattr(cfg, "http", None) or {}
    return sec if isinstance(sec, dict) else {}


def _section(ctx, name) -> dict:
    cfg = ctx.get("cfg")
    sec = getattr(cfg, name, None) or {}
    if isinstance(sec, dict) and sec:
        return sec
    # fallback: cfg.agent.<name> (человек может положить вложенно в agent)
    agent = getattr(cfg, "agent", None) or {}
    if isinstance(agent, dict):
        sub = agent.get(name)
        if isinstance(sub, dict):
            return sub
    return {}


def cf_creds(ctx) -> dict:
    """(v0.4.1, 9686f513 P0-3) Креды Confluence: свои или Basic из jira (общий SSO datafort).

    Единый источник истины: используют и _secrets() (сборка {{confluence_basic_b64}}),
    и confluence_tools._cf_base() (выбор заголовка). Разъезд этих двух мест =
    запрос с литералом «Basic {{confluence_basic_b64}}» и 401 вместо работы.
    Возвращает {} если кредов нет вообще.
    """
    c = _section(ctx, "confluence")
    if c.get("token") or c.get("pat"):
        return {"mode": "bearer"}
    if c.get("username") and c.get("password"):
        return {"mode": "basic", "username": c.get("username"), "password": c.get("password")}
    j = _section(ctx, "jira")
    if j.get("username") and j.get("password"):
        return {"mode": "basic", "username": j.get("username"), "password": j.get("password"),
                "from": "jira"}
    return {}


def _secrets(ctx) -> dict:
    """Именованные секреты: http.secrets + секретные поля доменных секций."""
    out = {}
    s = _http_section(ctx).get("secrets")
    if isinstance(s, dict):
        for k, v in s.items():
            if v:
                out[str(k)] = str(v)
    # доменные секции: то, что явно похоже на секрет
    for name, keys in (("jira", ("token", "pat", "password")),
                       ("zabbix", ("password", "api_token", "token",
                                   "session_token")),
                       ("itcrm", ("token", "api_key", "password")),
                       # v0.4.1 (9686f513 P0-3): Confluence
                       ("confluence", ("token", "pat", "password"))):
        sec = _section(ctx, name)
        for k in keys:
            v = sec.get(k)
            if v:
                out.setdefault("%s_%s" % (name, k), str(v))
    # Jira basic-auth: базовый64(логин:пароль) — собирается здесь, наружу не печатается
    j = _section(ctx, "jira")
    if j.get("username") and j.get("password"):
        import base64
        out.setdefault("jira_basic_b64", base64.b64encode(
            ("%s:%s" % (j.get("username"), j.get("password"))).encode()).decode())
    # v0.4.1 (9686f513 P0-3): Confluence Basic — через единый cf_creds() (свои креды
    # либо Basic из jira, общий SSO datafort). Значение считается секретом и маскируется.
    cc = cf_creds(ctx)
    if cc.get("mode") == "basic":
        import base64
        out.setdefault("confluence_basic_b64", base64.b64encode(
            ("%s:%s" % (cc.get("username"), cc.get("password"))).encode()).decode())
    return out


def resolve_secrets(ctx, value):
    """Подставить {{имя}} / 'secret:<имя>' из конфига. Рекурсивно по dict/list/str."""
    secrets = _secrets(ctx)
    if not secrets:
        return value

    def sub_str(s: str):
        hit = [None]

        def _repl(m):
            key = m.group(1)
            if key in secrets:
                hit = secrets[key]
                return secrets[key]
            return m.group(0)

        out = SECRET_PLACEHOLDER_RE.sub(_repl, s)
        if out.startswith("secret:"):
            key = out[len("secret:"):].strip()
            if key in secrets:
                return secrets[key]
        return out

    if isinstance(value, str):
        return sub_str(value)
    if isinstance(value, list):
        return [resolve_secrets(ctx, v) for v in value]
    if isinstance(value, dict):
        return {k: resolve_secrets(ctx, v) for k, v in value.items()}
    return value


def mask_secrets(ctx, text) -> str:
    """Заменить значения секретов на маски. Длинные секреты — целиком, короткие (>=6)."""
    s = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, default=str)
    for k, v in _secrets(ctx).items():
        if not v or len(v) < 6:
            continue
        s = s.replace(v, "****(%s)" % k)
    # на всякий случай — Bearer-заголовки и ключи вида sk-...
    s = re.sub(r"(Bearer\s+)[A-Za-z0-9._\-]{6,}", r"\1****", s)
    s = re.sub(r"(sk-)[A-Za-z0-9]{6,}", r"\1****", s)
    return s


def _derived_hosts(ctx) -> list:
    """0.9.14 п.В: при ПУСТОМ allowed_hosts дополнительно разрешать хосты
    настроенных интеграций (jira/zabbix/confluence/itcrm base_url + api_url) —
    интеграции работают из коробки, остальное — fail-closed."""
    out = []
    try:
        from urllib.parse import urlsplit
        cfg = ctx.get("cfg")
        cands = []
        for name in ("jira", "zabbix", "confluence", "itcrm"):
            sec = _section(ctx, name)
            for k in ("base_url", "url"):
                v = sec.get(k)
                if isinstance(v, str) and v.strip():
                    cands.append(v)
        au = getattr(cfg, "api_url", None) or (getattr(cfg, "api_base", None) if cfg else None)
        if isinstance(au, str) and au.strip():
            cands.append(au)
        for u in cands:
            try:
                h = (urlsplit(u.strip()).hostname or "").lower()
                if h:
                    out.append(h)
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return out


def host_allowed(ctx, host: str) -> bool:
    allowed = _http_section(ctx).get("allowed_hosts") or []
    host = (host or "").lower().strip()
    if not allowed:
        # 0.9.14 п.В: пусто = НЕ «разрешено всё» (fail-closed); compat-флаг
        # allow_all_hosts=true (ставится автоматически для старых конфигов)
        # + хосты настроенных интеграций.
        if bool(_http_section(ctx).get("allow_all_hosts", False)):
            return True
        return host in set(_derived_hosts(ctx))
    for pat in allowed:
        p = str(pat).lower().strip()
        if not p:
            continue
        if p.startswith("."):
            if host == p[1:] or host.endswith(p):
                return True
        elif p == host or ("*" in p and _glob(p, host)):
            return True
    return host in set(_derived_hosts(ctx))


def _glob(pat: str, host: str) -> bool:
    import fnmatch
    return fnmatch.fnmatchcase(host, pat)


def check_url(ctx, url: str):
    """(ok, url_or_None, error_text). Схема, хост, allowlist, SSRF-lite."""
    if not url or not isinstance(url, str):
        return False, None, "не задан url"
    u = url.strip()
    low = u.lower()
    if not (low.startswith("http://") or low.startswith("https://")):
        return False, None, "разрешены только схемы http/https (получено: %s)" % u[:60]
    try:
        from urllib.parse import urlsplit
        parts = urlsplit(u)
        host = (parts.hostname or "").lower()
    except Exception as e:
        return False, None, "не разобран url: %s" % e
    if not host:
        return False, None, "в url нет хоста: %s" % u[:60]
    if not host_allowed(ctx, host):
        return False, None, ("DENIED: хост %s не в белом списке (http.allowed_hosts). "
                             "Добавьте его в config.json -> http.allowed_hosts." % host)
    # IP-проверки (если хост — литеральный IP)
    try:
        ip = ipaddress.ip_address(host)
        for net in _ALWAYS_DENY_NETS:
            if ip in net:
                return False, None, "DENIED: запрещённая сеть %s (метаданные/служебная)" % net
        allow_lb = bool(_http_section(ctx).get("allow_loopback", False))
        if not allow_lb:
            for net in _LOOPBACK_NETS:
                if ip in net:
                    return False, None, ("DENIED: loopback-адрес закрыт по умолчанию "
                                         "(включите http.allow_loopback, если нужно)")
    except ValueError:
        pass  # доменное имя
    return True, u, ""


def _max_bytes(ctx) -> int:
    return clamp(_http_section(ctx).get("max_response_bytes", DEFAULT_MAX_BYTES),
                 1024, 50 * 1024 * 1024, DEFAULT_MAX_BYTES)


def _default_timeout(ctx) -> int:
    return clamp(_http_section(ctx).get("timeout", DEFAULT_TIMEOUT), 1, MAX_TIMEOUT, DEFAULT_TIMEOUT)


def _read_response(resp, max_bytes: int):
    """Прочитать тело с лимитом. -> (bytes, truncated)."""
    chunks, total = [], 0
    for chunk in resp.iter_content(chunk_size=65536):
        if not chunk:
            continue
        chunks.append(chunk)
        total += len(chunk)
        if total >= max_bytes:
            break
    data = b"".join(chunks)[:max_bytes]
    truncated = total >= max_bytes or (resp.raw.length_remaining not in (None, 0)
                                       and bool(getattr(resp.raw, "length_remaining", None)))
    return data, bool(truncated)


def _decode(data: bytes, charset: str):
    for enc in ([charset] if charset else []) + ["utf-8", "cp1251", "latin-1"]:
        try:
            return data.decode(enc)
        except Exception:
            continue
    return data.decode("utf-8", errors="replace")



# ------------------------------------------------------------- TLS (v0.4.1) ---
# 9686f513/P0-1: Zabbix-подобные внутренние стенды живут на самоподписанных/внутренних
# УЦ, и requests падал с CERTIFICATE_VERIFY_FAILED без какой-либо возможности повлиять:
# ключ verify_ssl в selfcheck упоминался как «плоский», но не был реализован.
# Порядок (от безопасного к аварийному):
#   1) ca_bundle из секции (zabbix/jira/itcrm) -> затем из http;   2) http.ca_bundle;
#   3) verify_ssl=false (только явное решение человека, помечается в ответе).
# По умолчанию verify_ssl=true: поведение прежних сборок не меняется.
_bundle_lock = threading.Lock()
_bundle_cache = {}


def _as_path_list(val):
    if not val:
        return []
    if isinstance(val, (list, tuple)):
        return [str(x).strip() for x in val if str(x).strip()]
    return [str(val).strip()] if str(val).strip() else []


def _ssl_options(ctx, section=None):
    """-> (verify: bool, ca_paths: list[str]) с учётом доменной секции и http.*."""
    http = _http_section(ctx)
    sec = _section(ctx, section) if section else {}

    def pick(key):
        if isinstance(sec, dict) and key in sec:
            return sec.get(key)
        if isinstance(http, dict) and key in http:
            return http.get(key)
        return None

    ca = _as_path_list(pick("ca_bundle")) or _as_path_list(pick("ca_file"))
    ver = pick("verify_ssl")
    verify = True if ver is None else bool(ver)
    return verify, ca


def _merged_ca_bundle(paths):
    """Собрать один PEM-бандл из нескольких файлов (requests verify= принимает только 1 путь)."""
    key = tuple(paths)
    with _bundle_lock:
        if key in _bundle_cache:
            return _bundle_cache[key]
        import tempfile
        parts = []
        for p in paths:
            try:
                with open(p, "rb") as f:
                    d = f.read()
            except OSError:
                continue
            if b"BEGIN CERTIFICATE" in d:
                parts.append(d)
        if not parts:
            return None
        fd, tmp = tempfile.mkstemp(prefix="hive-ca-", suffix=".pem")
        try:
            with os.fdopen(fd, "wb") as f:
                for d in parts:
                    f.write(d if d.endswith(b"\n") else d + b"\n")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        except OSError:
            return None
        _bundle_cache[key] = tmp
        return tmp


def _verify_arg(ctx, section=None):
    """-> (verify_for_requests, note) где note: '' | 'ca_bundle:<n>' | 'verify_ssl=false'."""
    verify, ca = _ssl_options(ctx, section)
    if not verify:
        return False, "verify_ssl=false"
    if ca:
        existing = [p for p in ca if os.path.isfile(p)]
        missing = [p for p in ca if not os.path.isfile(p)]
        if not existing:
            return True, "ca_bundle_missing:%s" % ",".join(missing)
        if len(existing) == 1 and not missing:
            return existing[0], "ca_bundle:1"
        merged = _merged_ca_bundle(existing)
        if merged:
            return merged, "ca_bundle:%d%s" % (len(existing), ("+missing:%d" % len(missing)) if missing else "")
        return existing[0], "ca_bundle:1(fallback)"
    return True, ""


def _request(ctx, method, url, headers=None, params=None, json_body=None,
             body=None, timeout=None, follow=None, max_bytes=None,
             ssl_section=None):
    """Низкий уровень: проверка URL -> запрос -> ограниченный ответ.

    -> dict(status, headers, text, json, bytes, truncated, url, redirected, tls)
    ssl_section - доменная секция конфига ('zabbix'/'jira'/'itcrm'), из которой
    берутся ca_bundle/verify_ssl (fallback на http.*). См. _ssl_options (v0.4.1).
    Бросает RuntimeError с человекочитаемым текстом.
    """
    ok_, url2, e = check_url(ctx, url)
    if not ok_:
        raise RuntimeError(e)
    method = (method or "GET").upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
        raise RuntimeError("неподдерживаемый метод: %s" % method)
    timeout = clamp(timeout or _default_timeout(ctx), 1, MAX_TIMEOUT, _default_timeout(ctx))
    max_bytes = max_bytes or _max_bytes(ctx)
    follow = bool(_http_section(ctx).get("follow_redirects", False)) if follow is None else bool(follow)
    verify_arg, tls_note = _verify_arg(ctx, ssl_section)
    hdrs = {str(k): str(v) for k, v in (resolve_secrets(ctx, headers) or {}).items()}
    qs = resolve_secrets(ctx, params) or None
    payload = resolve_secrets(ctx, json_body)
    raw_body = resolve_secrets(ctx, body) if isinstance(body, str) else body

    cur = url2
    redirects = 0
    session = requests.Session()
    while True:
        try:
            resp = session.request(method, cur, headers=hdrs, params=qs,
                                   json=payload if (payload is not None and raw_body is None) else None,
                                   data=raw_body if raw_body is not None else None,
                                   timeout=timeout, stream=True, allow_redirects=False,
                                   verify=verify_arg)
        except requests.exceptions.SSLError as ex:
            sec = ssl_section or 'http'
            raise RuntimeError(
                "TLS не пройден (%s: %s). Сервер использует внутреннюю/самоподписанную УЦ. "
                "Варианты: 1) %s.ca_bundle=<путь к корневому .crt/.pem> (предпочтительно, "
                "можно список - файлы объединяются); 2) %s.verify_ssl=false - ослабление, "
                "только по решению человека; 3) http.ca_bundle - общий для всех API. "
                "Текущий режим TLS: %s."
                % (type(ex).__name__, mask_secrets(ctx, str(ex))[:200], sec, sec, tls_note or 'verify_ssl=true'))
        except requests.exceptions.RequestException as ex:
            raise RuntimeError("HTTP-запрос не выполнен (%s): %s" % (type(ex).__name__, mask_secrets(ctx, str(ex))))
        if resp.status_code in (301, 302, 303, 307, 308) and follow and redirects < 3:
            loc = resp.headers.get("Location")
            if not loc:
                break
            from urllib.parse import urljoin
            nxt = urljoin(cur, loc)
            ok_n, nxt2, e_n = check_url(ctx, nxt)
            if not ok_n:
                raise RuntimeError("редирект запрещён: %s" % e_n)
            cur, redirects = nxt2, redirects + 1
            continue
        break

    ctype = resp.headers.get("Content-Type", "")
    charset = ""
    if "charset=" in ctype.lower():
        charset = ctype.lower().split("charset=")[-1].split(";")[0].strip()
    data, truncated = _read_response(resp, max_bytes)
    text = _decode(data, charset)
    parsed = None
    is_json = False
    if data:
        try:
            parsed = json.loads(text)
            is_json = True
        except Exception:
            is_json = False
    safe_headers = {k: mask_secrets(ctx, v) for k, v in dict(resp.headers).items()
                    if k.lower() not in ("set-cookie", "authorization")}
    return {
        "status": resp.status_code,
        "tls": tls_note or "verify_ssl=true",
        "url": cur,
        "redirects": redirects,
        "content_type": ctype,
        "bytes": len(data),
        "truncated": truncated,
        "headers": safe_headers,
        "json": parsed,
        "text": text if not is_json else None,
        "raw": data,
    }


def _shape_result(ctx, r, args):
    """Сжать ответ для контекста: JSON-суммаризация + сохранение полного тела в logs/."""
    out = {"status": r["status"], "url": r["url"], "content_type": r["content_type"],
           "bytes": r["bytes"], "truncated_body": r["truncated"], "headers": r["headers"]}
    if r.get("tls"):
        out["tls"] = r["tls"]
    limit = clamp(args.get("max_output_chars", CONTEXT_TEXT_LIMIT), 500, 60000, CONTEXT_TEXT_LIMIT)
    if r["json"] is not None:
        text = json.dumps(r["json"], ensure_ascii=False, indent=None)
    else:
        text = r["text"] or ""
    text = mask_secrets(ctx, text)
    if len(text) > limit:
        path = ""
        try:
            from ._common import log_dir as _log_dir
            path = save_full_output(_log_dir(ctx), "http_response", text)
        except Exception:
            try:
                path = save_full_output("logs", "http_response", text)
            except Exception:
                path = ""
        out["text"] = text[:limit]
        out["output_truncated"] = True
        if path:
            out["full_output_path"] = path
    else:
        out["text"] = text
    # тело целиком в файл workdir (по запросу save_to)
    if args.get("save_to"):
        try:
            from ..path_guard import PathGuard, PathDenied
            guard = PathGuard(getattr(ctx.get("cfg"), "workdirs", []) or [])
            p = guard.resolve(str(args["save_to"]))
            os.makedirs(os.path.dirname(str(p)) or ".", exist_ok=True)
            with open(str(p), "wb") as f:
                f.write(r["raw"])
            out["saved_to"] = str(p)
        except Exception as ex:
            out["save_error"] = str(ex)
    return out
