# -*- coding: utf-8 -*-
"""
hive_client.py — «hive Client» (задача 6394904f, стадия S2, key_dsf4).

Портативный GUI-клиент к OpenAI-совместимому API aihive/dfcloud:
  * экран настроек (API URL + токен, проверка соединения, portable config.json);
  * чат со стримингом SSE (инкрементальная отрисовка), markdown-lite,
    Stop / Retry / Новая сессия, история в локальный json;
  * vision: скрепка -> PNG/JPG -> data-url base64 content-part;
  * генерация картинок (POST /v1/images/generations) + «Сохранить»;
  * модель-чекер: таблица моделей + live-пробы chat / vision / gen;
  * статус-строка (url, модель, latency, usage-токены), лог в файл БЕЗ токенов.

Архитектура:
  Service        — GUI-независимый бэкенд (настройки, чат-события, чекер, gen).
  JsApi          — мост JS<->Python для pywebview (опрос событий).
  PyWebViewGui   — основной UI: pywebview (native-окно, локальные ui/*.html|js|css).
  TkGui          — fallback, если pywebview недоступен (stdlib tkinter).
  run_selftest   — --mode selftest: 5 live-проверок против реального API, exit 0/1.

API-слой — api_core.py (S1, key_qlm53): ApiClient / SSE-парсер / vision / config.
Только стандартная библиотека + (опционально) pywebview. Токен НЕ зашивается,
НЕ печатается, НЕ пишется в лог (маска sk-****).
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import sys
import threading
import time
import traceback
import zlib
from pathlib import Path

# api_core.py лежит рядом (S1). Импорт устойчив к запуску из другого cwd.
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from api_core import (  # noqa: E402
    ApiClient, ApiError, DEFAULT_API_URL, DEFAULT_CONFIG,
    build_vision_messages, config_path, image_to_data_url,
    load_config, mask_token, save_config,
)

APP_NAME = "hive Client"
# v0.3.0 (f89fbdcb): ТЗ f4469eda S4 = «интеграция клиента v0.3»; alfa не подняла
# версию (осталось 0.2.0) — привели к плану. Один источник истины = APP_VERSION.
APP_VERSION = "0.9.21"  # 0.9.21 (HTQ 01012ce3, senior alfa): FIX6 — «кто на задаче» (claims) в UI + старт-гейт min_agents (0cefb3cc)  # 0.9.20 (HTQ 01012ce3, senior alfa): мультиагентность — 5 слотов агентов (имя/модель/контекст%/рестарт% в sqlite app_settings) вместо уровней basic/mid/high; воркеры УПРАЗДНЕНЫ (гейт workers_enabled=False); доп. команда 3-5 (coord<=1/reviewer>=1/executor<=3); min_agents на задачу 1/2/3/5; max_parallel = число включённых агентов (1-5)
                        # kind=import|backend, traceback в лог) + выбор логики работы агентов
                        # serial (1 задача) | peer2peer (до 3).
                        # 0.5.2 (1f2e9eab): экран «Задачи», режимы S7+mid (1 агент + 2 модели),
                        # YAML-промты, схема v2/v3, режим once, воркеры/лимиты — опции.
                        # безопасная настройка доступов (credential_*), max_steps 300,
                        # бюджет контекста 450k, sqlite_*/filex/rag-батч (17 инструментов)   # 4820cd03: P0-1 import time (zabbix), P0-2 jira base_url + content-type,
#                      P0-3 config_selfcheck, P0-5 trusted script (браузер/скриншот = 0.4.0)


def _dialog_kind(name):
    """Константа диалога pywebview без DeprecationWarning (v0.3.1, f89fbdcb).

    pywebview>=5.1: webview.FileDialog.OPEN|FOLDER|SAVE; в старых версиях этих
    констант нет — тогда старые webview.OPEN_DIALOG/FOLDER_DIALOG/SAVE_DIALOG
    (обращение к ним и печатало «... is deprecated and will be removed» в консоль).
    """
    import webview
    fd = getattr(webview, "FileDialog", None)
    if fd is not None:
        val = getattr(fd, name, None)
        if val is not None:
            return val
    return getattr(webview, name + "_DIALOG")


def _resolve_ui_dir():
    """Каталог ui/: рядом со скриптом, либо в _MEIPASS (PyInstaller onefile,
    --add-data "ui;ui" распаковывает в sys._MEIPASS/ui)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cand = Path(meipass) / "ui"
        if cand.is_dir():
            return cand
    return _HERE / "ui"


UI_DIR = _resolve_ui_dir()
HISTORY_FILENAME = "hive_history.json"
LOG_FILENAME = "hive.log"

# 0.9.17 P2 (логи): windowed-сборка (hive_client.exe, PyInstaller --windowed)
# стартует без консоли -> sys.stdout is None. В ней файловый лог НЕ создаём
# (hive.log отсутствует — ожидаемое поведение по ТЗ P2). console-сборка
# (hive_client_console.exe) пишет полный hive.log (DEBUG) + дублирует в консоль.
CONSOLE_BUILD = sys.stdout is not None

DEFAULT_CHAT_MODEL = "deepseek-v4.1-flash-df"
DEFAULT_GEN_MODEL = "qwen-image-2.1-turbo-df"
VISION_KNOWN = ["deepseek-v4.1-flash-df", "qwen3.8-27b-df",
                "qwen3.8-flash-df", "glm-5.3-flash-df"]


def _cfg_file(cfg_path=None):
    """Путь к config.json: явный аргумент, иначе portable-логика api_core."""
    return Path(cfg_path) if cfg_path else config_path()


# --------------------------------------------------------------------------- #
# Логирование БЕЗ токенов
# --------------------------------------------------------------------------- #

class SafeLog:
    """Пишет строки в файл и (опц.) в stdout, гарантированно вычищая токен."""

    def __init__(self, path=None, token=""):
        # 0.8.2 (r218): в onefile __file__ = _MEIPASS (temp) - лог пропадал после закрытия.
        # Дефолт: рядом с config.json (portable-логика api_core), fallback _HERE.
        if path:
            self.path = Path(path)
        else:
            try:
                from api_core import config_path as _cp
                self.path = _cp().parent / LOG_FILENAME
            except Exception:
                self.path = _HERE / LOG_FILENAME
        self._token = token or ""
        self._lock = threading.Lock()
        # 0.9.17 P2: файловый лог только в console-сборке (см. CONSOLE_BUILD).
        # windowed: hive.log не создаётся вовсе (ТЗ P2).
        self.file_enabled = bool(CONSOLE_BUILD)

    def set_token(self, token):
        self._token = token or ""

    def _scrub(self, text):
        s = str(text)
        if self._token and self._token in s:
            s = s.replace(self._token, mask_token(self._token))
        return s

    def __call__(self, msg, level="INFO"):
        line = "%s [%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), level,
                               self._scrub(msg))
        # 0.9.17 P2: в windowed-сборке файл не пишем (hive.log не создаётся).
        if self.file_enabled:
            with self._lock:
                try:
                    with open(self.path, "a", encoding="utf-8") as f:
                        f.write(line + "\n")
                except OSError:
                    pass
        try:
            print(line)
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# Вспомогательные функции
# --------------------------------------------------------------------------- #

def make_probe_png(size=64):
    """Синтезирует PNG «красный круг на белом» (для vision-пробы), stdlib-only."""
    w = h = int(size)
    cx = cy = size / 2.0
    rad = size * 0.35
    rows = []
    for y in range(h):
        row = bytearray([0])  # filter type 0 (None)
        for x in range(w):
            dx = x - cx
            dy = y - cy
            if dx * dx + dy * dy <= rad * rad:
                row += bytes((220, 30, 30))     # красный
            else:
                row += bytes((255, 255, 255))   # белый
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag, data):
        c = tag + data
        return (struct.pack(">I", len(data)) + c
                + struct.pack(">I", zlib.crc32(c) & 0xffffffff))

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)  # 8-bit RGB
    idat = zlib.compress(raw, 9)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


def _history_path():
    """История рядом с config.json (portable-логика api_core)."""
    return config_path().parent / HISTORY_FILENAME


def _extract_text(resp):
    """Нестримовый ответ chat/completions -> (text, finish_reason, usage)."""
    try:
        ch = (resp.get("choices") or [{}])[0]
        msg = ch.get("message") or {}
        text = msg.get("content") or ""
        return text, ch.get("finish_reason"), resp.get("usage")
    except Exception:
        return "", None, None


# --------------------------------------------------------------------------- #
# Service — GUI-независимый бэкенд
# --------------------------------------------------------------------------- #

