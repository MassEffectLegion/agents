# -*- coding: utf-8 -*-
"""creds_tools.py — v0.4.4 (646a286d): безопасная настройка доступов агентом.

Зачем. Пользователь ставит задачу агенту, агент упирается в «нет доступа к
Jira/Zabbix/Confluence/ITCRM» и отправляет человека «настроить конфиги». При этом
панель ввода кредитов в UI ЕСТЬ (вкладка «Интеграции»), но агент о ней не знает и
сам записать кред нечем: await_human(kind=secret) возвращает значение В КОНТЕКСТ
МОДЕЛИ — то есть пароль утёк бы в историю сессии и в логи провайдера LLM.

Здесь — схема «разделить записать и увидеть»:

  credential_status()  → что настроено (маски/длины), что не хватает, где в UI
  credential_setup()   → значение спрашивается у человека ЧЕРЕЗ UI-МОДАЛКУ
                         (ctx['cred_write'] провайдер харнеса) и пишется НАПРЯМУЮ
                         в config.json харнесом; агент получает ТОЛЬКО
                         {section, field, ok, len, sha8, masked} — само значение
                         ему не возвращается и в store/лог не попадает
  credential_check()   → живая проверка (config_selfcheck probe) + что чинить

Правила ИБ (fail-closed):
 * без провайдера ctx['cred_write'] (tkinter-fallback/старый UI) — честный отказ с
   инструкцией, как ввести вручную; НИКАКОЙ имитации записи;
 * имена секций/полей — только из белого списка;
 * значение не пишется в ответ инструмента, в события, в store, в лог;
 * в ответе допускается только маска mask_secret(value) и sha256[:8].
"""
from __future__ import annotations

import hashlib

from ._common import err, get_cfg, ok

__all__ = ["credential_status", "credential_setup", "credential_check", "CRED_MAP"]

# section -> {поле: описание для человека, что должно получиться в UI}
CRED_MAP = {
    "jira": {
        "ui": "вкладка «Интеграции» → блок Jira",
        "fields": {
            "base_url": ("не секрет", "корень системы, например https://pm.example.com"),
            "token": ("секрет", "Bearer-токен или PAT"),
            "username": ("не секрет", "логин, если вход по логину/паролю"),
            "password": ("секрет", "пароль SSO (если Basic)"),
        },
        "min": ("base_url",),
    },
    "zabbix": {
        "ui": "вкладка «Интеграции» → блок Zabbix",
        "fields": {
            "url": ("не секрет", "адрес API, например http://zabbix.local/api_jsonrpc.php"),
            "api_token": ("секрет", "сервисный токен Zabbix"),
            "session_token": ("секрет", "токен сессии после ручного логина с 2FA"),
            "user": ("не секрет", "логин (если вход по логину/паролю)"),
            "password": ("секрет", "пароль (если вход по логину/паролю)"),
        },
        "min": ("url",),
    },
    "confluence": {
        "ui": "вкладка «Интеграции» → блок Confluence",
        "fields": {
            "base_url": ("не секрет", "корень, например https://confluence.example.com"),
            "token": ("секрет", "PAT Confluence (токен Jira НЕ подходит)"),
            "username": ("не секрет", "логин SSO (если username+password)"),
            "password": ("секрет", "пароль SSO"),
        },
        "min": ("base_url",),
    },
    "itcrm": {
        "ui": "вкладка «Интеграции» → блок ITCRM",
        "fields": {
            "base_url": ("не секрет", "корень API ITCRM"),
            "token": ("секрет", "Bearer-токен"),
        },
        "min": ("base_url",),
    },
}
SECRETISH = {"token", "password", "api_token", "session_token", "pat"}

# Поля, без которых интеграция считается «не настроена» (для подсказки человеку)
_LABEL = {"jira": "Jira", "zabbix": "Zabbix", "confluence": "Confluence", "itcrm": "ITCRM"}


def _mask(v) -> str:
    s = "" if v is None else str(v)
    if not s:
        return "<нет>"
    if s.lower().startswith("sk-"):
        return "sk-****(len=%d)" % len(s)
    return "****(len=%d,sha8=%s)" % (len(s), hashlib.sha256(s.encode("utf-8")).hexdigest()[:8])


def _section_state(name: str, sec: dict) -> dict:
    meta = CRED_MAP[name]
    have, missing, secret_present = [], [], []
    for f, kind in meta["fields"].items():
        v = (sec or {}).get(f)
        if v not in (None, "", [], {}):
            have.append(f)
            if f in SECRETISH:
                secret_present.append(f)
        else:
            missing.append(f)
    needed = [f for f in meta["min"] if not (sec or {}).get(f)]
    return {"section": name, "label": _LABEL[name], "ui": meta["ui"],
            "configured": bool(sec), "usable": not needed,
            "blocked_on": needed, "fields_set": have,
            "fields_missing": missing,
            "secret_fields_set": {f: _mask((sec or {}).get(f)) for f in secret_present}}


