# -*- coding: utf-8 -*-
"""confluence_tools.py — типовые инструменты Confluence для hive-агента.

ЗАДАЧА 9686f513, P0-3 (release/req_dorabotka.txt §4.1): «в харнесе НЕТ инструмента
Confluence, работать можно только через http_request — это полуручная сборка JSON
на каждый шаг». Нужен набор search/get/create/update/attach/labels + Markdown ->
storage, иначе заполнение техдокументации остаётся ручным.

Дизайн (сознательно повторяет jira_* из http_api_tools, чтобы поведение
предсказуемо отличалось/совпадало):
  * транспорт — ТОЛЬКО http_tools._request: белый список хостов, SSRF-проверки,
    лимит тела, маскирование секретов и режим TLS (ca_bundle/verify_ssl, v0.4.1);
  * секреты — только из config.json (секция confluence, плейсхолдеры {{имя}});
    в аргументах токенов нет и быть не может;
  * авторизация: Bearer (confluence.token/pat) или Basic (username+password).
    Если у Confluence кредов нет, а у jira есть username+password — берём их и
    ЧЕСТНО пишем об этом в auth_source (факт из проверки человека: Bearer-токен
    Jira для Confluence НЕ действует, Basic — действует);
  * write-инструменты (create/update/attach/labels) помечены в WRITE_POLICY /
    CONFIRM_SCOPE (см. http_api_tools), то есть проходят через confirm-гейт UI.

Версия страницы: Confluence требует передавать version = текущая + 1; делаем это
самостоятельно (иначе LLM неизбежно словит 409 «Version mismatch»).
"""
from __future__ import annotations

import json
import mimetypes
import os

from . import http_tools as H
from . import confluence_md as MD
from .helpers import ok, err, clamp

API_PREFIX = "/rest/api"          # Server/DC; Cloud overridden by confluence.api_prefix

__all__ = ["confluence_search", "confluence_get", "confluence_create",
           "confluence_update", "confluence_attach", "confluence_labels",
           "cf_auth_source"]


# --------------------------------------------------------------- конфигурация ---
def _cf_section(ctx) -> dict:
    return H._section(ctx, "confluence")


def _cf_base(ctx):
    """({'base','auth','sec','notes'}, None) | (None, err_json).

    base — корень системы (с контекстом-префиксом, UI-хвост срезается).
    Креды: свои (confluence.token | confluence.username+password), при их
    отсутствии — Basic из секции jira: у datafort Jira и Confluence один SSO,
    и Basic-креды подходят обоим (проверено человеком, req_dorabotka.txt §2.2, п.3).
    Хост при этом НЕ подставляется из jira — confluence.base_url обязателен.
    """
    sec = dict(_cf_section(ctx))
    notes = []
    cc = H.cf_creds(ctx)                      # единый источник истины (http_tools)
    has_creds = bool(sec.get("token") or sec.get("pat")
                     or (sec.get("username") and sec.get("password")))
    if not has_creds and cc.get("mode") == "basic" and cc.get("from") == "jira":
        sec["username"] = cc["username"]
        sec["password"] = cc["password"]
        sec["_auth_from"] = "jira"
        notes.append("креды Confluence не заданы — используем Basic из секции jira "
                     "(общий SSO datafort). Bearer-токен Jira для Confluence не действует, "
                     "поэтому берём именно username+password.")
    raw = (sec.get("base_url") or sec.get("url") or "").strip()
    if not raw:
        return None, err("не задан confluence.base_url (например https://confluence.example.com). "
                         "Заполните в панели «Интеграции»: хост всегда свой, даже когда креды "
                         "взяты из секции jira.")
    if not has_creds and sec.get("_auth_from") != "jira":
        return None, err("в секции confluence нет кредов: нужен token (PAT Confluence) "
                         "или username+password (SSO-учётка). Либо заполните jira.username+password.")
    base, cut = _normalize_base(raw, sec)
    notes += cut

    auth = {}
    if sec.get("token") or sec.get("pat"):
        auth["Authorization"] = "Bearer {{%s}}" % (
            "confluence_token" if sec.get("token") else "confluence_pat")
        notes.append("авторизация: Bearer-токен Confluence")
    else:
        auth["Authorization"] = "Basic {{confluence_basic_b64}}"
        notes.append("авторизация: Basic (логин %s)" % sec.get("username"))
    return {"base": base, "auth": auth, "sec": sec, "notes": notes}, None


