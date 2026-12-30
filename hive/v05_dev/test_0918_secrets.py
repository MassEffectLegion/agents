# -*- coding: utf-8 -*-
"""test_0918_secrets.py — ТЕСТ СЕКРЕТОВ для 0.9.18 P-INT (HTQ a2b42ef8).

ЧТО ПРОВЕРЯЕТ (по ТЗ 0.9.18, мастер 40e8a200_0918_apply_master.md):
  «создать интеграцию с паролем -> integration_call -> grep stdout/лог/контекст
    на значение пароля = 0 совпадений».

СЦЕНАРИЙ (реальный, без моков на путях секретов):
  1) временный каталог -> config.json + hive.db; интеграция `secprobe` с
     ПАРОЛЕМ записывается ЧЕРЕЗ kg_settings.set_integration (тот же путь, что
     проходит человек в UI) и сохраняется в app_settings (settings_store);
  2) AgentConfig из этих настроек -> tools.call("integration_call", ...) против
     ЛОКАЛЬНОГО echo-сервера (http.server в потоке), который возвращает
     полученные заголовки в теле ответа;
  3) охота на значение пароля в: stdout/stderr вызова, ответе инструмента,
     «контексте LLM» (то, что вернулось модели), файлах каталога (config.json,
     hive.db, *.log), а также в json.dumps(settings_view) (там должна быть
     только маска);
  4) позитивный контроль: запрос РЕАЛЬНО дошёл (echo видит Basic-логин) —
     иначе тест был бы пустым;
  5) контроль схемы: в tools.json у integration_call НЕТ полей password/token/
     secret (модель не может передать секрет аргументом).

ВЫВОД: exit 0 = PASS, 1 = FAIL (печатает какой именно канал протёк).
Запуск (после применения apply_0918_pint.py к дереву):
  python test_0918_secrets.py [путь_к_дереву]        # default 5ed01204_0917_work
  python test_0918_secrets.py --keep                 # не удалять временный каталог
ТРЕБУЕТСЯ: дерево с применённым P-INT (иначе integration_call отсутствует -> FAIL,
что и есть честный результат). Windows: DPAPI at-rest; на Linux тест проверяет
только «значение не утекает», шифрование дампа пропускается с пометкой SKIP.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.dirname(HERE)                       # ...\5ed01204_0918_work
DEFAULT_ROOT = os.path.join(os.path.dirname(WORK), "5ed01204_0917_work")

INTEG_NAME = "secprobe"
# Значение-приманка: заведомо не встречается в коде/логах по случайности.
PASSWORD = "S3cr3t-Pr0be-9d1f-0918"
USER = "probe_user"
TOKEN = "tkn-Pr0be-0918"
SECRET_MARKERS = (PASSWORD, TOKEN)


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class _Echo(BaseHTTPRequestHandler):
    """Эхо: отдаёт полученные заголовки в JSON-теле (доказательство дошёл ли auth)."""

    def do_GET(self):  # noqa: N802
        body = json.dumps({"path": self.path,
                           "auth": self.headers.get("Authorization", "")},
                          ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a, **k):   # НЕ пишем в stderr вообще
        return


def _start_echo():
    port = _free_port()
    httpd = HTTPServer(("127.0.0.1", port), _Echo)
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    return httpd, port


def _fail(lines):
    print("FAIL ТЕСТ СЕКРЕТОВ 0.9.18:")
    for ln in lines:
        print("  - " + ln)
    return 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="0.9.18 ТЕСТ СЕКРЕТОВ (P-INT)")
    ap.add_argument("root", nargs="?", default=DEFAULT_ROOT,
                    help="дерево 0.9.17 (default: %s)" % DEFAULT_ROOT)
    ap.add_argument("--keep", action="store_true", help="не удалять временный каталог")
    a = ap.parse_args(argv)
    root = os.path.abspath(a.root)

    for p in (os.path.join(root, "hive_agent"), os.path.join(root, "v05_dev")):
        if not os.path.isdir(p):
            return _fail(["нет каталога %s (неверный путь к дереву?)" % p])
    sys.path.insert(0, root)
    sys.path.insert(0, os.path.join(root, "v05_dev"))  # kg_settings lives in v05_dev (fix alfa rest#30)

    tmp = tempfile.mkdtemp(prefix="hive0918_secrets_")
    fails, notes = [], []
    httpd = None
    try:
        cfg_path = os.path.join(tmp, "config.json")
        db_path = os.path.join(tmp, "hive.db")
        httpd, port = _start_echo()

        # ---------- 1) интеграция с паролем — тем же путём, что человек в UI ----
        import kg_settings as KS
        svc = KS.SettingsService(cfg_path)
        r_add = svc.set_integration(INTEG_NAME, url="http://127.0.0.1:%d" % port,
                                    user=USER, password=PASSWORD)
        if not r_add.get("integration"):
            return _fail(["set_integration('%s') не создал интеграцию: %r"
                          % (INTEG_NAME, r_add)])
        r_tok = svc.set_integration("secprobe2", url="http://127.0.0.1:%d" % port,
                                    token=TOKEN)
        if not r_tok.get("integration"):
            return _fail(["set_integration('secprobe2') (токен) не создан: %r" % r_tok])
        saved = svc.save()
        notes.append("save: saved=%s keys=%s" % (saved.get("saved"), saved.get("keys")))
        # 0.9.18 ПОЛНЫЙ ПРОДУКТОВЫЙ ПОТОК (senior alfa rest#30; _js_settings_save (b)):
        # svc.save() -> save_config_dict(dump=False) [БД app_settings, секреты DPAPI]
        #             -> _cfg_protect_dump [config.json = защищённое зеркало из БД].
        # Без этих двух шагов тест гоняет фрагмент, а не продукт: БД пуста
        # (cfg.integrations пуст) и config.json остаётся с открытыми паролями.
        from hive_agent import settings_store as SS918
        _r918 = SS918.save_config_dict(cfg_path, dict(svc.cfg or {}), db_path, dump=False)
        if not _r918.get("ok"):
            return _fail(["save_config_dict(dump=False) не прошёл: %r" % _r918])
        notes.append("app_settings: written=%s dump=%r" % (_r918.get("written"), _r918.get("dump")))
        try:
            from agent_tab import _cfg_protect_dump
            _bm = _cfg_protect_dump(cfg_path)
            notes.append("cfg mirror: %s" % _bm)
        except Exception as _me:  # noqa: BLE001
            fails.append("не воспроизведён полный поток (_cfg_protect_dump): %s" % _me)

        # view: только маска, значения нет
        view = svc.get_view()
        vs = json.dumps(view, ensure_ascii=False)
        for m in SECRET_MARKERS:
            if m in vs:
                fails.append("settings_view() содержит секретное значение (%s...)" % m[:8])
        blk = (view.get("integrations") or {}).get(INTEG_NAME) or {}
        if not blk.get("password_set"):
            fails.append("view: password_set=False — интеграция с паролем не видна")
        if blk.get("password_mask") and PASSWORD in str(blk.get("password_mask")):
            fails.append("view: password_mask раскрывает пароль")
        if INTEG_NAME not in (view.get("integrations") or {}):
            fails.append("view: произвольная интеграция не попала в список (P-INT не применён?)")

        # ---------- 2) AgentConfig из этих же настроек (app_settings = правда) --
        from hive_agent import settings_store as SS
        from hive_agent import config as AC
        cfg = SS.load_agent_config(cfg_path, db_path=db_path)
        cfg.http = dict(getattr(cfg, "http", {}) or {})
        cfg.http["allow_loopback"] = True
        cfg.http["allow_all_hosts"] = True
        if not getattr(cfg, "integrations", None):
            fails.append("AgentConfig.integrations пуст — P-INT (config.py) не применён?")

        # ---------- 3) integration_call: stdout/stderr + ответ = каналы утечки ---
        from hive_agent import tools as T
        if "integration_call" not in getattr(T, "TOOL_NAMES", []):
            fails.append("инструмент integration_call НЕ зарегистрирован (P-INT не применён)")
        else:
            buf_out, buf_err = io.StringIO(), io.StringIO()
            res = None
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                res = T.call("integration_call", {"cfg": cfg},
                             {"name": INTEG_NAME, "method": "GET",
                              "path": "/rest/api/2/serverInfo"})
            res_s = res if isinstance(res, str) else json.dumps(res, ensure_ascii=False)
            for tag, blob in (("stdout вызова", buf_out.getvalue()),
                              ("stderr вызова", buf_err.getvalue()),
                              ("ответ инструмента (контекст LLM)", res_s)):
                for m in SECRET_MARKERS:
                    if m in blob:
                        fails.append("утечка в %s: значение %s" % (tag, m))
            try:
                rj = json.loads(res_s)
            except Exception:
                rj = {}
            if rj.get("ok") is not True:
                fails.append("integration_call НЕ выполнился: %s"
                             % str(rj.get("error") or res_s)[:200])
            else:
                # позитивный контроль: сервер получил Basic-заголовок (пароль дошёл)
                body = rj.get("body") or rj.get("text") or ""
                if isinstance(body, (dict, list)):
                    body = json.dumps(body, ensure_ascii=False)
                import base64 as _b64
                _expect_b64 = _b64.b64encode(("%s:%s" % (USER, PASSWORD)).encode()).decode()
                if _expect_b64 not in str(body) and USER not in str(body):
                    fails.append("эхо-сервер НЕ увидел Basic-логин — запрос не дошёл, "
                                 "тест был бы пустым: %s" % str(body)[:200])

            # токен-вариант: Bearer должен дойти, значение — не утечь
            buf2 = io.StringIO()
            with redirect_stdout(buf2), redirect_stderr(io.StringIO()):
                res2 = T.call("integration_call", {"cfg": cfg},
                              {"name": "secprobe2", "method": "GET", "path": "/x"})
            res2_s = res2 if isinstance(res2, str) else json.dumps(res2, ensure_ascii=False)
            if TOKEN in res2_s or TOKEN in buf2.getvalue():
                fails.append("утечка токена в ответе/stdout integration_call")

        # ---------- 4) файлы каталога (config.json, hive.db, логи) --------------
        for fn in sorted(os.listdir(tmp)):
            fp = os.path.join(tmp, fn)
            if not os.path.isfile(fp):
                continue
            try:
                with open(fp, "rb") as f:
                    blob = f.read()
            except Exception:
                continue
            for m in SECRET_MARKERS:
                if m.encode("utf-8") in blob:
                    fails.append("секрет (%s...) лежит в файле %s" % (m[:8], fn))
            if fn == "config.json":
                txt = blob.decode("utf-8", "replace")
                if "dpapi_v1:" not in txt and os.name == "nt":
                    fails.append("config.json: нет ни одного DPAPI-шифра (dpapi_v1:) — "
                                 "at-rest не работает")
                elif "dpapi_v1:" not in txt:
                    notes.append("config.json без dpapi_v1: (не Windows — DPAPI SKIP)")

        # ---------- 4b) БД app_settings: секреты — в зашифрованном виде (DPAPI) ---
        import sqlite3 as _sqlite3
        _con = _sqlite3.connect(db_path)
        _rows = _con.execute("SELECT key, value FROM app_settings").fetchall()
        _con.close()
        _db_txt = json.dumps({k: v for k, v in _rows}, ensure_ascii=False)
        _n_secret = 0
        for _k, _v in _rows:
            try:
                _vv = json.loads(_v)
            except Exception:  # noqa: BLE001
                _vv = _v
            if str(_k).rsplit(".", 1)[-1].lower() in ("password", "token", "api_key", "secret"):
                _n_secret += 1
                if not (isinstance(_vv, str) and _vv.startswith("dpapi_v1:")):
                    fails.append("БД app_settings: ключ %s НЕ зашифрован DPAPI: %r"
                                 % (_k, str(_vv)[:30]))
        for m in SECRET_MARKERS:
            if m in _db_txt:
                fails.append("БД app_settings содержит значение секрета (%s...)" % m[:8])
        notes.append("app_settings: %d ключей, %d секретных" % (len(_rows), _n_secret))

        # ---------- 5) схема tools.json: у модели нет способа передать секрет ---
        tj = os.path.join(root, "hive_agent", "tools.json")
        with open(tj, "r", encoding="utf-8") as f:
            schemas = json.load(f)
        found = None
        for s in schemas:
            fn_ = (s or {}).get("function") or {}
            if fn_.get("name") == "integration_call":
                found = fn_
                break
        if found is None:
            fails.append("tools.json: схемы integration_call нет (P-INT не применён)")
        else:
            props = ((found.get("parameters") or {}).get("properties") or {})
            for bad in ("password", "token", "secret", "authorization", "headers"):
                if bad in props:
                    fails.append("tools.json: у integration_call есть поле %r — "
                                 "модель сможет передать секрет аргументом" % bad)

        for n in notes:
            print("note: " + n)
        if fails:
            return _fail(fails)
        print("PASS ТЕСТ СЕКРЕТОВ 0.9.18: 0 совпадений значения пароля/токена в "
              "stdout/stderr, ответе инструмента (контекст LLM), settings_view и "
              "файлах каталога; запрос реально дошёл сервера (Basic), схема "
              "integration_call не принимает секреты аргументами.")
        return 0
    finally:
        try:
            if httpd is not None:
                httpd.shutdown()
                httpd.server_close()
        except Exception:
            pass
        if not a.keep:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print("временный каталог сохранён: %s" % tmp)


if __name__ == "__main__":
    sys.exit(main())