class Service:
    """Вся бизнес-логика клиента. GUI (pywebview/tkinter) только вызывает методы."""

    def __init__(self, cfg_path=None, log=None):
        # 0.9.16 P1-FIX-5: cfg_path детерминированно (до load_config)
        try:
            from api_core import config_path as _cp32
            self.cfg_path = cfg_path or str(_cp32())
        except Exception:
            self.cfg_path = cfg_path
        self.cfg = load_config(cfg_path)
        # ka_g32_cfg_autocreate (G32 key_alfa rest#18; HR def4c303 ВАРИАНТ А человека):
        # требование «настроечные файлы при первом старте рядом с exe»:
        # hive.db/hive.log создаёт Store, config.json создаём здесь (portable).
        try:
            import os as _os32
            from api_core import save_config as _save32, config_path as _cp32
            if cfg_path is None:
                cfg_path = _cp32()
            if cfg_path and not _os32.path.exists(cfg_path):
                _save32(self.cfg, cfg_path)
        except Exception:
            pass
        self.log = log or SafeLog(token=self.cfg.get("token", ""))
        self.client = self._make_client()
        self.history = []          # текущая сессия: [{"role","content"}]
        self.sessions = []         # сохранённые сессии
        self._stop = threading.Event()
        self._vision_cache = {}    # model -> True/False (live-проба)
        self._lock = threading.Lock()
        self._load_history()

    # -- клиент / настройки -------------------------------------------------- #

    def _make_client(self):
        return ApiClient(self.cfg.get("api_url", DEFAULT_API_URL),
                         self.cfg.get("token", ""),
                         preflight_on_request=False)

    def apply_settings(self, api_url, token):
        """Сохранить настройки (url+токен) в config.json и пересоздать клиент."""
        api_url = (api_url or DEFAULT_API_URL).strip()
        token = (token or "").strip()
        self.cfg["api_url"] = api_url
        self.cfg["token"] = token
        try:
            save_config(self.cfg, self.cfg_path)
        except OSError as e:
            self.log("save_config failed: %s" % e, "WARN")
        self.client = self._make_client()
        self.log.set_token(token)
        self.log("settings saved: url=%s token=%s" % (api_url, mask_token(token)))
        return {"ok": True, "config_path": str(_cfg_file(self.cfg_path))}

    def test_connection(self):
        """GET /v1/models — проверка соединения для экрана настроек."""
        t0 = time.time()
        try:
            models = self.client.get_models()
            dt = round(time.time() - t0, 2)
            self.log("test_connection OK: %d models, %.2fs" % (len(models), dt))
            return {"ok": True, "count": len(models), "latency": dt,
                    "message": "Соединение установлено. Моделей: %d." % len(models)}
        except ApiError as e:
            self.log("test_connection FAIL: %s" % e.user_message, "WARN")
            return {"ok": False, "message": e.user_message}

    def list_models(self):
        """Список моделей + бейдж VISION (из кэша live-проб / известных)."""
        try:
            raw = self.client.get_models()
        except ApiError as e:
            return {"ok": False, "message": e.user_message, "models": []}
        out = []
        for m in raw:
            mid = m.get("id") if isinstance(m, dict) else str(m)
            if not mid:
                continue
            vision = self._vision_cache.get(mid)
            if vision is None and mid in VISION_KNOWN:
                vision = True
            out.append({"id": mid, "vision": vision})
        out.sort(key=lambda x: x["id"])
        return {"ok": True, "models": out}

    # -- vision-проба -------------------------------------------------------- #

    def probe_vision(self, model, max_tokens=512):
        """Live-проба vision: малая PNG «красный круг» -> ответ модели.

        ВАЖНО (4ebd6d1f): reasoning-модели при малом max_tokens дают пустой
        text при finish_reason=length — это НЕ «не vision», а «увеличьте
        max_tokens». Возвращает dict {ok, vision, message, latency}.
        """
        import tempfile
        t0 = time.time()
        png = make_probe_png(64)
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(suffix=".png")
            os.close(fd)
            with open(tmp, "wb") as f:
                f.write(png)
            msgs = build_vision_messages(
                "Что изображено на картинке? Ответь одним словом.", [tmp])
            resp = self.client.chat_complete(model, msgs, max_tokens=max_tokens)
            text, finish, usage = _extract_text(resp)
            dt = round(time.time() - t0, 2)
            if text.strip():
                self._vision_cache[model] = True
                return {"ok": True, "vision": True, "latency": dt,
                        "message": "vision OK: %s" % text.strip()[:60]}
            if finish == "length":
                return {"ok": True, "vision": None, "latency": dt,
                        "message": "Пустой ответ (finish_reason=length): "
                                   "reasoning-модель съела лимит — увеличьте max_tokens."}
            self._vision_cache[model] = False
            return {"ok": True, "vision": False, "latency": dt,
                    "message": "Модель не вернула текст по картинке (finish=%s)." % finish}
        except ApiError as e:
            dt = round(time.time() - t0, 2)
            low = (e.user_message or "").lower()
            if "не поддерживает картинки" in low or "no worker accepts" in low:
                self._vision_cache[model] = False
                return {"ok": True, "vision": False, "latency": dt,
                        "message": "Модель не поддерживает картинки (vision)."}
            return {"ok": False, "vision": None, "latency": dt,
                    "message": e.user_message}
        finally:
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    # -- чат (стриминг) ------------------------------------------------------ #

    def stop(self):
        self._stop.set()

    def chat_events(self, model, text, image_paths=None):
        """Генератор событий чата (для GUI-слоя). Сохраняет историю по завершении.

        События: content / reasoning / usage / done / error / stopped / final.
        """
        self._stop.clear()
        if image_paths:
            parts = [{"type": "text", "text": text or "Что на картинке?"}]
            for p in image_paths:
                parts.append({"type": "image_url",
                              "image_url": {"url": image_to_data_url(p)}})
            user_msg = {"role": "user", "content": parts}
        else:
            user_msg = {"role": "user", "content": text}
        msgs = list(self.history) + [user_msg]
        acc = []
        usage = None
        finish = None
        stopped = False
        try:
            for ev in self.client.chat_stream(
                    model, msgs,
                    temperature=self.cfg.get("temperature"),
                    max_tokens=self.cfg.get("max_tokens")):
                if self._stop.is_set():
                    stopped = True
                    break
                if ev["type"] == "content":
                    acc.append(ev["text"])
                elif ev["type"] == "usage":
                    usage = ev["usage"]
                elif ev["type"] == "done":
                    finish = ev.get("finish_reason")
                yield ev
        except ApiError as e:
            self.log("chat error: %s" % e.user_message, "WARN")
            yield {"type": "error", "message": e.user_message}
            return
        except Exception as e:  # noqa: BLE001
            self.log("chat exception: %s" % traceback.format_exc(), "ERROR")
            yield {"type": "error", "message": "Внутренняя ошибка: %s" % e}
            return
        full = "".join(acc)
        with self._lock:
            self.history.append(user_msg)
            if full:
                self.history.append({"role": "assistant", "content": full})
        self._save_history()
        if stopped:
            yield {"type": "stopped", "text": full}
        yield {"type": "final", "text": full, "usage": usage,
               "finish_reason": finish}

    def new_session(self):
        """Новая сессия: текущая история уходит в sessions, начинаем с чистого."""
        with self._lock:
            if self.history:
                self.sessions.append({"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                      "messages": self.history})
            self.history = []
        self._save_history()
        return {"ok": True}

    def retry_last(self):
        """Вернуть последнее user-сообщение (для Retry в GUI)."""
        with self._lock:
            for m in reversed(self.history):
                if m.get("role") == "user":
                    return {"ok": True, "message": m}
        return {"ok": False, "message": None}

    # -- генерация картинок -------------------------------------------------- #

    def generate_image(self, model, prompt, size="1024x1024", n=1):
        """POST /v1/images/generations -> список data-url (для <img>) + b64."""
        model = model or self.cfg.get("gen_model", DEFAULT_GEN_MODEL)
        t0 = time.time()
        try:
            resp = self.client.generate_images(model, prompt, size=size, n=int(n))
        except ApiError as e:
            self.log("gen error: %s" % e.user_message, "WARN")
            return {"ok": False, "message": e.user_message}
        dt = round(time.time() - t0, 2)
        items = []
        for d in (resp.get("data") or []):
            if not isinstance(d, dict):
                continue
            if d.get("b64_json"):
                items.append({"b64": d["b64_json"],
                              "data_url": "data:image/png;base64," + d["b64_json"]})
            elif d.get("url"):
                items.append({"url": d["url"], "data_url": d["url"]})
        self.log("gen OK: %d image(s), %.2fs" % (len(items), dt))
        return {"ok": True, "images": items, "latency": dt}

    # -- транскрипция аудио (SOW 0.9.2: whisper-large-v3-df) ------------------ #

    def transcribe_audio(self, model, audio_b64, filename="audio.wav", mime="audio/wav"):
        """POST /v1/audio/transcriptions (OpenAI-контракт) -> текст + метаданные.

        audio_b64: base64 содержимого аудио-файла ИЛИ data-URL ("data:...;base64,...").
        Лимит 25 МБ (контракт OpenAI). Содержимое/результат НЕ логируем (текст
        человека — приватен), в лог только длительность операции.
        """
        import base64 as _b64
        import binascii
        t0 = time.time()
        if isinstance(audio_b64, str) and audio_b64.startswith("data:"):
            # data:audio/wav;base64,XXXX -> mime + b64
            header, _, audio_b64 = audio_b64.partition(",")
            if ";" in header:
                mime = header[5:].split(";")[0] or mime
        if not audio_b64:
            return {"ok": False, "message": "пустой аудио-файл"}
        try:
            raw = _b64.b64decode(audio_b64, validate=False)
        except (binascii.Error, ValueError) as e:
            return {"ok": False, "message": "битый base64 аудио: %s" % str(e)[:80]}
        if len(raw) > 25 * 1024 * 1024:
            return {"ok": False, "message": "файл больше 25 МБ (лимит транскрипций)"}
        if not raw:
            return {"ok": False, "message": "аудио-файл пустой"}
        model = model or self.cfg.get("transcribe_model", "whisper-large-v3-df")
        try:
            resp = self.client.transcribe(model, filename, raw, mime=mime)
        except ApiError as e:
            self.log("transcribe error: %s" % e.user_message, "WARN")
            return {"ok": False, "message": e.user_message}
        dt = round(time.time() - t0, 2)
        segs = [ {"start": x.get("start"), "end": x.get("end"), "text": x.get("text")}
                 for x in (resp.get("segments") or []) if isinstance(x, dict) ]
        out = {"ok": True,
               "text": (resp.get("text") or "").strip(),
               "duration": resp.get("duration"),
               "language": resp.get("language"),
               "segments": segs,
               "latency": dt}
        self.log("transcribe OK: %.1fs audio, %.2fs api" % (resp.get("duration") or 0, dt))
        return out

    # -- модель-чекер -------------------------------------------------------- #

    def checker_run(self, models, do_gen=False, progress=None):
        """Live-пробы по списку моделей: chat (64), vision (512), gen (опц.)."""
        results = []
        for i, m in enumerate(models):
            if progress:
                progress(i, len(models), m)
            r = {"model": m, "chat": None, "vision": None, "gen": None}
            t0 = time.time()
            try:
                resp = self.client.chat_complete(
                    m, [{"role": "user", "content": "ping"}], max_tokens=64)
                text, finish, usage = _extract_text(resp)
                r["chat"] = {"ok": True, "latency": round(time.time() - t0, 2),
                             "finish": finish,
                             "tokens": (usage or {}).get("total_tokens")}
            except ApiError as e:
                r["chat"] = {"ok": False, "latency": round(time.time() - t0, 2),
                             "error": e.user_message}
            v = self.probe_vision(m, max_tokens=512)
            r["vision"] = {"ok": v.get("ok"), "vision": v.get("vision"),
                           "latency": v.get("latency"), "message": v.get("message")}
            if do_gen:
                t0 = time.time()
                try:
                    resp = self.client.generate_images(
                        m, "small red circle on white background", size="512x512", n=1)
                    ok = bool(resp.get("data"))
                    r["gen"] = {"ok": ok, "latency": round(time.time() - t0, 2)}
                except ApiError as e:
                    r["gen"] = {"ok": False, "latency": round(time.time() - t0, 2),
                                "error": e.user_message}
            results.append(r)
        return results

    # -- история ------------------------------------------------------------- #

    def _load_history(self):
        p = _history_path()
        try:
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self.history = data.get("history") or []
                    self.sessions = data.get("sessions") or []
        except Exception:
            self.history, self.sessions = [], []

    def _save_history(self):
        p = _history_path()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"history": self.history,
                                     "sessions": self.sessions},
                                    ensure_ascii=False, indent=2),
                         encoding="utf-8")
        except OSError as e:
            self.log("save_history failed: %s" % e, "WARN")

    def status_line(self, model, latency=None, usage=None):
        """Строка статуса: url, модель, latency, usage-токены."""
        parts = ["API: %s" % self.cfg.get("api_url", DEFAULT_API_URL),
                 "модель: %s" % (model or "-")]
        if latency is not None:
            parts.append("latency: %.2fs" % latency)
        if usage:
            parts.append("tokens: %s" % (usage.get("total_tokens", "?")))
        return "  |  ".join(parts)