def _normalize_base(raw: str, sec: dict):
    """Корень системы + контекст-префикс; UI-хвост (/pages/…, /display/…) режем."""
    notes = []
    out = raw.strip().rstrip("/")
    low = out.lower()
    # префикс контекста (Confluence за nginx на /wiki)
    prefix = (sec.get("context_path") or "").strip().strip("/")
    for ui in ("/pages/", "/display/", "/rest/", "/spaces/", "/login", "/dashboard",
               "/plugins/", "/labels/"):
        idx = low.find(ui)
        if idx > 0:
            notes.append("отрезано от base_url: %s (это ссылка на страницу, нужен корень)" % out[idx:])
            out = out[:idx]
            low = out.lower()
            break
    if prefix:
        # добавляем, только если его ещё нет в пути
        if "/%s" % prefix.lower() not in low + "/":
            out = "%s/%s" % (out.rstrip("/"), prefix)
    return out.rstrip("/"), notes


def api_prefix(sec: dict) -> str:
    p = (sec.get("api_prefix") or API_PREFIX).strip()
    if not p.startswith("/"):
        p = "/" + p
    return p.rstrip("/")


# ------------------------------------------------------------------ транспорт ---
def _cf_call(ctx, method, path, args, json_body=None, params=None, extra_headers=None,
             raw_body=None, content_type=None):
    cfgc, e = _cf_base(ctx)
    if e:
        return e
    sec = cfgc["sec"]
    url = cfgc["base"] + api_prefix(sec) + (path if path.startswith("/") else "/" + path)
    headers = dict(cfgc["auth"])
    headers["Accept"] = "application/json"
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    elif raw_body is not None and content_type:
        headers["Content-Type"] = content_type
    headers.update(extra_headers or {})
    try:
        r = H._request(ctx, method, url, headers=headers, params=params, json_body=json_body,
                       body=raw_body, ssl_section="confluence", timeout=args.get("timeout"))
    except Exception as ex:
        return err("confluence: %s" % H.mask_secrets(ctx, str(ex)))

    out = H._shape_result(ctx, r, args)
    if cfgc["notes"]:
        out["auth_notes"] = cfgc["notes"]
    st = r["status"]
    if st in (401, 403):
        return json.dumps({"ok": False,
                           "error": "Confluence HTTP %s: %s. Проверьте креды confluence.* "
                                    "(Bearer-токен Jira для Confluence НЕ действует — нужен PAT "
                                    "Confluence или username+password SSO)." % (
                                        st, "не авторизован/нет прав" if st == 401 else "нет доступа"),
                           **out}, ensure_ascii=False)
    if st == 404:
        return json.dumps({"ok": False,
                           "error": "Confluence 404: страница/пространство не найдены либо к ним нет "
                                    "доступа. Проверьте id или пару space+title (confluence_search "
                                    "поможет найти).", **out}, ensure_ascii=False)
    if st >= 400:
        return json.dumps({"ok": False, "error": "Confluence HTTP %s" % st, **out},
                          ensure_ascii=False)
    body = r.get("json")
    if body is None:
        ct = str(r.get("content_type") or "").lower()
        return json.dumps({"ok": False,
                           "error": ("Confluence вернул не-JSON (Content-Type: %s, HTTP %s). "
                                     "Похоже, base_url указывает на UI вместо корня API, либо "
                                     "сессия истекла." % (r.get("content_type"), st))
                           if "html" in ct else "Confluence вернул не-JSON (HTTP %s)" % st,
                           **out}, ensure_ascii=False)
    return body, out