def credential_status(ctx: dict, args: dict | None = None) -> str:
    """Что настроено для интеграций, чего не хватает и где это вводится. Секретов не показывает."""
    cfg = get_cfg(ctx) or {}
    out = []
    for name in CRED_MAP:
        sec = getattr(cfg, name, None)
        if sec is None and isinstance(cfg, dict):
            sec = cfg.get(name) or {}
        out.append(_section_state(name, sec or {}))
    # http-секреты ({{имя}}) — только имена
    http = getattr(cfg, "http", None)
    if http is None and isinstance(cfg, dict):
        http = cfg.get("http") or {}
    secrets = sorted(((http or {}).get("secrets") or {}).keys())
    hosts = (http or {}).get("allowed_hosts") or []
    env = getattr(cfg, "env", None)
    if env is None and isinstance(cfg, dict):
        env = cfg.get("env") or {}
    blocked = [s["label"] for s in out if not s["usable"]]
    return ok(
        integrations=out,
        http_secret_names=secrets,
        http_allowed_hosts=hosts,
        http_hosts_open=(not hosts),
        env_names=sorted((env or {}).keys()),
        blocked_on=blocked,
        how_to_fix=("Если blocked_on непусто — НЕ пытайся угадать/запросить пароль в чате. "
                    "Позови человека на вкладку «Интеграции» (та же вкладка «Агент» в hive) "
                    "или используй credential_setup: значение вводится в маскированное поле UI "
                    "и пишется в config.json МИМО контекста модели."
                    if blocked else
                    "Все интеграции имеют минимум полей; для живой проверки — credential_check "
                    "или config_selfcheck(probe=true)."),
    )


def credential_setup(ctx: dict, args: dict | None = None) -> str:
    """Запросить кред у человека и записать его в config.json БЕЗ прохода через контекст.

    args: section (jira|zabbix|confluence|itcrm), fields: {имя_поля: "подпись в диалоге"}
    Значения возвращаются только как маски. Это ЕДИНСТВЕННЫЙ разрешённый способ
    настроить доступы, не заставляя человека править конфиг руками.
    """
    args = args or {}
    section = str(args.get("section") or "").strip().lower()
    if section not in CRED_MAP:
        return err("section должен быть одним из: %s" % ", ".join(sorted(CRED_MAP)))
    meta = CRED_MAP[section]
    fields = args.get("fields")
    if not isinstance(fields, dict) or not fields:
        return err("нужен fields: {\"token\": \"какой токен и где взять\"} (1..6 полей)")
    if len(fields) > 6:
        return err("слишком пакетный запрос: не больше 6 полей за раз")
    bad = [f for f in fields if f not in meta["fields"]]
    if bad:
        return err("неизвестные поля %s для %s; разрешены: %s"
                   % (bad, section, ", ".join(sorted(meta["fields"]))))

    writer = (ctx or {}).get("cred_write")
    if not callable(writer):
        return err(
            "в этой сборке нет канала безопасной записи кредитов (cred_write не подключён): "
            "агент не может записать доступ сам. Попроси человека ввести значения вручную — "
            "вкладка «Интеграции» (%s). НИКОГДА не проси пароль в чате: он попадёт в "
            "контекст модели и в логи провайдера." % meta["ui"],
            reason="no_cred_write_channel")

    written, declined, failed = [], [], []
    for field, label in fields.items():
        kind = "secret" if field in SECRETISH else "input"
        q = "%s / %s: %s" % (_LABEL[section], field, str(label or meta["fields"][field][1]))
        try:
            res = writer(section=section, field=field, question=q[:600],
                         kind=kind, value=fields.get(field + "__value"))
        except Exception as e:  # noqa: BLE001
            failed.append({"field": field, "error": str(e)[:200]})
            continue
        if not isinstance(res, dict):
            res = {"ok": bool(res)}
        if res.get("ok"):
            written.append({"field": field, "masked": res.get("masked") or _mask(res.get("value")),
                            "len": res.get("len"), "sha8": res.get("sha8"),
                            "is_secret": kind == "secret"})
        elif res.get("reason") in ("declined", "timeout", "empty"):
            declined.append({"field": field, "reason": res.get("reason")})
        else:
            failed.append({"field": field, "error": str(res.get("error") or "не удалось записать")[:200]})

    note = ("значения записаны в config.json напрямую харнесом; ты их НЕ видел и не "
            "воспроизводи по памяти — используй инструменты интеграций, они подставят креды сами. "
            "Применение — со следующего запуска агента (перезапуск задачи не требует перезапуска "
            "приложения, если статус ниже says applies=now)."
            if written else
            "ничего не записано: человек отклонил/не ответил либо ошибка — не повторяй "
            "настойчиво, предложи ввести значения на вкладке «Интеграции»")
    applies = (ctx or {}).get("cred_applies") or "next_run"
    if written:
        # state_after НЕ возвращаем: запись шла в config.json, а AgentConfig
        # пересобирается при следующем запуске задачи — врать про «уже видно» нельзя,
        # поэтому честно отдаём applies (now|next_run).
        return ok(section=section, written=written, declined=declined, failed=failed,
                  applies=applies, note=note)
    return err("запись не выполнена (declined=%s failed=%s)" % (
        [d["field"] for d in declined], [f["field"] for f in failed]),
        section=section, declined=declined, failed=failed, note=note)


def credential_check(ctx: dict, args: dict | None = None) -> str:
    """Живая проверка доступов (без секретов): делегирует config_selfcheck(probe=true)."""
    call = (ctx or {}).get("call_tool")
    if not callable(call):
        # прямой импорт — тот же пакет инструментов
        try:
            from .selfcheck_tool import config_selfcheck
        except Exception as e:  # noqa: BLE001
            return err("config_selfcheck недоступен: %s" % e)
        return config_selfcheck(ctx, {"probe": True})
    return call("config_selfcheck", {"probe": True})