# --------------------------------------------------------------------------- #
# PyWebView GUI — мост JS <-> Python
# --------------------------------------------------------------------------- #

class JsApi:
    """Объект, доступный в JS как window.pywebview.api.*.

    Все методы возвращают JSON-сериализуемые dict. Стриминг чата реализован
    через опрос: JS вызывает chat_start(), затем периодически chat_poll()
    (pywebview не умеет push из Python в JS без evaluate_js; опрос проще и
    надёжен). Токен наружу (в JS) НЕ отдаётся — только маска.
    """

    def __init__(self, service):
        self.svc = service
        self._events = []
        self._ev_lock = threading.Lock()
        self._worker = None

    def debug_log(self, line):
        """0.8.2 (r218): debug-лог из UI (ui/debug_log.js) -> hive.log (DEBUG).
        Сам вызов debug_log в лог НЕ пишется (исключён из обёртки - иначе recursion)."""
        try:
            self.svc.log(str(line)[:500], "DEBUG")
        except Exception:
            pass
        return {"ok": True}

    # -- настройки ----------------------------------------------------------- #

    def get_settings(self):
        cfg = self.svc.cfg
        return {
            "api_url": cfg.get("api_url", DEFAULT_API_URL),
            "token_masked": mask_token(cfg.get("token", "")),
            "has_token": bool(cfg.get("token")),
            "config_path": str(_cfg_file(self.svc.cfg_path)),
            "chat_model": cfg.get("chat_model", DEFAULT_CHAT_MODEL),
            "gen_model": cfg.get("gen_model", DEFAULT_GEN_MODEL),
            "version": APP_VERSION,
        }

    def save_settings(self, api_url, token):
        # пустой token в поле = «не менять» (GUI присылает "" если не вводили)
        if not token:
            token = self.svc.cfg.get("token", "")
        return self.svc.apply_settings(api_url, token)

    def test_connection(self):
        return self.svc.test_connection()

    def list_models(self):
        return self.svc.list_models()

    # -- чат ----------------------------------------------------------------- #

    def chat_start(self, model, text, image_paths=None):
        if self._worker and self._worker.is_alive():
            return {"ok": False, "message": "Генерация уже идёт."}
        with self._ev_lock:
            self._events = []
        self._worker = threading.Thread(
            target=self._chat_worker, args=(model, text, image_paths or []),
            daemon=True)
        self._worker.start()
        return {"ok": True}

    def _chat_worker(self, model, text, image_paths):
        try:
            for ev in self.svc.chat_events(model, text, image_paths):
                with self._ev_lock:
                    self._events.append(ev)
        except Exception as e:  # noqa: BLE001
            with self._ev_lock:
                self._events.append({"type": "error", "message": str(e)})

    def chat_poll(self):
        with self._ev_lock:
            evs, self._events = self._events, []
        return {"events": evs, "running": bool(self._worker and self._worker.is_alive())}

    def chat_stop(self):
        self.svc.stop()
        return {"ok": True}

    def new_session(self):
        return self.svc.new_session()

    def retry_last(self):
        return self.svc.retry_last()

    def pick_image(self):
        """Диалог выбора картинки (pywebview) -> путь. Пусто, если отмена."""
        try:
            import webview
            win = webview.windows[0] if webview.windows else None
            if win is None:
                return {"ok": False, "path": None}
            res = win.create_file_dialog(
                _dialog_kind("OPEN"), allow_multiple=False,
                file_types=("Images (*.png;*.jpg;*.jpeg;*.gif;*.webp;*.bmp)",))
            if res:
                return {"ok": True, "path": res[0]}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "path": None, "message": str(e)}
        return {"ok": True, "path": None}

    # -- генерация картинок -------------------------------------------------- #

    def generate_image(self, model, prompt, size, n):
        return self.svc.generate_image(model, prompt, size=size, n=n)

    def save_image(self, b64, suggested="hive_image.png"):
        """Сохранить сгенерированную картинку (b64) через диалог."""
        import base64
        try:
            import webview
            win = webview.windows[0] if webview.windows else None
            if win is None:
                return {"ok": False, "message": "Нет окна."}
            res = win.create_file_dialog(
                _dialog_kind("SAVE"), save_filename=suggested,
                file_types=("PNG (*.png)",))
            if not res:
                return {"ok": True, "saved": None}
            path = res if isinstance(res, str) else res[0]
            with open(path, "wb") as f:
                f.write(base64.b64decode(b64))
            return {"ok": True, "saved": path}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": str(e)}

    # -- модель-чекер -------------------------------------------------------- #

    def checker_start(self, models, do_gen=False):
        if self._worker and self._worker.is_alive():
            return {"ok": False, "message": "Проверка уже идёт."}
        with self._ev_lock:
            self._events = []
        self._worker = threading.Thread(
            target=self._checker_worker, args=(models, do_gen), daemon=True)
        self._worker.start()
        return {"ok": True}

    def _checker_worker(self, models, do_gen):
        def progress(i, total, m):
            with self._ev_lock:
                self._events.append({"type": "progress", "i": i,
                                     "total": total, "model": m})
        try:
            results = self.svc.checker_run(models, do_gen=do_gen, progress=progress)
            with self._ev_lock:
                self._events.append({"type": "checker_done", "results": results})
        except Exception as e:  # noqa: BLE001
            with self._ev_lock:
                self._events.append({"type": "error", "message": str(e)})

    def checker_poll(self):
        return self.chat_poll()

    def status_line(self, model, latency=None, usage=None):
        return self.svc.status_line(model, latency, usage)