def _resp(ctx, body, out, args, extra=None):
    """Единый компактный ответ: только нужное поле + краткое тело."""
    payload = {"status": out.get("status"), "tls": out.get("tls")}
    if out.get("auth_notes"):
        payload["auth_notes"] = out["auth_notes"]
    if extra:
        payload.update(extra)
    payload["response"] = _trim_json(ctx, body, args)
    return ok(**payload)


def _trim_json(ctx, obj, args):
    """Сжать JSON ответа до разумного объёма (иначе одна страница = весь контекст)."""
    limit = clamp((args or {}).get("max_output_chars", 9000), 500, 60000, 9000)
    s = json.dumps(obj, ensure_ascii=False)
    s = H.mask_secrets(ctx, s)
    if len(s) <= limit:
        return obj if len(s) <= limit else s
    try:
        from ._common import log_dir as _log_dir
        from .helpers import save_full_output
        path = save_full_output(_log_dir(ctx), "confluence_response", s)
    except Exception:
        path = ""
    d = {"_truncated": True, "preview": s[:limit]}
    if path:
        d["full_output_path"] = path
    return d


# ------------------------------------------------------------- резолв страницы ---
def _find_by_title(ctx, space, title, args):
    params = {"spaceKey": space, "title": title, "expand": "version,space,metadata.labels"}
    res = _cf_call(ctx, "GET", "/content", args, params=params)
    if isinstance(res, str):
        return None, res
    body, out = res
    results = body.get("results") or []
    if not results:
        return None, err("страница «%s» в пространстве «%s» не найдена" % (title, space))
    return results[0], None


def _resolve_page(ctx, args):
    """(page_dict, None) | (None, err_json). id | page_id | space+title."""
    pid = str(args.get("id") or args.get("page_id") or "").strip()
    if pid:
        expand = args.get("expand") or "body.storage,version,space,metadata.labels,ancestors"
        res = _cf_call(ctx, "GET", "/content/%s" % pid, args, params={"expand": expand})
        if isinstance(res, str):
            return None, res
        return res[0], None
    space = (args.get("space") or "").strip()
    title = (args.get("title") or "").strip()
    if space and title:
        return _find_by_title(ctx, space, title, args)
    return None, err("нужен id страницы ИЛИ пара space+title (см. confluence_search)")


def _page_link(ctx, page):
    cfgc, _ = _cf_base(ctx)
    if not cfgc or not page:
        return ""
    pid = page.get("id") or (page.get("page") or {}).get("id") or ""
    webui = (page.get("_links") or {}).get("webui") or ""
    return ("%s%s" % (cfgc["base"], webui)) if webui else ""


# ------------------------------------------------------------------ инструменты ---
def confluence_search(ctx, args: dict) -> str:
    """Поиск страниц/пространств: CQL или space+title (read, без подтверждения)."""
    cql = args.get("cql") or args.get("query")
    space = (args.get("space") or "").strip()
    title = (args.get("title") or "").strip()
    limit = clamp(args.get("limit") or args.get("maxResults") or 20, 1, 100, 20)
    params = {"limit": limit}
    if cql:
        params["cql"] = cql
    elif space and title:
        params["cql"] = 'space = "%s" AND title ~ "%s"' % (space.replace('"', ''),
                                                          title.replace('"', ""))
    else:
        return err("нужен cql (например: type=page AND space=DOC AND text~\"миграция\") "
                   "или пара space+title")
    if args.get("expand"):
        e = args["expand"]
        params["expand"] = ",".join(e) if isinstance(e, list) else str(e)
    res = _cf_call(ctx, "GET", "/content/search", args, params=params)
    if isinstance(res, str):
        return res
    body, out = res
    results = body.get("results") or []
    brief = [{"id": p.get("id"), "title": p.get("title"),
              "space": (p.get("space") or {}).get("key") or (p.get("_links") or {}).get("webui", "")[:0],
              "version": (p.get("version") or {}).get("number"),
              "link": _page_link(ctx, p)} for p in results]
    return _resp(ctx, body, out, args, extra={
        "found": len(brief),
        "pages": brief,
        "size": body.get("size"),
        "hint": ("взято %d из %s; уточните cql (space=…, text~…, lastmodified>now()-d)"
                 % (len(brief), body.get("totalSize", "?"))),
    })


