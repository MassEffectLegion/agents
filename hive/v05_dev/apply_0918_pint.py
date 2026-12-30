# -*- coding: utf-8 -*-
"""apply_0918_pint.py — 0.9.18 P-INT: интеграции в БД (произвольные имена).

ТЗ 0.9.18 P-INT (мастер 40e8a200_0918_apply_master.md, раздел P-INT):
  * v05_dev/kg_settings.py — INTEGRATIONS (L72) был кортежем из 4 имён = БЛОКЕР
    «любых интеграций». Стало: 4 legacy остаются КАК БЫЛИ (нулевая регрессия
    для jira_*/zabbix_*/itcrm_*/confluence_* alias'ов), новые имена живут в
    секции app_settings `integrations.<name>.*`; get_view() рисует и те, и
    другие; set_integration() принимает произвольное имя (regex ^[a-z0-9_]{2,32}$);
    НОВЫЙ remove_integration() (legacy-4 удалить нельзя — их читают alias'ы).
  * hive_agent/config.py — +поле integrations: dict + чтение в from_dict.
  * hive_agent/tools/http_api_tools.py — НОВЫЙ инструмент integration_call
    (name, method, path, body, params): секция берётся из БД, пароль/токен
    подставляются ВНУТРИ инструмента (НЕ из args модели) => значение не попадает
    ни в аргументы вызова, ни в ответ, ни в лог.
  * hive_agent/tools/__init__.py — регистрация integration_call в _CALLABLES.
  * hive_agent/tools.json — схема integration_call (у модели НЕТ поля password).
  * ui/agent.js — SETTINGS_INTEG_NAMES (L816) был const-списком = второй блокер.
    Стало: список = что вернул бэкэнд; кнопка «＋ Добавить» + «× Удалить».
  * agent_tab.py — JsApi integration_add / integration_remove (мост к kg_settings).

СЕКРЕТЫ: DPAPI уже есть в settings_store (is_secret_key L83: password/token/
*_password/*_token -> protect/unprotect АВТОМАТИЧЕСКИ при save_config_dict).
Свой шифр НЕ изобретаем; в скрипт/отчёт значения не попадают.

ЧТО НЕ ВХОДИТ (граница честности, см. FINAL.md):
  * per-integration SSL (ssl_section=name) НЕ включён: H._request получает
    ssl_section из args (как http_request) — неизвестная секция в policy может
    дать отказ; это отдельный пункт, не блокирует функциональность.
  * миграция 4 legacy-секций в integrations.* НЕ выполняется (fallback на
    cfg[name] покрывает; мастер допускает fallback).

Семантика (эталон v05_dev/apply_c3_p3_v0917.py, он же в apply_0918_pvis.py):
  bytes -> детект EOL (CRLF/LF) -> LF-норм -> fail-closed: ВСЕ якоря РОВНО 1
  (count != 1 -> print FAIL + return 2, файл НЕ тронут) -> replace -> возврат
  EOL -> .tmp -> os.replace. Печать: OK <file> <n> hunk(s) applied (EOL=...).

Запуск:
  python apply_0918_pint.py --dry-run
  python apply_0918_pint.py [путь_к_дереву]        # default 5ed01204_0917_work
Порядок прогона 0.9.18: pint -> pvis -> pmcp -> pskills -> pcfg -> ver.
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.dirname(HERE)                       # ...\5ed01204_0918_work
DEFAULT_ROOT = os.path.join(os.path.dirname(WORK), "5ed01204_0917_work")

# ========================= v05_dev/kg_settings.py ========================= #
# Hunk 1: блокер №1 — константный кортеж INTEGRATIONS (L72).
KG_INTEG_ANCHOR = r'''INTEGRATIONS = ("jira", "confluence", "itcrm", "zabbix")   # «жиры\конфлюенс\itcrm» + имеющийся zabbix
_URL_RE = re.compile(r"^https?://[^\s]+$", re.I)
'''

KG_INTEG_REPL = r'''INTEGRATIONS = ("jira", "confluence", "itcrm", "zabbix")   # «жиры\конфлюенс\itcrm» + имеющийся zabbix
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
'''

# Hunk 2: get_view() — цикл по константному кортежу (L255-257).
KG_VIEW_ANCHOR = r'''        integ = {}
        for name in INTEGRATIONS:
            block = _get_path(cfg, name, {}) or {}
'''

KG_VIEW_REPL = r'''        integ = {}
        # 0.9.18 P-INT: имена динамические (legacy 4 + integrations.<name> из БД).
        # Блок: cfg[name] (legacy) либо cfg["integrations"][name] (произвольная).
        for name in dynamic_integrations(cfg):
            block = _get_path(cfg, name, {}) or {}
            if not block:
                block = _get_path(cfg, "%s.%s" % (INTEGRATIONS_PREFIX, name), {}) or {}
'''

# Hunk 3: set_integration() — валидация «только 4 имени» (L740-744).
KG_SET_ANCHOR = r'''    def set_integration(self, name: str, *, url: str | None = None, user: str | None = None,
                        password: str | None = None, token: str | None = None) -> dict:
        if name not in INTEGRATIONS:
            raise SettingsError(f"неизвестная интеграция '{name}' (есть {', '.join(INTEGRATIONS)})")
        cur = dict(_get_path(self.effective(), name, {}) or {})
'''

KG_SET_REPL = r'''    def set_integration(self, name: str, *, url: str | None = None, user: str | None = None,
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
'''

# Hunk 4: запись черновика + НОВЫЙ remove_integration (после set_integration).
KG_OVR_ANCHOR = r'''        self.overrides[name] = cur
        return {"integration": name, "url": cur.get("url", ""), "user": cur.get("user", ""),
                "password_set": bool(cur.get("password")), "token_set": bool(cur.get("token"))}
'''

KG_OVR_REPL = r'''        # 0.9.18 P-INT: legacy -> overrides[name]; произвольная -> overrides[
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
'''

# ============================ hive_agent/config.py ======================== #
# Hunk 5: dataclass AgentConfig — поля только 4 фикс. секций (L140).
CFG_DC_ANCHOR = r'''    # v0.4.1 (9686f513, P0-3): Confluence (техдоки). base_url + token | username+password
    confluence: dict = field(default_factory=dict)
'''

CFG_DC_REPL = r'''    # v0.4.1 (9686f513, P0-3): Confluence (техдоки). base_url + token | username+password
    confluence: dict = field(default_factory=dict)
    # 0.9.18 P-INT (HTQ a2b42ef8): произвольные интеграции из app_settings
    # (integrations.<name>.*). Значения-секреты приходят уже DPAPI-unprotected
    # (settings_store.is_secret_key), в лог/вывод НЕ пишутся.
    integrations: dict = field(default_factory=dict)
'''

# Hunk 6: from_dict — чтение секции.
CFG_FD_ANCHOR = r'''        c.confluence = cfg.get("confluence", {}) or {}
'''

CFG_FD_REPL = r'''        c.confluence = cfg.get("confluence", {}) or {}
        # 0.9.18 P-INT: секция произвольных интеграций (app_settings / dump)
        _ints = cfg.get("integrations", {}) or {}
        c.integrations = {str(k): (v if isinstance(v, dict) else {})
                          for k, v in _ints.items()} if isinstance(_ints, dict) else {}
'''

# =================== hive_agent/tools/http_api_tools.py =================== #
# Hunk 7: confirm-политика — новый инструмент = write (спрашиваем на не-GET).
HAT_CONFIRM_ANCHOR = r'''    "http_request": "write", "zabbix_api": "write", "itcrm_request": "write",
'''

HAT_CONFIRM_REPL = r'''    "http_request": "write", "zabbix_api": "write", "itcrm_request": "write",
    # 0.9.18 P-INT: произвольная интеграция — read без вопроса, write с вопросом
    "integration_call": "write",
'''

# Hunk 8: сам инструмент — в конец файла (после itcrm_request).
HAT_TAIL_ANCHOR = r'''    bad = json_expect_error(ctx, r)          # P0-2 b для ITCRM
    if bad:
        return json.dumps({"ok": False, "error": "ITCRM: %s" % bad, **out},
                          ensure_ascii=False)
    return ok(**out)
'''

HAT_TAIL_REPL = HAT_TAIL_ANCHOR + r'''


# ------------------------------------------------- integration_call (0.9.18) -

def _integ_section(ctx, name: str) -> dict:
    """Секция интеграции: integrations.<name> (0.9.18, из БД) либо секция верха.

    Тихая неудача -> {} (дальше — человекочитаемая ошибка «не настроена»).
    """
    try:
        ints = getattr(ctx, "integrations", None) or {}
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
'''

# Hunk 9: мини-валидатор имени (в том же файле, рядом с normalize_api_base).
HAT_NAME_ANCHOR = r'''def _safe_url(ctx, r) -> str:
'''

HAT_NAME_REPL = r'''def _INTEG_NAME_RE_OK(name: str) -> bool:
    """0.9.18 P-INT: имя интеграции = [a-z0-9_]{2,32} (тот же контракт, что в
    v05_dev/kg_settings.py::_INTEG_NAME_RE — дублируем намеренно: пакет
    hive_agent НЕ должен импортировать v05_dev)."""
    import re as _re
    return bool(_re.match(r"^[a-z0-9_]{2,32}$", str(name or "")))


def _safe_url(ctx, r) -> str:
'''

# ====================== hive_agent/tools/__init__.py ====================== #
# Hunk 10: регистрация в _CALLABLES.
TOOLS_REG_ANCHOR = r'''    "itcrm_request": http_api_tools.itcrm_request,
'''

TOOLS_REG_REPL = r'''    "itcrm_request": http_api_tools.itcrm_request,
    # 0.9.18 P-INT (HTQ a2b42ef8): произвольные интеграции из app_settings
    "integration_call": http_api_tools.integration_call,
'''

# ========================= hive_agent/tools.json ========================== #
# Hunk 11: схема нового инструмента (вставляем ПЕРВЫМ элементом массива —
# порядок для registry() не значим, а якорь начала файла гарантированно 1-й).
TOOLS_JSON_ANCHOR = r'''[
  {
    "type": "function",
    "function": {
      "name": "read_local_file_chunked",
'''

TOOLS_JSON_REPL = r'''[
  {
    "type": "function",
    "function": {
      "name": "integration_call",
      "description": "0.9.18: вызвать API ЛЮБОЙ интеграции, настроенной человеком (gitlab, почта, внутренний REST — что угодно). Адрес и доступ берутся из настроек по имени: ПАРОЛЬ/ТОКЕН ПЕРЕДАВАТЬ НЕЛЬЗЯ и не нужно — их подставляет система. args: name, method, path, params, body.",
      "parameters": {
        "type": "object",
        "properties": {
          "name": {
            "type": "string",
            "description": "имя интеграции как в настройках (a-z0-9_, 2..32), например gitlab"
          },
          "method": {
            "type": "string",
            "description": "HTTP-метод (GET по умолчанию); не-GET спрашивает подтверждение человека"
          },
          "path": {
            "type": "string",
            "description": "относительный путь API, например /api/v4/projects (base_url брать из настроек НЕ нужно)"
          },
          "params": {
            "type": "object",
            "description": "query-параметры"
          },
          "body": {
            "type": "object",
            "description": "тело JSON-запроса (для POST/PUT/PATCH)"
          },
          "timeout": {
            "type": "integer",
            "description": "таймаут запроса, сек (опц.)"
          }
        },
        "required": [
          "name",
          "path"
        ]
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "read_local_file_chunked",
'''

# ============================== ui/agent.js =============================== #
# Hunk 12: блокер №2 — константный список имён (L816).
JS_NAMES_ANCHOR = r'''  const SETTINGS_INTEG_NAMES = ["jira", "confluence", "itcrm", "zabbix"];
'''

JS_NAMES_REPL = r'''  // 0.9.18 P-INT (HTQ a2b42ef8): имена БОЛЬШЕ не зашиты — берём из view бэкэнда
  // (settings_view().integrations = legacy-4 + произвольные из app_settings).
  // LEGACY4 — только чтобы не предлагать «× Удалить» для них (alias-инструменты).
  const SETTINGS_LEGACY_NAMES = ["jira", "confluence", "itcrm", "zabbix"];
  let SETTINGS_INTEG_NAMES = SETTINGS_LEGACY_NAMES.slice();
'''

# Hunk 13: рендер по динамическому списку.
JS_RENDER_ANCHOR = r'''  function renderIntegrations(integ) {
    const box = $("set-integrations");
    if (!box) return;
    box.innerHTML = "";
    SETTINGS_INTEG_NAMES.forEach((name) => {
      const blk = integ[name] || {};
'''

JS_RENDER_REPL = r'''  function renderIntegrations(integ) {
    const box = $("set-integrations");
    if (!box) return;
    box.innerHTML = "";
    integ = integ || {};
    // 0.9.18 P-INT: список = что вернул бэкэнд (legacy + произвольные).
    const names = Object.keys(integ).length ? Object.keys(integ) : SETTINGS_LEGACY_NAMES.slice();
    SETTINGS_INTEG_NAMES = names.slice();
    names.forEach((name) => {
      const blk = integ[name] || {};
'''

# Hunk 14: кнопка «× Удалить» в каждой строке + «＋ Добавить интеграцию» внизу.
JS_TAIL_ANCHOR = r'''      row.querySelector(".set-integ-url").value = blk.url || "";
      row.querySelector(".set-integ-user").value = blk.user || "";
    });
  }
'''

JS_TAIL_REPL = r'''      row.querySelector(".set-integ-url").value = blk.url || "";
      row.querySelector(".set-integ-user").value = blk.user || "";
      // 0.9.18 P-INT: удаление произвольной интеграции (legacy-4 — нельзя).
      if (SETTINGS_LEGACY_NAMES.indexOf(name) < 0) {
        const del = document.createElement("button");
        del.type = "button";
        del.className = "btn-ghost";
        del.textContent = "× Удалить";
        del.title = "Удалить интеграцию из настроек (БД)";
        del.addEventListener("click", () => integrationRemove(name));
        row.appendChild(del);
      }
    });
    // 0.9.18 P-INT: добавление произвольной интеграции.
    const addRow = document.createElement("div");
    addRow.className = "set-integ-row";
    addRow.innerHTML = '<h4>Новая интеграция</h4>' +
      '<label>Имя <input id="set-integ-new" type="text" placeholder="a-z0-9_, 2..32 (например gitlab)"></label>' +
      '<button id="set-integ-add" class="btn-secondary" type="button">＋ Добавить интеграцию</button>' +
      ' <span id="set-integ-add-hint" class="hint"></span>';
    box.appendChild(addRow);
    const addBtn = $("set-integ-add");
    if (addBtn) addBtn.addEventListener("click", () => {
      const inp = $("set-integ-new");
      const hint = $("set-integ-add-hint");
      const nm = ((inp && inp.value) || "").trim().toLowerCase();
      if (!/^[a-z0-9_]{2,32}$/.test(nm)) {
        if (hint) { hint.textContent = "имя: только a-z0-9_ длиной 2..32"; }
        return;
      }
      const fn = api().integration_add;
      if (!fn) {
        if (hint) { hint.textContent = "метод integration_add ещё не добавлен бэкендом (0.9.18 P-INT)"; }
        return;
      }
      fn(nm).then((r) => {
        if (!r || !r.ok) { if (hint) { hint.textContent = (r && r.error) || "не добавлено"; } return; }
        if (inp) inp.value = "";
        if (hint) hint.textContent = "✓ добавлена: " + nm + " — заполните URL/логин/пароль и «Сохранить»";
        loadSettingsView();
      }).catch((e) => { if (hint) { hint.textContent = "integration_add: " + e; } });
    });
  }

  // 0.9.18 P-INT: удаление произвольной интеграции (подтверждение человека).
  function integrationRemove(name) {
    if (!window.confirm("Удалить интеграцию «" + name + "» из настроек?")) return;
    const fn = api().integration_remove;
    if (!fn) { setSettingsStatus("integration_remove: метод ещё не добавлен бэкендом (0.9.18 P-INT)", true); return; }
    fn(name).then((r) => {
      if (!r || !r.ok) { setSettingsStatus((r && r.error) || "не удалено", true); return; }
      setSettingsStatus("✓ интеграция «" + name + "» удалена — нажмите «Сохранить»");
      loadSettingsView();
    }).catch((e) => setSettingsStatus("integration_remove: " + e, true));
  }
'''

# ============================== agent_tab.py ============================== #
# Hunk 15: JsApi-мост integration_add / integration_remove (перед _JS_METHODS).
AT_JSAPI_ANCHOR = r'''    return res


_JS_METHODS = {
'''

AT_JSAPI_REPL = r'''    return res


# --------------------------------------------------------------------------- #
# 0.9.18 P-INT (HTQ a2b42ef8): произвольные интеграции — мост к kg_settings.
# Пароль/токен здесь НЕ принимаются: их человек вводит в маскированное поле
# строки интеграции (прежний канал collectIntegChanges -> settings_apply), а
# сюда приходит только ИМЯ (добавить/удалить секцию).
# --------------------------------------------------------------------------- #
def _js_integration_add(self, name=""):
    """Создать (черновик) произвольную интеграцию: integrations.<name>."""
    try:
        svc = _v05_settings_svc(self)
        res = svc.set_integration(str(name or ""), url="")
        _v05_cache(self).pop("settings", None)
        return {"ok": True, "integration": res.get("integration"),
                "key": res.get("key", ""), "dirty": sorted(svc.overrides.keys())}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def _js_integration_remove(self, name=""):
    """Удалить произвольную интеграцию (черновик). Legacy-4 бэкенд не отдаст."""
    try:
        svc = _v05_settings_svc(self)
        res = svc.remove_integration(str(name or ""))
        _v05_cache(self).pop("settings", None)
        return {"ok": True, "removed": res.get("removed"),
                "remaining": res.get("remaining", []),
                "dirty": sorted(svc.overrides.keys())}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


_JS_METHODS = {
'''

# Hunk 16: регистрация в реестре JsApi.
AT_REG_ANCHOR = r'''    "skills_dir_open": _js_skills_dir_open,
}
'''

AT_REG_REPL = r'''    "skills_dir_open": _js_skills_dir_open,
    # 0.9.18 P-INT (HTQ a2b42ef8): произвольные интеграции из UI
    "integration_add": _js_integration_add,
    "integration_remove": _js_integration_remove,
}
'''

HUNKS = [
    (os.path.join("v05_dev", "kg_settings.py"), KG_INTEG_ANCHOR, KG_INTEG_REPL),
    (os.path.join("v05_dev", "kg_settings.py"), KG_VIEW_ANCHOR, KG_VIEW_REPL),
    (os.path.join("v05_dev", "kg_settings.py"), KG_SET_ANCHOR, KG_SET_REPL),
    (os.path.join("v05_dev", "kg_settings.py"), KG_OVR_ANCHOR, KG_OVR_REPL),
    (os.path.join("hive_agent", "config.py"), CFG_DC_ANCHOR, CFG_DC_REPL),
    (os.path.join("hive_agent", "config.py"), CFG_FD_ANCHOR, CFG_FD_REPL),
    (os.path.join("hive_agent", "tools", "http_api_tools.py"), HAT_CONFIRM_ANCHOR, HAT_CONFIRM_REPL),
    (os.path.join("hive_agent", "tools", "http_api_tools.py"), HAT_NAME_ANCHOR, HAT_NAME_REPL),
    (os.path.join("hive_agent", "tools", "http_api_tools.py"), HAT_TAIL_ANCHOR, HAT_TAIL_REPL),
    (os.path.join("hive_agent", "tools", "__init__.py"), TOOLS_REG_ANCHOR, TOOLS_REG_REPL),
    (os.path.join("hive_agent", "tools.json"), TOOLS_JSON_ANCHOR, TOOLS_JSON_REPL),
    (os.path.join("ui", "agent.js"), JS_NAMES_ANCHOR, JS_NAMES_REPL),
    (os.path.join("ui", "agent.js"), JS_RENDER_ANCHOR, JS_RENDER_REPL),
    (os.path.join("ui", "agent.js"), JS_TAIL_ANCHOR, JS_TAIL_REPL),
    (os.path.join("agent_tab.py"), AT_JSAPI_ANCHOR, AT_JSAPI_REPL),
    (os.path.join("agent_tab.py"), AT_REG_ANCHOR, AT_REG_REPL),
]


def _read(path):
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    return raw, eol, raw.decode("utf-8").replace("\r\n", "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="0.9.18 P-INT: интеграции в БД (fail-closed apply)")
    ap.add_argument("root", nargs="?", default=DEFAULT_ROOT,
                    help="дерево 0.9.17 (default: %s)" % DEFAULT_ROOT)
    ap.add_argument("--dry-run", action="store_true",
                    help="только сверка якорей и показ хунков, без записи")
    a = ap.parse_args(argv)
    root = a.root

    by_file = {}
    for rel, anchor, repl in HUNKS:
        by_file.setdefault(rel, []).append((anchor, repl))

    # ---- FAIL-CLOSED: сначала сверяем ВСЕ якоря, потом пишем ----
    plans = []
    for rel, hunks in by_file.items():
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            print("FAIL нет файла: %s" % rel)
            return 2
        raw, eol, text = _read(path)
        for i, (anchor, repl) in enumerate(hunks, 1):
            n = text.count(anchor)
            if n != 1:
                print("FAIL %s hunk#%d: anchor count=%d (ожидалось 1)"
                      % (rel.replace(os.sep, "/"), i, n))
                return 2
        plans.append((rel, path, eol, text, hunks))

    if a.dry_run:
        for rel, path, eol, text, hunks in plans:
            print("DRY %s: %d hunk(s), EOL=%s"
                  % (rel.replace(os.sep, "/"), len(hunks),
                     "CRLF" if eol == "\r\n" else "LF"))
            for i, (anchor, repl) in enumerate(hunks, 1):
                print("  hunk#%d: anchor %d строк(и) -> repl %d строк(и)"
                      % (i, anchor.count("\n"), repl.count("\n")))
        print("DRY OK P-INT: %d hunk(s) в %d файл(ах), запись НЕ выполнена"
              % (len(HUNKS), len(plans)))
        return 0

    # ---- запись: LF-норм -> replace -> возврат EOL -> .tmp -> os.replace ----
    for rel, path, eol, text, hunks in plans:
        new = text
        for anchor, repl in hunks:
            new = new.replace(anchor, repl, 1)
        out = new.replace("\n", eol).encode("utf-8")
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(out)
        os.replace(tmp, path)
        print("OK %s %d hunk(s) applied (EOL=%s)"
              % (rel.replace(os.sep, "/"), len(hunks),
                 "CRLF" if eol == "\r\n" else "LF"))
    print("OK P-INT applied: %d hunk(s)" % len(HUNKS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