def _wrap_jsapi_logging(cls, log):
    """0.8.2 (r218): логирование КАЖДОГО вызова UI->Python (DEBUG/ERROR в hive.log).
    Методы остаются в классе (dir() не меняется - pywebview-мост не ломается).
    Поллинг-методы (chat_poll/agent_poll/...) не логируются - шум каждые ~1с."""
    import time as _t
    # 0.9.19 B4 (SPEC §8): ~95% hive.log = DEBUG-строка на КАЖДЫЙ поллинг
    # task_view (UI опрашивает каждые 2 с). Поллинг-методы в файл на DEBUG не
    # пишем; вместо них agent_tab._poll_log() даёт INFO не чаще 1/60 с.
    skip = {"chat_poll", "agent_poll", "checker_poll", "debug_log", "task_view"}
    for name in list(vars(cls)):
        if name.startswith("_") or name in skip:
            continue
        fn = vars(cls)[name]
        if not callable(fn):
            continue
        def _mk(fn, name):
            def _wrapped(self, *a, **kw):
                t0 = _t.time()
                try:
                    args_s = repr(a)[:180] + ((" kw=%s" % repr(kw)[:80]) if kw else "")
                except Exception:
                    args_s = "<unrepr>"
                try:
                    res = fn(self, *a, **kw)
                    # 0.9.4 ФИКС-G (HR 1ffb7aa0): «ok» значит «не бросил исключение»,
                    # но метод мог вернуть {ok: False} — приёмке по логу нужен
                    # честный статус (инцидент 27.12: task_create «ok» при потере задач).
                    _rstat = "ok"
                    if isinstance(res, dict) and res.get("ok") is False:
                        _rstat = "ret-FALSE: %s" % ((res.get("error") or
                                                    res.get("message") or "?")[:300])  # 0.9.16 P1-FIX-4: полный путь в логе (было :90)
                    log("UI %s(%s) -> %s (%.0f ms)" % (name, args_s, _rstat, (_t.time() - t0) * 1000), "DEBUG")
                    return res
                except Exception as e:
                    log("UI %s(%s) -> EXC %r" % (name, args_s, e), "ERROR")
                    raise
            return _wrapped
        setattr(cls, name, _mk(fn, name))
    # 0.9.19 B7 (SPEC §8): версия в строке лога — из APP_VERSION, а не хардкод
    # старую хардкод-версию (в hive.log человек годами читал устаревшую версию UI).
    log("debug-логирование UI включено (%s; HIVE_DEBUG=0 отключает)"
        % (APP_VERSION,), "DEBUG")


def run_pywebview(service):
    """Основной UI: pywebview + локальные ui/index.html|app.js|style.css."""
    import webview  # noqa: F401  (импорт проверяет доступность)

    api = JsApi(service)
    # 0.8.2 (r218): debug-логирование всех UI->Python вызовов (env HIVE_DEBUG=0 отключает)
    import os as _os
    if _os.environ.get("HIVE_DEBUG", "1") != "0":
        try:
            _wrap_jsapi_logging(type(api), service.log)
        except Exception:
            pass
    index = UI_DIR / "index.html"
    if not index.is_file():
        raise RuntimeError("Не найден UI: %s" % index)
    # v0.3.3 (81679b76, замечание человека 14.12): text_select=True.
    # В pywebview текст внутри окна по умолчанию НЕ ВЫДЕЛЯЕТСЯ — это флаг окна
    # (на Windows его не перебивают ни user-select в CSS, ни Ctrl+C), поэтому
    # ответы агента нельзя было скопировать мышкой. Включаем выделение.
    window = webview.create_window(
        "%s %s" % (APP_NAME, APP_VERSION), str(index),
        js_api=api, width=1180, height=780, min_size=(900, 600),
        text_select=True)
    service.log("pywebview UI started")
    webview.start(debug=False)
    return window


# --------------------------------------------------------------------------- #
# Tkinter fallback (если pywebview недоступен)
# --------------------------------------------------------------------------- #

def run_tk(service):
    """Fallback UI на stdlib tkinter: настройки, чат (стриминг), gen, чекер."""
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title("%s %s (tkinter fallback)" % (APP_NAME, APP_VERSION))
    root.geometry("1100x720")
    root.configure(bg="#1e1e1e")

    style = ttk.Style()
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure("TFrame", background="#1e1e1e")
    style.configure("TLabel", background="#1e1e1e", foreground="#e0e0e0")
    style.configure("TButton", background="#2d2d2d", foreground="#e0e0e0")
    style.configure("Treeview", background="#252526", fieldbackground="#252526",
                    foreground="#e0e0e0")
    style.configure("Treeview.Heading", background="#333", foreground="#fff")

    state = {"model": service.cfg.get("chat_model", DEFAULT_CHAT_MODEL),
             "images": [], "worker": None, "stop": threading.Event()}

    # --- верхняя панель настроек ---
    top = ttk.Frame(root, padding=6)
    top.pack(fill="x")
    ttk.Label(top, text="API URL:").pack(side="left")
    url_var = tk.StringVar(value=service.cfg.get("api_url", DEFAULT_API_URL))
    ttk.Entry(top, textvariable=url_var, width=42).pack(side="left", padx=4)
    ttk.Label(top, text="Токен:").pack(side="left")
    tok_var = tk.StringVar()
    ttk.Entry(top, textvariable=tok_var, width=26, show="*").pack(side="left", padx=4)

    def do_save():
        service.apply_settings(url_var.get(), tok_var.get())
        messagebox.showinfo("hive", "Настройки сохранены:\n%s"
                            % _cfg_file(service.cfg_path))

    def do_test():
        r = service.test_connection()
        messagebox.showinfo("Проверка соединения", r["message"])

    ttk.Button(top, text="Сохранить", command=do_save).pack(side="left", padx=2)
    ttk.Button(top, text="Проверить", command=do_test).pack(side="left", padx=2)

    # --- основная область: слева модели, справа чат ---
    body = ttk.Frame(root)
    body.pack(fill="both", expand=True, padx=6, pady=4)
    left = ttk.Frame(body, width=260)
    left.pack(side="left", fill="y")
    left.pack_propagate(False)
    ttk.Label(left, text="Модели").pack(anchor="w")
    models_lb = tk.Listbox(left, bg="#252526", fg="#e0e0e0",
                           selectbackground="#094771", height=28)
    models_lb.pack(fill="both", expand=True)

    def refresh_models():
        models_lb.delete(0, "end")
        r = service.list_models()
        if not r.get("ok"):
            models_lb.insert("end", "ERR: " + r.get("message", ""))
            return
        for m in r["models"]:
            badge = " [VISION]" if m.get("vision") else ""
            models_lb.insert("end", m["id"] + badge)
        state["_models"] = [m["id"] for m in r["models"]]

    def on_pick_model(_evt=None):
        sel = models_lb.curselection()
        if sel and state.get("_models"):
            state["model"] = state["_models"][sel[0]]
            status_var.set(service.status_line(state["model"]))

    models_lb.bind("<<ListboxSelect>>", on_pick_model)
    ttk.Button(left, text="Обновить список", command=refresh_models).pack(fill="x")

    right = ttk.Frame(body)
    right.pack(side="left", fill="both", expand=True, padx=(6, 0))
    chat = tk.Text(right, bg="#1e1e1e", fg="#e0e0e0", wrap="word",
                   insertbackground="#fff")
    chat.pack(fill="both", expand=True)
    chat.tag_configure("user", foreground="#4fc3f7")
    chat.tag_configure("assistant", foreground="#e0e0e0")
    chat.tag_configure("err", foreground="#ff6b6b")

    # --- ввод ---
    inp = ttk.Frame(right)
    inp.pack(fill="x", pady=4)
    msg_var = tk.StringVar()
    entry = ttk.Entry(inp, textvariable=msg_var)
    entry.pack(side="left", fill="x", expand=True)

    def append(text, tag=None):
        chat.insert("end", text, tag or ())
        chat.see("end")

    def do_send(_evt=None):
        text = msg_var.get().strip()
        if not text and not state["images"]:
            return
        msg_var.set("")
        append("\nВы: %s\n" % text, "user")
        append("hive: ", "assistant")
        state["stop"].clear()
        imgs = list(state["images"])
        state["images"] = []

        def worker():
            t0 = time.time()
            for ev in service.chat_events(state["model"], text, imgs):
                if state["stop"].is_set():
                    break
                if ev["type"] == "content":
                    root.after(0, lambda t=ev["text"]: append(t, "assistant"))
                elif ev["type"] == "error":
                    root.after(0, lambda m=ev["message"]: append("\n[ERR] " + m + "\n", "err"))
                elif ev["type"] == "final":
                    dt = time.time() - t0
                    line = service.status_line(state["model"], dt, ev.get("usage"))
                    root.after(0, lambda l=line: status_var.set(l))
            root.after(0, lambda: append("\n"))

        state["worker"] = threading.Thread(target=worker, daemon=True)
        state["worker"].start()

    entry.bind("<Return>", do_send)
    ttk.Button(inp, text="Отправить", command=do_send).pack(side="left", padx=2)
    ttk.Button(inp, text="Stop",
               command=lambda: (state["stop"].set(), service.stop())).pack(side="left")

    def do_attach():
        p = filedialog.askopenfilename(
            filetypes=[("Images", "*.png *.jpg *.jpeg *.gif *.webp *.bmp")])
        if p:
            state["images"].append(p)
            append("\n[прикреплено: %s]\n" % os.path.basename(p), "user")

    def do_new():
        service.new_session()
        chat.delete("1.0", "end")

    ttk.Button(inp, text="Скрепка", command=do_attach).pack(side="left", padx=2)
    ttk.Button(inp, text="Новая", command=do_new).pack(side="left", padx=2)

    # --- генерация картинок ---
    gen = ttk.Frame(root, padding=6)
    gen.pack(fill="x")
    ttk.Label(gen, text="Gen-модель:").pack(side="left")
    gen_model_var = tk.StringVar(value=service.cfg.get("gen_model", DEFAULT_GEN_MODEL))
    ttk.Entry(gen, textvariable=gen_model_var, width=24).pack(side="left", padx=4)
    ttk.Label(gen, text="Промпт:").pack(side="left")
    gen_prompt_var = tk.StringVar()
    ttk.Entry(gen, textvariable=gen_prompt_var, width=40).pack(side="left", padx=4)

    def do_gen():
        prompt = gen_prompt_var.get().strip()
        if not prompt:
            return
        append("\n[генерация картинки...]\n", "user")

        def worker():
            r = service.generate_image(gen_model_var.get(), prompt)
            if not r.get("ok"):
                root.after(0, lambda: append("[ERR] " + r["message"] + "\n", "err"))
                return
            for img in r["images"]:
                b64 = img.get("b64")
                if b64:
                    import base64
                    p = filedialog.asksaveasfilename(
                        defaultextension=".png",
                        filetypes=[("PNG", "*.png")])
                    if p:
                        with open(p, "wb") as f:
                            f.write(base64.b64decode(b64))
                        root.after(0, lambda pp=p: append("[сохранено: %s]\n" % pp, "user"))
            root.after(0, lambda: append("[генерация завершена, %.2fs]\n" % r["latency"]))

        threading.Thread(target=worker, daemon=True).start()

    ttk.Button(gen, text="Сгенерировать", command=do_gen).pack(side="left", padx=4)

    # --- статус-строка ---
    status_var = tk.StringVar(value=service.status_line(state["model"]))
    ttk.Label(root, textvariable=status_var, anchor="w").pack(fill="x", padx=6, pady=2)

    refresh_models()
    service.log("tkinter fallback UI started")
    root.mainloop()