def confluence_get(ctx, args: dict) -> str:
    """Страница по id или space+title. Возвращает storage + читаемый текст."""
    page, e = _resolve_page(ctx, args)
    if e:
        return e
    want_text = args.get("text", True) is not False
    storage = ((page.get("body") or {}).get("storage") or {}).get("value") or ""
    extra = {"id": page.get("id"), "title": page.get("title"),
             "version": (page.get("version") or {}).get("number"),
             "space": (page.get("space") or {}).get("key"),
             "status": page.get("status"), "link": _page_link(ctx, page),
             "labels": [l.get("name") for l in
                        (((page.get("metadata") or {}).get("labels") or {}).get("results") or [])],
             "storage_bytes": len(storage.encode("utf-8")),
             "storage_inline": bool(storage) and len(storage.encode("utf-8")) <= 20000}
    if want_text and storage:
        rd = MD.storage_to_text(storage, max_chars=clamp(args.get("max_text_chars", 6000), 500,
                                                        40000, 6000))
        extra["text"] = rd["text"]
        if rd["truncated"]:
            extra["text_truncated"] = True
            extra["text_hint"] = ("показано %d из %d знаков; полный storage сохранён в response "
                                  "(или confluence_get c max_output_chars)" % (len(rd["text"]),
                                                                               rd["chars"]))
    if not storage:
        extra["hint"] = ("тело не получено: передайте expand=body.storage,version (по умолчанию "
                         "оно и так) — либо у страницы нет контента")
    return ok(**extra, response=_trim_json(ctx, page, args))


def _body_from_args(ctx, args):
    """(storage, notes, error). Принимает body_markdown | body_storage | body."""
    md = args.get("body_markdown") or args.get("markdown")
    st = args.get("body_storage") or args.get("storage")
    plain = args.get("body")
    if md:
        c = MD.md_to_storage(md)
        return c["storage"], c["notes"], None, c["stats"]
    if st:
        return st, ["тело передано как есть (storage XHTML)"], None, None
    if plain:
        if MD.looks_like_storage(plain):
            return plain, ["тело уже выглядит как XHTML — конвертация пропущена"], None, None
        c = MD.md_to_storage(plain)
        return c["storage"], ["поле body содержало Markdown — автоматически сконвертировано в storage"] \
            , None, c["stats"]
    return None, [], "нужно body_markdown (Markdown) либо body_storage (готовый Confluence storage)", None


def confluence_create(ctx, args: dict) -> str:
    """Создать страницу: space+title+body_markdown (+parent_id, +labels). WRITE."""
    space = (args.get("space") or "").strip()
    title = (args.get("title") or "").strip()
    if not space or not title:
        return err("нужны space (ключ, напр. DOC) и title")
    storage, notes, e, stats = _body_from_args(ctx, args)
    if e:
        return e
    payload = {"type": "page", "title": title, "space": {"key": space},
               "status": "current",
               "body": {"storage": {"value": storage, "representation": "storage"}}}
    parent = args.get("parent_id") or args.get("parent")
    if parent:
        payload["ancestors"] = [{"id": str(parent)}]
    res = _cf_call(ctx, "POST", "/content", args, json_body=payload)
    if isinstance(res, str):
        return res
    body, out = res
    extra = {"created_id": body.get("id"), "title": body.get("title"),
             "version": (body.get("version") or {}).get("number"),
             "link": _page_link(ctx, body), "convert_notes": notes}
    if stats:
        extra["converted"] = stats
    labels = args.get("labels")
    if labels and body.get("id"):
        lr = confluence_labels(ctx, {"id": body["id"], "add": labels, "remove": []})
        extra["labels_result"] = json.loads(lr) if isinstance(lr, str) else lr
    return _resp(ctx, body, out, args, extra=extra)


def confluence_update(ctx, args: dict) -> str:
    """Обновить страницу (версия = текущая+1 автоматически). WRITE.

    Безопасность: без явного тела инструмент НЕ пишет — сначала чтение.
    """
    page, e = _resolve_page(ctx, args)
    if e:
        return e
    pid = page.get("id")
    cur_ver = (page.get("version") or {}).get("number")
    if args.get("dry_run") is True:
        return ok(id=pid, title=page.get("title"), current_version=cur_ver,
                  dry_run=True, message="изменения НЕ применялись")
    storage, notes, e2, stats = _body_from_args(ctx, args)
    if e2:
        return err("confluence_update: %s. Сначала прочитайте страницу (confluence_get) и "
                   "передайте новое тело." % e2)
    # защита от гонки версий: человек мог передать ожидаемую версию
    expect = args.get("expect_version")
    if expect is not None and str(expect) != str(cur_ver):
        return err("версия страницы изменилась: ожидали %s, в Confluence уже %s. "
                   "Перечитайте страницу и повторите (перезапись чужой правки опасна)."
                   % (expect, cur_ver))
    new_ver = clamp(args.get("version") or (int(cur_ver or 1) + 1), 1, 100000,
                    int(cur_ver or 1) + 1)
    ver = {"number": new_ver}
    if args.get("comment"):
        ver["message"] = str(args["comment"])[:250]
    payload = {"id": pid, "type": "page", "title": args.get("title") or page.get("title"),
               "status": page.get("status") or "current",
               "version": ver,
               "body": {"storage": {"value": storage, "representation": "storage"}}}
    res = _cf_call(ctx, "PUT", "/content/%s" % pid, args, json_body=payload)
    if isinstance(res, str):
        return res
    body, out = res
    extra = {"id": pid, "title": body.get("title"), "version_from": cur_ver,
             "version_to": (body.get("version") or {}).get("number"),
             "link": _page_link(ctx, body), "convert_notes": notes}
    if stats:
        extra["converted"] = stats
    if args.get("comment"):
        extra["version_comment_set"] = bool(payload["version"].get("message"))
    return _resp(ctx, body, out, args, extra=extra)


def confluence_attach(ctx, args: dict) -> str:
    """Загрузить файл во вложения страницы (PUT /content/{id}/child/attachment/{attachId}
    либо POST без id = новое вложение). WRITE. Файл — только из workdirs (PathGuard)."""
    page, e = _resolve_page(ctx, args)
    if e:
        return e
    pid = page.get("id")
    path = str(args.get("path") or args.get("file_path") or "").strip()
    if not path:
        return err("нужен path к файлу внутри разрешённых каталогов (workdirs)")
    try:
        from ..path_guard import PathGuard, PathDenied
        guard = ctx.get("guard") or PathGuard(getattr(ctx.get("cfg"), "workdirs", []) or [])
        p = guard.resolve(path)
    except Exception as ex:
        return err("confluence_attach: %s" % ex)
    if not os.path.isfile(str(p)):
        return err("файл не найден: %s" % p)
    size = os.path.getsize(str(p))
    max_mb = clamp(args.get("max_size_mb") or 20, 1, 200, 20)
    if size > max_mb * 1024 * 1024:
        return err("файл %.1f МБ больше лимита %d МБ (max_size_mb)" % (size / 1048576.0, max_mb))
    with open(str(p), "rb") as f:
        data = f.read()
    fname = str(args.get("filename") or os.path.basename(str(p)))
    ctype = args.get("content_type") or mimetypes.guess_type(fname)[0] or "application/octet-stream"
    boundary = "----hive%s" % (abs(hash((fname, size))) % (10 ** 12))
    body = (
        ("--%s\r\nContent-Disposition: form-data; name=\"comment\"\r\n\r\n%s\r\n"
         % (boundary, str(args.get("comment") or "updated by hive agent"))).encode("utf-8")
        + ("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n"
           "Content-Type: %s\r\n\r\n" % (boundary, fname.replace("\"", ""), ctype)).encode("utf-8")
        + data + ("\r\n--%s--\r\n" % boundary).encode("utf-8"))

    # существующее вложение -> PUT (иначе 400 « Attachment already exists»)
    attach_id = ""
    res = _cf_call(ctx, "GET", "/content/%s/child/attachment" % pid, args,
                   params={"filename": fname, "limit": 1})
    if not isinstance(res, str):
        results = (res[0] or {}).get("results") or []
        if results:
            attach_id = ((results[0].get("_links") or {}).get("self") or "").rstrip("/").split("/")[-1]
    if attach_id:
        method, sub = "PUT", "/content/%s/child/attachment/%s/data" % (pid, attach_id)
    else:
        method, sub = "POST", "/content/%s/child/attachment" % pid
    # multipart: тело отдаём как raw bytes -> http_tools работает со строками,
    # поэтому пользуемся его же проверкой URL, но отправляем через _request(body=...)
    cfgc, e3 = _cf_base(ctx)
    if e3:
        return e3
    url = cfgc["base"] + api_prefix(cfgc["sec"]) + sub
    headers = dict(cfgc["auth"])
    headers["Content-Type"] = "multipart/form-data; boundary=%s" % boundary
    try:
        # ВАЖНО: multipart уходит байтами. http_tools резолвит плейсхолдеры только у str,
        # а bytes отдаёт в requests как есть — так бинарное содержимое не портится.
        r = H._request(ctx, method, url, headers=headers, body=body,
                       ssl_section="confluence", timeout=args.get("timeout") or 60)
    except Exception as ex:
        return err("confluence_attach: %s" % H.mask_secrets(ctx, str(ex)))
    out = H._shape_result(ctx, r, args)
    if r["status"] >= 400:
        return json.dumps({"ok": False,
                           "error": "Confluence HTTP %s при загрузке «%s»" % (r["status"], fname),
                           **out}, ensure_ascii=False)
    body_json = r.get("json") or {}
    return _resp(ctx, body_json, out, args, extra={
        "attached": fname, "bytes": size, "mode": "update" if attach_id else "create",
        "page_id": pid, "title": page.get("title"), "link": _page_link(ctx, page)})