# --------------------------------------------------------------------------- #
# Точка входа GUI
# --------------------------------------------------------------------------- #

def run_gui(cfg_path=None):
    service = Service(cfg_path=cfg_path)
    try:
        import webview  # noqa: F401
        have_webview = True
    except Exception:
        have_webview = False
    if have_webview:
        try:
            run_pywebview(service)
            return 0
        except Exception as e:  # noqa: BLE001
            service.log("pywebview failed (%s) -> tkinter fallback" % e, "WARN")
        # v0.5.2 (1f2e9eab, сборка 0.5.2): port P1 alfa 4736a782 — НЕ «тихий»
        # fallback: если GUI-стек не собрался, человек обязан увидеть причину,
        # а не серое tkinter-окно без объяснений («тихий ужас» 0.5.0).
        try:
            import tkinter as _tk
            from tkinter import messagebox as _mb
            _r = _tk.Tk(); _r.withdraw()
            _mb.showwarning(
                "hive: неполная сборка (без GUI-стека)",
                "pywebview недоступен в этой сборке.\n"
                "Запускаю резервное tkinter-окно (функционал сохранён,\n"
                "вид — базовый).\n\n"
                "Полный интерфейс: пересоберите по hive_client.spec\n"
                "в окружении с pywebview (см. README, раздел «СБОРКА .EXE»).")
            _r.destroy()
        except Exception:
            pass
    try:
        run_tk(service)
        return 0
    except Exception as e:  # noqa: BLE001
        service.log("tkinter failed: %s" % traceback.format_exc(), "ERROR")
        print("Не удалось запустить GUI: %s" % e, file=sys.stderr)
        return 2


# --------------------------------------------------------------------------- #
# Selftest — 5 live-проверок против реального API (без GUI)
# --------------------------------------------------------------------------- #

def _read_token(args):
    """Токен из аргумента или файла. Значение НЕ печатается."""
    if args.token:
        return args.token.strip()
    if args.token_file:
        p = Path(args.token_file)
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    return ""


def run_selftest(args):
    """5 live-проверок: models 200/N; chat 200; vision 200; gen 200 PNG; 401.

    Токен — аргумент/файл, НЕ в коде. exit 0 (все OK) / 1 (есть провал).
    """
    token = _read_token(args)
    api_url = args.api_url or DEFAULT_API_URL
    log = SafeLog(token=token)
    results = []

    def rec(name, ok, detail=""):
        results.append((name, ok, detail))
        log("selftest %-10s %s %s" % (name, "OK" if ok else "FAIL", detail))

    print("=" * 60)
    print(" hive Client — SELFTEST")
    print(" API: %s" % api_url)
    print(" token: %s" % mask_token(token))
    print("=" * 60)

    # 0) v0.3.0 (f89fbdcb): офлайн-проверки моста агента (без токена/сети).
    try:
        import agent_tab as _at
        # эмуляция GUI-пути: при реальном старте мост ставит хук load_config()
        _at.install_hook()
        try:
            load_config()
        except Exception:  # noqa: BLE001
            pass
        _methods = ("agent_start", "agent_poll", "agent_settings",
                    "agent_pick_workdirs", "tool_confirm", "agent_models",
                    "agent_tools")
        _mod = _at._client_module()
        _missing = [m for m in _methods if not hasattr(JsApi, m)]
        rec("agent_bridge", bool(_mod is not None and not _missing),
            "client_module=%s missing=%s have_agent=%s"
            % (getattr(_mod, "__name__", None), _missing or "none",
               getattr(_at, "HAVE_AGENT", None)))
        try:
            from hive_agent import tools as _tl
            _n = len(_tl.registry()[0])
        except Exception as _e:  # noqa: BLE001
            _n = -1
        # v0.4.1 (9686f513): схем стало 38 (32 + 6 confluence_*). Порог держим
        # фактическим числом: в 0.4.0 "_n >= 32" прошла бы и с половиной
        # инструментов, то есть почти ничего не проверяла.
        rec("agent_tools38", _n >= 38,
            "schemas=%d (v0.4.1: 32 + 6 confluence_*)" % _n)
        # v0.4.0 (4820cd03): await_human обязан БЫТЬ в собранном exe и без канала
        # к человеку честно отказывать (fail-closed), а не висеть в ожидании.
        try:
            _ah = _tl.registry()[1].get("await_human")
            if _ah is None:
                _rah = {"ok": True, "reason": "absent"}
            else:
                _rah = __import__("json").loads(
                    _ah({}, {"question": "Код 2FA?", "kind": "otp", "timeout_sec": 5}))
            rec("await_human_exe",
                bool(_ah) and _rah.get("ok") is False
                and _rah.get("reason") == "no_human_channel",
                "in_registry=%s fail_closed=%s reason=%s"
                % (bool(_ah), _rah.get("ok") is False, _rah.get("reason")))
        except Exception as _e_ah:  # noqa: BLE001
            rec("await_human_exe", False, "%s: %s" % (type(_e_ah).__name__, _e_ah))
        # v0.4.0 (4820cd03): P0-фиксы должны быть видны в СОБРАННОМ exe, а не только
        # в исходниках (регрессия 0.3.5: zabbix падал NameError 'time', Jira отдавала
        # HTML как успех, самодиагностики конфига не было вовсе).
        try:
            import json as _json
            from hive_agent.tools import http_api_tools as _ext
            _b1 = hasattr(_ext, "time") and hasattr(_ext, "_safe_url")
            _b2 = _ext.normalize_api_base("https://pm.datafort.ru/browse/SUP-1")[0] == "https://pm.datafort.ru"
            _b3 = bool(_ext.json_expect_error(
                {"cfg": None}, {"content_type": "text/html", "status": 200, "url": "u"}))
            _b4 = "config_selfcheck" in _tl.registry()[1]
            # вызов без конфига обязан вернуть JSON-ошибку, а не исключение
            _r = _json.loads(_tl.registry()[1]["config_selfcheck"]({"cfg": None}, {}))
            _b5 = (_r.get("ok") is False)
            rec("p0_v036", bool(_b1 and _b2 and _b3 and _b4 and _b5),
                "time+safe_url=%s base_url_norm=%s html_gate=%s selfcheck=%s selfcheck_err_ok=%s"
                % (_b1, _b2, _b3, _b4, _b5))
        except Exception as _e:  # noqa: BLE001
            rec("p0_v036", False, "%s: %s" % (type(_e).__name__, _e))
        _d = config_path().parent
        rec("agent_dbport", os.access(str(_d), os.W_OK),
            "sqlite рядом с config: %s" % _d)
        # v0.3.1 (f89fbdcb): защита от регрессии «в списке видна одна модель».
        # Причина дефекта — <input list=datalist>: datalist фильтрует подсказки по
        # уже вписанному тексту, а поле предзаполнено моделью из конфига. Лечится
        # нативным <select>. UI лежат в datas → читаются и из собранного exe.
        try:
            _uidir = UI_DIR
            _html = (_uidir / "index.html").read_text(encoding="utf-8", errors="replace")
            _ajs = (_uidir / "agent.js").read_text(encoding="utf-8", errors="replace")
            # 0.9.0 (GO e4cb84dd): выбор логики удалён из UI (main/доп-команда = longlive,
            # воркеры = finish_task). Проверяем: селект моделей режима жив + логики НЕТ.
            _ok_sel = ('<select id="agent-m-agent"' in _html and 'id="agent-logic"' not in _html)
            _ok_dl = 'list="agent-model-list"' not in _html
            _ok_fn = ("renderModelSelect" in _ajs) and ("modelKindLabel" in _ajs)
            rec("ui_models", _ok_sel and _ok_dl and _ok_fn,
                "select=%s no_datalist=%s js=%s dir=%s"
                % (_ok_sel, _ok_dl, _ok_fn, _uidir))
        except Exception as _e:  # noqa: BLE001
            rec("ui_models", False, "%s: %s" % (type(_e).__name__, _e))
        # v0.3.3 (81679b76): замечания человека — копирование текста агента и
        # редактирование переменных сред/Jira/Zabbix из интерфейса. Проверяем, что
        # правки доехали до СОБРАННОГО exe (UI читаются из bundle так же, как и
        # у человека), а не остались в исходниках.
        try:
            _uidir = UI_DIR
            _copy_js = (_uidir / "copy.js").read_text(encoding="utf-8", errors="replace")
            _html3 = (_uidir / "index.html").read_text(encoding="utf-8", errors="replace")
            _app_js = (_uidir / "app.js").read_text(encoding="utf-8", errors="replace")
            _css = (_uidir / "style.css").read_text(encoding="utf-8", errors="replace")
            _ok_copy = ('execCommand("copy")' in _copy_js) and ("window.kgCopy" in _copy_js)
            # v0.5.0-актуализация (rest#24): панель «Интеграции» перенесена в
            # «Настройки» (v0.5.0, 199251a8) и рендерится ДИНАМИЧЕСКИ из agent.js
            # (setRenderIntegrations -> #set-integrations, классы set-integ-row/
            # set-integ-url/-user/-secret); статических id v0.3.3 в HTML больше
            # нет — функциональность не удалена, перенесена.
            _ok_panel = ('id="set-integrations"' in _html3
                         and 'set-integ-row' in (_uidir / "agent.js").read_text(
                             encoding="utf-8", errors="replace"))
            _ok_sel = "user-select: text" in _css
            _ok_js = ("kgCopy.enhance" in (_uidir / "agent.js").read_text(
                encoding="utf-8", errors="replace")) and ("kgCopy.enhance(bubble" in _app_js)
            _need = ("integ_get", "integ_save", "integ_test", "integ_open_portal",
                     "save_text_file")
            _missing3 = [m for m in _need if not hasattr(JsApi, m)]
            _ok_api = not _missing3
            _ok_core = False
            try:
                from hive_agent.config import AgentConfig as _AC33
                _c33 = _AC33.from_dict({"env": {"X1": "y"},
                                        "zabbix": {"session_token": "t"}},
                                       workdirs=[os.getcwd()])
                from hive_agent.tools import http_api_tools as _a33
                _auth = _a33._zabbix_login({"cfg": _c33, "args": {}},
                                           {"session_token": "t", "auth_mode": "header"})
                _ok_core = (_c33.env.get("X1") == "y"
                            and _auth.get("mode") == "session_token"
                            and _auth.get("auth_mode") == "header")
            except Exception as _e33:  # noqa: BLE001
                _ok_core = False
                _missing3 = _missing3 + ["core:%s" % type(_e33).__name__]
            rec("ui_v033", (_ok_copy and _ok_panel and _ok_sel and _ok_js and _ok_api
                            and _ok_core),
                "copy_js=%s panel=%s css=%s js=%s api_missing=%s core=%s"
                % (_ok_copy, _ok_panel, _ok_sel, _ok_js, _missing3 or "none", _ok_core))
        except Exception as _e:  # noqa: BLE001
            rec("ui_v033", False, "%s: %s" % (type(_e).__name__, _e))
        # v0.3.4 (99446aca): «кнопка разрешения протухает» — офлайн-проверка, что
        # починка единого гейта доехала до СОБРАННОГО exe (UI читаются из bundle,
        # как и у человека): карточка с обратным отсчётом, 4 уровня решения,
        # селектор политики в панели, JS-методы и поля конфига.
        try:
            _uidir = UI_DIR
            _ajs4 = (_uidir / "agent.js").read_text(encoding="utf-8", errors="replace")
            _html4 = (_uidir / "index.html").read_text(encoding="utf-8", errors="replace")
            _ok_js4 = all(k in _ajs4 for k in ("kgBindConfirm", "tool_confirm_timer",
                                               "tool_confirm_expired", "kgSetDeadline",
                                               "loadPolicyPanel", "savePolicy"))
            _ok_html4 = ('id="agent-policy"' in _html4
                         and 'id="agent-confirm-timeout"' in _html4
                         and 'id="agent-policy-save"' in _html4)
            _need4 = ("tool_confirm", "agent_policy_get", "agent_policy_set")
            _missing4 = [m for m in _need4 if not hasattr(JsApi, m)]
            _ok_core4 = False
            try:
                from hive_agent.config import (AgentConfig as _AC4,
                                                  CONFIRM_POLICIES as _POL4)
                _c4 = _AC4.from_dict(
                    {"agent": {"confirm_timeout_sec": 45,
                               "confirm_policy": "allow_session",
                               "confirm_policy_tools": ["run_python_script"]}},
                    workdirs=[os.getcwd()])
                _loop4 = None
                try:
                    import queue as _q4, threading as _th4
                    from hive_agent import AgentLoop as _AL4
                    _loop4 = _AL4(_c4, None, None, _q4.Queue(), _th4.Event(), None)
                    _d_deny = _loop4._confirm_decide("run_python_script")
                    _loop4.grant_tool("other_tool", "session")
                    _ok_core4 = (_c4.confirm_timeout_sec == 45
                                 and _c4.confirm_policy == "allow_session"
                                 and _d_deny == "allow"       # уже разрешён (память профиля)
                                 and "other_tool" in _loop4._policy_granted)
                except Exception:  # noqa: BLE001
                    _ok_core4 = False
                _ok_core4 = _ok_core4 and list(_POL4) == [
                    "deny_always", "ask", "allow_session", "allow_always"]
            except Exception as _e4:  # noqa: BLE001
                _ok_core4 = False
                _missing4 = _missing4 + ["core:%s" % type(_e4).__name__]
            rec("ui_v034", (_ok_js4 and _ok_html4 and not _missing4 and _ok_core4),
                "js=%s panel=%s api_missing=%s core=%s"
                % (_ok_js4, _ok_html4, _missing4 or "none", _ok_core4))
        except Exception as _e:  # noqa: BLE001
            rec("ui_v034", False, "%s: %s" % (type(_e).__name__, _e))
        # v0.3.5 (HR 9ef74cfc): явное сохранение настроек вкладки «Агент».
        # Замечание человека: «не хватает кнопки "сохранить" после внесения
        # изменений в используемые инструменты или переменные среды, из-за чего
        # возникает подозрение, что параметры не сохранились». Проверяем, что
        # явный акт сохранения доехал до СОБРАННОГО exe (UI читаются из bundle
        # так же, как у человека): кнопки + обработчик + CSS + бэкенд-метод.
        try:
            _uidir = UI_DIR
            _html5 = (_uidir / "index.html").read_text(encoding="utf-8", errors="replace")
            _ajs5 = (_uidir / "agent.js").read_text(encoding="utf-8", errors="replace")
            _css5 = (_uidir / "style.css").read_text(encoding="utf-8", errors="replace")
            # v0.5.0-актуализация (rest#24): явное сохранение вкладки «Агент»
            # теперь = единая sticky-панель «Настройки» (#set-save / #set-apply /
            # #set-status); старая кнопка и hint-элементы удалены редизайном,
            # JS-связка осталась: on("set-save","click",settingsSave) +
            # agentSettingsSave() (v0.3.5 binding) + markDirty + бэкенд-метод.
            _need5 = ("set-save", "set-apply", "set-status")
            _miss5 = [t for t in _need5 if ('id="%s"' % t) not in _html5]
            _ok_js5 = all(k in _ajs5 for k in ("agentSettingsSave", "collectAgentSettings",
                                               "markDirty", "agent_settings_save",
                                               'on("set-save"'))
            _ok_css5 = ("kg-save-row" in _css5) and ("kg-dirty" in _css5)
            _missing5api = [m for m in ("agent_settings_save",) if not hasattr(JsApi, m)]
            _ok_tab5, _beh5 = False, ""
            try:
                import agent_tab as _at5
                _ok_tab5 = (bool(getattr(_at5, "_js_agent_settings_save", None))
                            and _at5._JS_METHODS.get("agent_settings_save")
                            is _at5._js_agent_settings_save)
            except Exception as _e5b:  # noqa: BLE001
                _beh5 = "%s: %s" % (type(_e5b).__name__, _e5b)
            rec("ui_v035", (not _miss5 and _ok_js5 and _ok_css5 and _ok_tab5
                            and not _missing5api),
                "html_missing=%s js=%s css=%s backend=%s api_missing=%s %s"
                % (_miss5 or "none", _ok_js5, _ok_css5, _ok_tab5,
                   _missing5api or "none", _beh5))
        except Exception as _e:  # noqa: BLE001
            rec("ui_v035", False, "%s: %s" % (type(_e).__name__, _e))
        # v0.3.7 (4820cd03, Пакет A): карточка await_human должна доехать до СОБРАННОГО
        # exe (тот же класс дефекта, что «чипы нельзя нажать»: код есть, UI в бандле — нет).
        try:
            _uidir7 = UI_DIR
            _ajs7 = (_uidir7 / "agent.js").read_text(encoding="utf-8", errors="replace")
            _css7 = (_uidir7 / "style.css").read_text(encoding="utf-8", errors="replace")
            _ok_js7 = all(k in _ajs7 for k in ("kgHumanRender", "kgHumanAnswer",
                                               "kgHumanDeadline", "kgHumanClose",
                                               "human_prompt_required", "human_prompt_done",
                                               "human_answer"))
            _ok_css7 = all(k in _css7 for k in (".agent-block.human", ".kg-h-input",
                                                ".kg-h-btns"))
            _missing7 = [m for m in ("human_answer",) if not hasattr(JsApi, m)]
            _ok_core7 = False
            try:
                _ag7 = None
                try:
                    import queue as _q7, threading as _th7
                    from agent_tab import AgentService as _AS7
                    _ag7 = _AS7(type("S", (), {"cfg": {}, "log": staticmethod(lambda *a, **k: None)})())
                except Exception:  # noqa: BLE001
                    _ag7 = None
                _ok_core7 = (_ag7 is not None
                             and callable(getattr(_ag7, "human_prompt", None))
                             and callable(getattr(_ag7, "human_answer", None)))
            except Exception:  # noqa: BLE001
                _ok_core7 = False
            rec("ui_v037", (_ok_js7 and _ok_css7 and not _missing7 and _ok_core7),
                "js=%s css=%s api_missing=%s core=%s"
                % (_ok_js7, _ok_css7, _missing7 or "none", _ok_core7))
        except Exception as _e7:  # noqa: BLE001
            rec("ui_v037", False, "%s: %s" % (type(_e7).__name__, _e7))
        # v0.4.1 (9686f513): Confluence (P0-3) и пакет подтверждений (P2-7)
        # обязаны доехать до СОБРАННОГО exe. Тот же класс дефекта, что «чипы
        # нельзя нажать»/ui_v037: код в репозитории есть, а в бандле — нет.
        # Отдельно проверяем «разрешить на сессию» — в 0.4.0 эта память жила в
        # пересоздаваемом AgentLoop и терялась при следующем «Старт».
        try:
            from hive_agent import tools as _tl8
            from hive_agent.tools import confluence_md as _cfm8
            from hive_agent.tools import http_api_tools as _ext8
            from hive_agent.agent_loop import AgentLoop as _AL8
            # registry()[0] — список схем (dict), registry()[1] — имя->callable;
            # имена берём из ключей второй части (в [0] строки не лежат).
            _names8 = _tl8.registry()[1]
            _miss8 = [m for m in ("confluence_search", "confluence_get",
                                  "confluence_create", "confluence_update",
                                  "confluence_attach", "confluence_labels")
                      if m not in _names8]
            _st8 = (_cfm8.md_to_storage("# T\n\n**b** `x` <script>a</script>")
                    or {}).get("storage", "")
            _ok8_md = ("<h1>T</h1>" in _st8 and "<strong>b</strong>" in _st8
                       and "<code>x</code>" in _st8 and "<script>" not in _st8
                       and _cfm8.looks_like_storage(_st8)
                       and not _cfm8.looks_like_storage("prosto tekst")
                       and "b" in _cfm8.storage_to_text(_st8).get("text", ""))
            _ok8_pol = bool(
                _ext8.needs_confirmation("confluence_create")
                and _ext8.needs_confirmation("confluence_update")
                and _ext8.needs_confirmation("confluence_attach")
                and _ext8.needs_confirmation("confluence_labels", {"add": ["x"]})
                and not _ext8.needs_confirmation("confluence_search")
                and not _ext8.needs_confirmation("confluence_get")
                and not _ext8.needs_confirmation("confluence_labels", {})
                and not _ext8.needs_confirmation("confluence_update",
                                                 {"dry_run": True}))
            _ok8_loop = ("granted" in list(__import__('inspect').signature(_AL8.__init__).parameters)
                        and callable(getattr(_AL8, "batch_grant_many", None)))
            _ajs8 = (UI_DIR / "agent.js").read_text(encoding="utf-8", errors="replace")
            _ok8_js = all(k in _ajs8 for k in ("kg-allow", "data-d='batch'",
                                               "batch_candidates", "auto_approved",
                                               "granted_session",
                                               "Разрешить все в этом шаге"))
            _ok8_sess = False
            try:
                from agent_tab import AgentService as _AS8
                _svc8 = _AS8(type("S", (), {"cfg": {}, "log": staticmethod(
                    lambda *a, **k: None)})())
                _ok8_sess = isinstance(getattr(_svc8, "_granted_session", None), set)
            except Exception:
                _ok8_sess = False
            rec("exe_v041", bool(not _miss8 and _ok8_md and _ok8_pol and _ok8_loop
                                 and _ok8_js and _ok8_sess),
                "cf_missing=%s md=%s policy=%s loop=%s js_batch=%s session=%s"
                % (_miss8 or "none", _ok8_md, _ok8_pol, _ok8_loop, _ok8_js,
                   _ok8_sess))
        except Exception as _e8:  # noqa: BLE001
            rec("exe_v041", False, "%s: %s" % (type(_e8).__name__, _e8))
        # v0.3.2 (f89fbdcb): офлайн-проверка REST-инструментов и политики.
        # Секретов в коде нет — используется фейковый секрет, который НЕ должен
        # появляться в выводе инструментов (маскирование) и запросы наружу не ходят.
        try:
            from hive_agent.config import AgentConfig as _AC
            from hive_agent.tools import http_api_tools as _ext
            from hive_agent.tools import http_tools as _ht
            import json as _json
            _c = _AC(model="x", workdirs=[os.getcwd()])
            _c.http = {"allowed_hosts": ["jira.example.invalid"],
                       "secrets": {"jira_token": "SELFTEST-FAKE-SECRET-1234567890"}}
            _cx = {"cfg": _c, "store": None, "api": None, "session_id": None,
                   "step": 0, "tool_call_id": "", "confirm": None,
                   "stop": None}
            _r1 = _json.loads(_ext.http_request(_cx, {"url": "https://evil.example/x"}))
            _deny_ok = (not _r1.get("ok")) and ("белом" in str(_r1.get("error")) or "DENIED" in str(_r1.get("error")))
            _r2 = _json.loads(_ext.http_request(_cx, {"url": "http://169.254.169.254/"}))
            _ssrf_ok = not _r2.get("ok")
            _pol_ok = (_ext.needs_confirmation("http_request", {"method": "GET"}) is False
                       and _ext.needs_confirmation("http_request", {"method": "POST"}) is True
                       and _ext.needs_confirmation("jira_create") is True
                       and _ext.needs_confirmation("jira_transition", {}) is False
                       and _ext.needs_confirmation("jira_transition", {"transition_id": "31"}) is True
                       and _ext.needs_confirmation("zabbix_api", {"method": "problem.get"}) is False)
            _mask_ok = "SELFTEST-FAKE-SECRET" not in _ht.mask_secrets(
                _cx, "hdr SELFTEST-FAKE-SECRET-1234567890")
            _dry = _json.loads(_ext.api_dry_run(_cx, {"method": "POST",
                                                      "url": "https://jira.example.invalid/x",
                                                      "headers": {"Authorization": "Bearer {{jira_token}}"}}))
            _dry_ok = bool(_dry.get("ok")) and "SELFTEST-FAKE-SECRET" not in _json.dumps(_dry)
            rec("http_policy", bool(_deny_ok and _ssrf_ok and _pol_ok and _mask_ok and _dry_ok),
                "allowlist=%s ssrf=%s policy=%s mask=%s dry=%s"
                % (_deny_ok, _ssrf_ok, _pol_ok, _mask_ok, _dry_ok))
        except Exception as _e:  # noqa: BLE001
            rec("http_policy", False, "%s: %s" % (type(_e).__name__, _e))
    except Exception as e:  # noqa: BLE001
        rec("agent_bridge", False, "%s: %s" % (type(e).__name__, e))

    if not token:
        print("[FAIL] Токен не задан (--token или --token-file).")
        return 1

    client = ApiClient(api_url, token, preflight_on_request=False)

    # 1) models
    models = []
    try:
        models = client.get_models()
        rec("models", bool(models), "N=%d" % len(models))
    except ApiError as e:
        rec("models", False, e.user_message)

    chat_model = args.model or DEFAULT_CHAT_MODEL
    ids = [m.get("id") for m in models if isinstance(m, dict)]
    if models and chat_model not in ids:
        chat_model = ids[0] if ids else chat_model

    # 2) chat
    try:
        t0 = time.time()
        resp = client.chat_complete(chat_model,
                                    [{"role": "user", "content": "Скажи: ок"}],
                                    max_tokens=64)
        text, finish, usage = _extract_text(resp)
        rec("chat", bool(text.strip()) or finish == "length",
            "model=%s finish=%s %.2fs" % (chat_model, finish, time.time() - t0))
    except ApiError as e:
        rec("chat", False, e.user_message)

    # 3) vision (малая PNG «красный круг», max_tokens>=512)
    import tempfile
    vision_model = args.vision_model or "deepseek-v4.1-flash-df"
    try:
        fd, tmp = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        with open(tmp, "wb") as f:
            f.write(make_probe_png(64))
        try:
            msgs = build_vision_messages(
                "Что изображено? Ответь одним словом.", [tmp])
            resp = client.chat_complete(vision_model, msgs, max_tokens=512)
            text, finish, usage = _extract_text(resp)
            ok = bool(text.strip()) or finish == "length"
            rec("vision", ok, "model=%s finish=%s text=%r"
                % (vision_model, finish, text.strip()[:40]))
        finally:
            os.remove(tmp)
    except ApiError as e:
        rec("vision", False, e.user_message)

    # 4) gen (PNG валиден)
    gen_model = args.gen_model or DEFAULT_GEN_MODEL
    try:
        t0 = time.time()
        resp = client.generate_images(gen_model, "small red circle on white",
                                      size="1024x1024", n=1)  # rest167 alfa: 512x512 -> 400 (media pilot = 1024x1024 only)
        data = resp.get("data") or []
        ok = False
        detail = "no data"
        if data and isinstance(data[0], dict):
            b64 = data[0].get("b64_json")
            if b64:
                import base64
                raw = base64.b64decode(b64)
                ok = raw[:8] == b"\x89PNG\r\n\x1a\n"
                detail = "PNG %d bytes %.2fs" % (len(raw), time.time() - t0)
            elif data[0].get("url"):
                ok = True
                detail = "url %.2fs" % (time.time() - t0)
        rec("gen", ok, "model=%s %s" % (gen_model, detail))
    except ApiError as e:
        rec("gen", False, e.user_message)

    # 5) negative: пустой токен -> 401
    try:
        bad = ApiClient(api_url, "", preflight_on_request=False)
        bad.get_models()
        rec("negative", False, "ожидался 401, но запрос прошёл")
    except ApiError as e:
        rec("negative", e.code == 401, "code=%s" % e.code)

    # 0.9.21 FIX6 (0cefb3cc): «кто на задаче» обязан дойти до СОБРАННОГО бандла:
    # UI-маркеры (whoCell/_whoBlock/бейджи claims) + backend-маркеры (task_claims_mark,
    # claims-enrichment в board_v3, старт-гейт min_agents) + версия. Файловый скан —
    # детерминированно в source-режиме и в exe (datas: ui/ и v05_dev/ в спеке).
    try:
        _fx6 = True
        _d6 = []
        _root6 = Path(os.path.dirname(str(UI_DIR)))
        try:
            _ajs6 = (UI_DIR / "agent.js").read_text(encoding="utf-8", errors="replace")
            _css6 = (UI_DIR / "style.css").read_text(encoding="utf-8", errors="replace")
            _html6 = (UI_DIR / "index.html").read_text(encoding="utf-8", errors="replace")
            for _k6 in ("function whoCell(t)", "function _whoBlock(t)", "function _whoNm(t)",
                        "tk-claims-ok", "tk-claims-work", "tk-claims-read"):
                if _k6 not in _ajs6:
                    _fx6 = False; _d6.append("js:" + _k6[:20])
            if "<th>кто</th>" not in _html6:
                _fx6 = False; _d6.append("html:th-who")
            if ".tk-claims-table" not in _css6:
                _fx6 = False; _d6.append("css:claims-table")
        except Exception as _e6:  # noqa: BLE001
            _fx6 = False; _d6.append("ui:" + type(_e6).__name__)
        try:
            _kq6 = (_root6 / "v05_dev" / "kg_queue.py").read_text(encoding="utf-8", errors="replace")
            for _k6 in ("def task_claims_mark", "def _claims_of", "_claims_of(_r["):
                if _k6 not in _kq6:
                    _fx6 = False; _d6.append("kq:" + _k6[:24])
        except Exception as _e6:  # noqa: BLE001
            _fx6 = False; _d6.append("kq:" + type(_e6).__name__)
        try:
            _kd6 = (_root6 / "v05_dev" / "kg_dispatcher.py").read_text(encoding="utf-8", errors="replace")
            for _k6 in ("WAIT_TIMEOUT_SEC", "def _enroll_new_tasks", "task_waiting_agents"):
                if _k6 not in _kd6:
                    _fx6 = False; _d6.append("kd:" + _k6[:24])
        except Exception as _e6:  # noqa: BLE001
            _fx6 = False; _d6.append("kd:" + type(_e6).__name__)
        if APP_VERSION != "0.9.21":
            _fx6 = False; _d6.append("ver:" + APP_VERSION)
        rec("ui_fix6", _fx6, "missing=%s ver=%s" % (_d6 or "none", APP_VERSION))
    except Exception as _e6x:  # noqa: BLE001
        rec("ui_fix6", False, "%s: %s" % (type(_e6x).__name__, _e6x))

    # --- итог ---
    print("-" * 60)
    passed = sum(1 for _, ok, _ in results if ok)
    for name, ok, detail in results:
        print("  [%s] %-10s %s" % ("OK" if ok else "FAIL", name, detail))
    print("-" * 60)
    print(" ИТОГ: %d/%d проверок пройдено" % (passed, len(results)))
    print("=" * 60)
    return 0 if passed == len(results) else 1


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def main(argv=None):
    # 0.9.16 P5-FIX-2: --hive-run-script ПЕРВАЯ ветка (runpy) — до --config/--mode/selftest.
    # run_python (frozen) вызывает [sys.executable, "--hive-run-script", script].
    if len(sys.argv) >= 3 and sys.argv[1] == "--hive-run-script":
        _script = sys.argv[2]
        sys.argv = [_script] + sys.argv[3:]
        import runpy
        runpy.run_path(_script, run_name="__main__")
        raise SystemExit(0)
    ap = argparse.ArgumentParser(
        prog="hive_client",
        description="hive Client — GUI-клиент к OpenAI-совместимому API (aihive/dfcloud).")
    ap.add_argument("--mode", choices=["gui", "selftest", "agent-selftest"], default="gui",
                    help="gui (по умолчанию), selftest (live-проверки состава без GUI) "
                         "или agent-selftest (полный самотест ядра hive_agent "
                         "внутри этого exe, включая подключаемые библиотеки)")
    ap.add_argument("--config", default=None, help="путь к config.json")
    ap.add_argument("--api-url", default=None, help="API URL (для selftest)")
    ap.add_argument("--token", default=None, help="токен (selftest; НЕ логируется)")
    ap.add_argument("--token-file", default=None,
                    help="файл с токеном (selftest; напр. E:\\df_agents\\keys\\prod_token.txt)")
    ap.add_argument("--model", default=None, help="chat-модель для selftest")
    ap.add_argument("--vision-model", default=None, help="vision-модель для selftest")
    ap.add_argument("--gen-model", default=None, help="gen-модель для selftest")
    ap.add_argument("--version", action="version", version="%(prog)s " + APP_VERSION)
    args = ap.parse_args(argv)

    if args.mode == "agent-selftest":
        # v0.4.2 (9686f513): полный самотест ядра ВНУТРИ собранного exe. Нужен, чтобы
        # проверки плагинного слоя (загрузка из <exe>/plugins, доверие по sha256,
        # app_dir != _MEIPASS) выполнялись на реальном бандле, а не на мини-копии.
        print("hive %s — AGENT SELFTEST (внутри %s)"
              % (APP_VERSION, "frozen exe" if getattr(sys, "frozen", False) else "исходников"))
        from hive_agent import selftest as _agent_selftest
        return _agent_selftest.main()
    if args.mode == "selftest":
        return run_selftest(args)
    return run_gui(cfg_path=args.config)


if __name__ == "__main__":
    sys.exit(main())