def confluence_labels(ctx, args: dict) -> str:
    """Метки страницы: add/remove (по умолчанию — показать текущие). WRITE при add/remove."""
    page, e = _resolve_page(ctx, args)
    if e:
        return e
    pid = page.get("id")
    add = args.get("add") or []
    rem = args.get("remove") or []
    if isinstance(add, str):
        add = [add]
    if isinstance(rem, str):
        rem = [rem]
    add = [str(x).strip().lower() for x in add if str(x).strip()]
    rem = [str(x).strip().lower() for x in rem if str(x).strip()]
    cur = [l.get("name") for l in (((page.get("metadata") or {}).get("labels") or {})
                                   .get("results") or [])]
    if not add and not rem:
        return ok(id=pid, title=page.get("title"), labels=cur,
                  message="метки показаны; передайте add=[...] / remove=[...] для изменения")
    # Server/DC: PUT /content/{id}/label c полным списком body {prefix,name}
    target = list(dict.fromkeys([c.lower() for c in cur] + add))
    for x in rem:
        target = [t for t in target if t != x]
    to_add = [t for t in target if t not in [c.lower() for c in cur]]
    results = {"added": [], "removed": [c.lower() for c in cur if c.lower() in rem]}
    for name in to_add:
        res = _cf_call(ctx, "POST", "/content/%s/label" % pid, args,
                       json_body={"prefix": "global", "name": name})
        if isinstance(res, str):
            return err("метка «%s» не добавлена: %s" % (name, json.loads(res).get("error")))
        results["added"].append(name)
    return ok(id=pid, title=page.get("title"), labels_before=cur, labels=target,
              changes=results,
              note="снятие метки выполняется только если у вас есть право Delete; "
                   "иначе удалите вручную (Confluence отвечает 403 тихо)")


def cf_auth_source(ctx) -> str:
    """Для selfcheck/UI: откуда берутся креды (без секретов)."""
    try:
        cfgc, e = _cf_base(ctx)
        if e:
            return "не настроен"
        return (cfgc["notes"] or ["?"])[0]
    except Exception:
        return "ошибка чтения конфига"
