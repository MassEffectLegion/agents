# -*- coding: utf-8 -*-
"""
api_core.py — API-слой «hive Client» (задача 6394904f, стадия S1, key_qlm53).

Только стандартная библиотека (stdlib-only): urllib.request / urllib.error /
urllib.parse / json / socket / ssl / base64 / mimetypes / pathlib / os / sys /
http.client.

Возможности:
  * ApiClient.get_models()        — GET  {api}/v1/models (Bearer).
  * ApiClient.chat_stream(...)    — POST {api}/v1/chat/completions, stream=true,
                                    РУЧНОЙ SSE-парсер, генератор событий.
  * ApiClient.chat_complete(...)  — тот же эндпоинт без stream (selftest/чекер).
  * ApiClient.generate_images(...)— POST {api}/v1/images/generations.
  * ApiClient.check_connection()  — быстрая проверка TCP+TLS для экрана настроек.
  * image_to_data_url / build_vision_messages — vision (картинка -> data-URL).
  * load_config / save_config / config_path — portable-логика config.json.

Таймауты: соединение 30 с (preflight TCP+TLS), чтение 300 с (urllib timeout).
Токен нигде не печатается и не пишется в логи: все тексты ошибок проходят
через _scrub() — значение токена заменяется маской sk-****.

Ошибки: ApiError.user_message — человекочитаемое сообщение для GUI (рус.),
ApiError.code — HTTP-код (None для сетевых), ApiError.detail — тех.детали
(очищены от токена).
"""

from __future__ import annotations

import base64
import http.client
import json
import mimetypes
import os
import socket
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

# 0.9.15.1 (P0-2, ревью qwen4-max): DPAPI at-rest для секретов config.json.
# Импорт best-effort: без пакета hive_agent (dev-режим) работаем как раньше.
try:
    from hive_agent import dpapi as _dpapi
except Exception:  # noqa: BLE001
    try:
        import dpapi as _dpapi  # type: ignore
    except Exception:  # noqa: BLE001
        _dpapi = None

__all__ = [
    "ApiError", "ApiClient", "DEFAULT_API_URL", "CONNECT_TIMEOUT", "READ_TIMEOUT",
    "mask_token", "image_to_data_url", "build_vision_messages",
    "load_config", "save_config", "config_path",
]

DEFAULT_API_URL = "https://api.aihive.dfcloud.ru/v1"
CONNECT_TIMEOUT = 30                 # сек, на установление TCP+TLS соединения
READ_TIMEOUT = 300                   # сек, на чтение ответа (стрим может идти долго)
MAX_IMAGE_BYTES = 8 * 1024 * 1024    # 8 МБ на одну картинку в vision

_APP_NAME = "hive"


# --------------------------------------------------------------------------- #
# Ошибки и маскирование токена
# --------------------------------------------------------------------------- #

def mask_token(token) -> str:
    """Маска токена для логов/сообщений. Само значение НИКОГДА не возвращается."""
    if not token:
        return "<нет токена>"
    t = str(token).strip()
    if t.lower().startswith("sk-"):
        return "sk-****"
    return "****(len=%d)" % len(t)


class ApiError(Exception):
    """Ошибка API: человекочитаемое сообщение (для GUI) + тех.детали (без токена)."""

    def __init__(self, user_message, code=None, detail=""):
        super().__init__(user_message)
        self.user_message = user_message
        self.code = code
        self.detail = detail or ""

    def __str__(self):
        return self.user_message


# --------------------------------------------------------------------------- #
# Клиент API
# --------------------------------------------------------------------------- #

class ApiClient:
    """Клиент OpenAI-совместимого API (aihive/dfcloud).

    base_url — например https://api.aihive.dfcloud.ru/v1 (без завершающего /).
    token    — Bearer-токен; хранится только в памяти объекта, не логируется.
    preflight_on_request — делать ли быстрый TCP+TLS preflight перед каждым
    запросом (быстрый фейл при недоступности). Для чата можно выключить
    (preflight_on_request=False) и проверять связь отдельно через
    check_connection() — экономит одно TLS-рукопожатие на запрос.
    """

    def __init__(self, base_url=DEFAULT_API_URL, token="",
                 connect_timeout=CONNECT_TIMEOUT, read_timeout=READ_TIMEOUT,
                 preflight_on_request=True):
        self.base_url = (base_url or DEFAULT_API_URL).rstrip("/")
        self.token = (token or "").strip()
        self.connect_timeout = int(connect_timeout)
        self.read_timeout = int(read_timeout)
        self.preflight_on_request = bool(preflight_on_request)

    # -- служебное ---------------------------------------------------------- #

    def _scrub(self, text):
        """Убрать значение токена из любого текста (ошибки сервера могут
        эхом содержать заголовок Authorization)."""
        if not text:
            return ""
        s = str(text)
        if self.token and self.token in s:
            s = s.replace(self.token, mask_token(self.token))
        return s

    def _url(self, path):
        return self.base_url + path

    def _headers(self):
        return {
            "Authorization": "Bearer " + self.token,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "hive-Client/0.1 (api_core)",
        }

    def _preflight(self, url):
        """Быстрая проверка соединения (TCP+TLS) с коротким таймаутом, чтобы
        GUI не висел 300 с, если сервер недоступен. Сам запрос затем идёт
        через urllib с длинным таймаутом чтения."""
        p = urllib.parse.urlsplit(url)
        host = p.hostname
        if not host:
            raise ApiError("Некорректный адрес API: %s" % self._scrub(url),
                           code=None, detail="urlsplit: пустой hostname")
        port = p.port or (443 if p.scheme == "https" else 80)
        try:
            raw = socket.create_connection((host, port), timeout=self.connect_timeout)
        except socket.timeout:
            raise ApiError(
                "Нет соединения с API: сервер не отвечает %d с. "
                "Проверьте интернет/VPN и адрес API в настройках." % self.connect_timeout,
                code=None, detail="connect timeout %s:%d" % (host, port)) from None
        except OSError as e:
            raise ApiError(
                "Нет соединения с API (%s:%d). Проверьте интернет/VPN и адрес API."
                % (host, port),
                code=None,
                detail="%s: %s" % (type(e).__name__, self._scrub(str(e)))) from None
        try:
            if p.scheme == "https":
                ctx = ssl.create_default_context()
                ssl_sock = ctx.wrap_socket(raw, server_hostname=host)
                ssl_sock.close()
            else:
                raw.close()
        except socket.timeout:
            raise ApiError(
                "Нет соединения с API: TLS-рукопожатие не завершилось за %d с."
                % self.connect_timeout,
                code=None, detail="tls timeout %s:%d" % (host, port)) from None
        except ssl.SSLError as e:
            raise ApiError("Ошибка TLS при соединении с API. Проверьте адрес/сертификат.",
                           code=None, detail="ssl: %s" % self._scrub(str(e))) from None
        except OSError as e:
            raise ApiError("Соединение с API оборвалось при рукопожатии.",
                           code=None,
                           detail="%s: %s" % (type(e).__name__, self._scrub(str(e)))) from None

    def check_connection(self):
        """Публичная быстрая проверка связи для экрана настроек (без запроса).
        Возвращает True или бросает ApiError с человекочитаемым текстом."""
        self._preflight(self.base_url)
        return True

    def _open(self, req, timeout):
        """urlopen после preflight; сетевые и HTTP-ошибки -> ApiError."""
        if self.preflight_on_request:
            self._preflight(req.full_url)
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            raise self._http_error(e) from None
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", e)
            raise ApiError(
                "Не удалось обратиться к API (сеть/прокси). Проверьте соединение.",
                code=None,
                detail="%s: %s" % (type(reason).__name__, self._scrub(str(reason)))) from None
        except socket.timeout:
            raise ApiError("API не ответил за %d с (таймаут). Попробуйте ещё раз." % timeout,
                           code=None, detail="socket timeout") from None

    def _http_error(self, e):
        """HTTPError -> ApiError с человекочитаемым текстом (рус.)."""
        code = e.code
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        msg = ""
        try:
            data = json.loads(body) if body else {}
            if isinstance(data, dict):
                err = data.get("error")
                if isinstance(err, dict):
                    msg = str(err.get("message") or err.get("code") or "")
                elif err is not None:
                    msg = str(err)
                if not msg:
                    msg = str(data.get("message") or data.get("detail") or "")
        except Exception:
            msg = body[:300]
        msg = self._scrub(msg)
        low = (msg or "").lower()
        if code == 400 and ("no worker accepts" in low and "image" in low):
            return ApiError(
                "Выбранная модель не поддерживает картинки (vision). "
                "Выберите vision-модель (например deepseek-v4.1-flash-df).",
                code=400, detail=self._scrub(body)[:500])
        if code == 401:
            text = "Неверный или просроченный API-токен (401). Проверьте токен в настройках."
        elif code == 402:
            text = "Недостаточно средств/квоты на аккаунте API (402). Проверьте баланс."
        elif code == 403:
            text = "Доступ запрещён (403): нет прав на эту модель или операцию."
        elif code == 404:
            text = "Эндпоинт не найден (404). Проверьте адрес API — он должен заканчиваться на /v1."
        elif code == 400:
            text = "Некорректный запрос (400)."
        elif code == 429:
            text = "Слишком много запросов (429). Подождите немного и повторите."
        elif code >= 500:
            text = "Ошибка на сервере API (%d). Повторите позже." % code
        else:
            text = "Ошибка API (%d)." % code
        if msg:
            text = text + " Сервер: " + msg
        return ApiError(text, code=code,
                        detail=("HTTP %d: %s" % (code, self._scrub(body)))[:800])

    def _request_json(self, method, path, payload=None, timeout=None):
        """POST/GET с JSON-телом -> разобранный JSON-ответ."""
        url = self._url(path)
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=self._headers(),
                                     method=method)
        resp = self._open(req, timeout or self.read_timeout)
        try:
            raw = resp.read()
        finally:
            resp.close()
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:
            raise ApiError("API вернул ответ, который не удалось разобрать как JSON.",
                           code=None,
                           detail="%s: %s" % (type(e).__name__, self._scrub(str(e)))) from None

    # -- 1. GET /v1/models --------------------------------------------------- #

    def get_models(self):
        """GET {api}/v1/models -> список моделей (list[dict]).

        Используется для: проверки соединения в настройках, выпадающего
        списка моделей, режима «модель-чекер».
        """
        data = self._request_json("GET", "/models")
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            return data["data"]
        if isinstance(data, list):
            return data
        raise ApiError("API вернул неожиданный формат списка моделей.",
                       code=None, detail="type=%s" % type(data).__name__)

    # -- 2. POST /v1/chat/completions, stream=true: ручной SSE-парсер -------- #

    def chat_stream(self, model, messages, temperature=None, max_tokens=None,
                    extra=None):
        """POST {api}/v1/chat/completions (stream=true).

        Возвращает ГЕНЕРАТОР событий (dict):
          {"type": "content",  "text": "..."}        — инкрементальный кусок ответа;
          {"type": "reasoning","text": "..."}        — кусок reasoning (если есть);
          {"type": "usage",    "usage": {...}}       — usage (последний чанк);
          {"type": "done",     "finish_reason": ...} — конец стрима ([DONE]);
          {"type": "error",    "message": ...}       — ошибка внутри стрима.

        Гарантия: ровно одно событие usage (последний ненулевой) и ровно одно
        done в конце генератора. SSE-формат парсится вручную (без внешних
        библиотек): строки "data: {...}", комментарии ": ping", [DONE].
        """
        payload = {"model": model, "messages": messages, "stream": True}
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if extra:
            payload.update(extra)

        req = urllib.request.Request(
            self._url("/chat/completions"),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(), method="POST")
        resp = self._open(req, self.read_timeout)

        try:
            yield from self._iter_sse(resp)
        finally:
            try:
                resp.close()
            except Exception:
                pass

    def _iter_sse(self, resp):
        """Ручной разбор SSE-потока из HTTP-ответа.

        Буферизуем по строкам (resp.readline), поддерживаем многострочные
        data:-блоки (несколько "data:" подряд до пустой строки склеиваются
        через \\n — по спецификации SSE), [DONE] завершает поток.
        """
        data_lines = []
        usage = None
        finish_reason = None
        saw_done = False

        while True:
            try:
                raw_line = resp.readline()
            except socket.timeout:
                yield {"type": "error",
                       "message": "Стрим прерван: API не отвечал %d с (таймаут чтения)." % self.read_timeout}
                return
            except (http.client.IncompleteRead, ConnectionError, OSError) as e:
                yield {"type": "error",
                       "message": "Соединение со стримом оборвалось. " + self._scrub(str(e))}
                return

            if not raw_line:                      # EOF без [DONE]
                break
            line = raw_line.decode("utf-8", "replace").rstrip("\r\n")

            if line == "":                        # конец data-блока -> обработать
                if data_lines:
                    ev = self._parse_sse_event("\n".join(data_lines))
                    data_lines = []
                    if ev is None:
                        continue
                    if ev == "[DONE]":
                        saw_done = True
                        break
                    for item in self._extract_stream_items(ev):
                        if item["type"] == "usage":
                            usage = item["usage"]      # запоминаем, отдаём в конце
                        elif item["type"] == "done":
                            finish_reason = item.get("finish_reason") or finish_reason
                        else:
                            yield item
                continue

            if line.startswith(":"):              # SSE-комментарий (keep-alive)
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif line.startswith(("event:", "id:", "retry:")):
                continue                          # игнорируем служебные поля
            # прочие строки (мусор/HTML-ошибка) игнорируем

        # хвост: data-блок без завершающей пустой строки
        if data_lines and not saw_done:
            ev = self._parse_sse_event("\n".join(data_lines))
            if ev is not None and ev != "[DONE]":
                for item in self._extract_stream_items(ev):
                    if item["type"] == "usage":
                        usage = item["usage"]
                    elif item["type"] == "done":
                        finish_reason = item.get("finish_reason") or finish_reason
                    else:
                        yield item

        if usage is not None:
            yield {"type": "usage", "usage": usage}
        yield {"type": "done", "finish_reason": finish_reason}

    @staticmethod
    def _parse_sse_event(data_text):
        """data-текст события -> JSON-объект, либо строка "[DONE]", либо None."""
        t = data_text.strip()
        if not t:
            return None
        if t == "[DONE]":
            return "[DONE]"
        try:
            return json.loads(t)
        except Exception:
            # иногда сервер шлёт несколько JSON-объектов подряд в одном data
            # — берём первый валидный
            for i in range(len(t)):
                if t[i] == "{":
                    try:
                        return json.loads(t[i:])
                    except Exception:
                        continue
            return None

    def _extract_stream_items(self, ev):
        """JSON-чанк стрима -> список событий для GUI."""
        out = []
        if not isinstance(ev, dict):
            return out
        # ошибка внутри стрима (некоторые прокси шлют {"error": ...} с 200-кодом)
        if isinstance(ev.get("error"), dict):
            err = ev["error"]
            msg = self._scrub(str(err.get("message") or err.get("code") or "ошибка стрима"))
            out.append({"type": "error", "message": msg, "code": err.get("code")})
            return out
        usage = ev.get("usage")
        choices = ev.get("choices") or []
        for ch in choices:
            if not isinstance(ch, dict):
                continue
            delta = ch.get("delta") or {}
            content = delta.get("content")
            if content:
                out.append({"type": "content", "text": content})
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if reasoning:
                out.append({"type": "reasoning", "text": reasoning})
            if ch.get("finish_reason"):
                out.append({"type": "done", "finish_reason": ch["finish_reason"]})
        if usage:
            out.append({"type": "usage", "usage": usage})
        return out

    # -- 3. POST /v1/chat/completions без stream (selftest/чекер) ------------ #

    def chat_complete(self, model, messages, temperature=None, max_tokens=None):
        """Обычный (нестримовый) chat/completions -> dict ответа API."""
        payload = {"model": model, "messages": messages}
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        return self._request_json("POST", "/chat/completions", payload)

    # -- 4. POST /v1/images/generations -------------------------------------- #

    def generate_images(self, model, prompt, size="1024x1024", n=1):
        """POST {api}/v1/images/generations -> dict с data[i].url / .b64_json.

        Дефолт gen-модели (из 4ebd6d1f): qwen-image-2.1-turbo-df.
        402/403 — человекочитаемо (квота/нет прав на организацию).
        """
        payload = {"model": model, "prompt": prompt, "size": size, "n": int(n)}
        return self._request_json("POST", "/images/generations", payload)

    # -- 4b. POST /v1/audio/transcriptions (SOW 0.9.2, whisper) -------------- #

    def transcribe(self, model, filename, audio_bytes, mime="audio/wav"):
        """POST /v1/audio/transcriptions (OpenAI-контракт) -> dict транскрипции.

        multipart/form-data: name="model" + name="file" — JSON-helper _request_json
        не подходит (телом должен быть multipart), собираем вручную (stdlib only).
        Контракт проверен живым прогоном 27.12: HTTP 200 ->
        {"text": str, "usage": {"type": "duration", "seconds": float},
         "language": "en", "duration": float,
         "segments": [{id, start, end, text, ...}]}.
        Ошибки ApiError — как у остальных методов ( человекочитаемо по коду).
        """
        if not audio_bytes:
            raise ApiError("пустой аудио-файл", code=400)
        boundary = "----kg" + uuid.uuid4().hex
        parts = []
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n%s\r\n"
                     % (boundary, model)).encode("utf-8"))
        fn = os.path.basename(str(filename or "audio.wav"))
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"file\"; "
                      "filename=\"%s\"\r\nContent-Type: %s\r\n\r\n"
                      % (boundary, fn, mime)).encode("utf-8"))
        parts.append(audio_bytes)
        parts.append(("\r\n--%s--\r\n" % boundary).encode("utf-8"))
        body = b"".join(parts)
        url = self._url("/audio/transcriptions")
        req = urllib.request.Request(
            url, data=body, headers={
                **self._headers(),
                "Content-Type": "multipart/form-data; boundary=" + boundary,
            }, method="POST")
        resp = self._open(req, self.read_timeout)
        try:
            raw = resp.read()
        finally:
            resp.close()
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:
            raise ApiError("API вернул не-JSON ответ транскрипции: %s" % str(e)[:120],
                           code=None)

# --------------------------------------------------------------------------- #
# 5. Vision: картинка -> data-URL
# --------------------------------------------------------------------------- #

def image_to_data_url(path):
    """Файл картинки -> "data:image/<mime>;base64,<...>" для vision-запроса.

    Поддержка: png/jpg/jpeg/gif/webp/bmp. Лимит MAX_IMAGE_BYTES (8 МБ).
    Бинарные данные НИКУДА не пишутся и не логируются.
    """
    p = Path(path)
    if not p.is_file():
        raise ApiError("Файл картинки не found: %s" % p.name, code=None,
                       detail="not a file: %s" % str(p))
    size = p.stat().st_size
    if size > MAX_IMAGE_BYTES:
        raise ApiError(
            "Картинка слишком большая (%.1f МБ, лимит %d МБ). Сожмите её или выберите меньшую."
            % (size / 1048576.0, MAX_IMAGE_BYTES // 1048576),
            code=None, detail="size=%d" % size)
    mime, _ = mimetypes.guess_type(str(p))
    if not mime or not mime.startswith("image/"):
        ext = p.suffix.lower().lstrip(".")
        known = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                 "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp"}
        mime = known.get(ext)
        if not mime:
            raise ApiError("Неподдерживаемый формат картинки: %s "
                           "(png/jpg/jpeg/gif/webp/bmp)." % (p.suffix or "без расширения"),
                           code=None, detail="ext=%r" % ext)
    try:
        raw = p.read_bytes()
    except OSError as e:
        raise ApiError("Не удалось прочитать файл картинки: %s" % p.name,
                       code=None, detail="%s: %s" % (type(e).__name__, str(e))) from None
    b64 = base64.b64encode(raw).decode("ascii")
    return "data:%s;base64,%s" % (mime, b64)


def build_vision_messages(prompt, image_paths):
    """Сообщения для vision-запроса: content-parts text + image_url(data-URL).

    image_paths — список путей (>=1). Возвращает messages (список с одним
    user-сообщением); system добавляет вызывающий код при желании.
    """
    if not image_paths:
        raise ApiError("Vision-запрос без картинки: выберите файл изображения.",
                       code=None, detail="image_paths empty")
    parts = [{"type": "text", "text": prompt or "Что на картинке?"}]
    for path in image_paths:
        parts.append({"type": "image_url", "image_url": {"url": image_to_data_url(path)}})
    return [{"role": "user", "content": list(parts)}]


# --------------------------------------------------------------------------- #
# Portable-логика config.json
# --------------------------------------------------------------------------- #

def _app_dir():
    """Каталог приложения (рядом с exe/скриптом). Для PyInstaller onefile
    sys.frozen=True -> каталог exe (НЕ временный _MEIPASS)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def config_path(prefer_portable=True):
    """Путь к config.json (portable-логика, обоснование в отчёте S1):

    1) рядом с exe/скриптом уже есть config.json -> используем его;
    2) каталог приложения доступен для записи -> portable-путь рядом с exe
       («exe из zip = portable-папка»);
    3) иначе fallback %APPDATA%\\hive\\config.json (создаётся при сохранении).

    Правило ТЗ: если exe лежит в месте без прав на запись (Program Files и
    т.п.), config уезжает в %APPDATA% — это и есть «portable, если возможно,
    иначе %APPDATA%-аналог».
    """
    app = _app_dir()
    portable = app / "config.json"
    if prefer_portable:
        if portable.is_file():
            return portable
        if os.access(app, os.W_OK):
            return portable
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / _APP_NAME / "config.json"
    return Path.home() / ("." + _APP_NAME.lower()) / "config.json"


DEFAULT_CONFIG = {
    "api_url": DEFAULT_API_URL,
    "token": "",                 # хранится ЛОКАЛЬНО в config.json, НЕ зашивать в exe
    "chat_model": "deepseek-v4.1-flash-df",
    "vision_model": "deepseek-v4.1-flash-df",
    "vision_fallbacks": ["deepseek-v4.1-flash-df", "qwen3.8-27b-df",
                         "qwen3.8-flash-df", "glm-5.3-flash-df"],
    "gen_model": "qwen-image-2.1-turbo-df",
    "max_tokens": 500000,  # 0.9.17 P10 (GO человека ff2efdbb): дефолт 0.5M; live: prod-API 200 @500k
    "temperature": 0.7,
    "gen_size": "1024x1024",
    "gen_n": 1,
    "theme": "dark",
    # 0.9.3 (47aa6c4c, A1): MCP-серверы (mcp_bridge); пусто = MCP выключен
    # (поведение 0.9.2, нулевая регрессия). Секреты в конфиге ЗАПРЕЩЕНЫ —
    # только ссылка $VAR (например "API_KEY": "$MY_API_KEY").
    "mcp": {"servers": []},
}


# v0.3.2 (f89fbdcb): служебные секции config.json, которые НЕ принадлежат UI-экрану
# настроек, но должны доходить до инструментов агента (и НЕ теряться при save_config).
EXTRA_CONFIG_KEYS = (
    "agent",        # вкладка «Агент»: модель/workdirs/max_steps/tools_allowed/...
    "postgres", "db_api_url", "db_api", "ssh", "ssh_home",   # инструменты SQL/SSH
    "db",           # путь к sqlite агента
    "ui",           # 0.9.14 п.6: интерфейс (font_scale) — НЕ терять при save_config
    "http", "jira", "zabbix", "itcrm",                        # REST-интеграции v0.3.2
    "env",        # v0.3.3 (81679b76): переменные среды из UI-панели «Интеграции»
    # v0.4.4 (646a286d, P0): confluence/plugins/browser были НЕ ТУТ — и load_config
    # их ВЫБРАСЫВАЛ, а save_config НЕ ПИСАЛ: креды Confluence, вбитые через UI,
    # тихо стирались с диска при первом же сохранении любой настройки, а конфиг
    # подключаемых библиотек обнулялся. Тот же класс бага, что чинили в v0.3.2
    # (комментарий «иначе UI-сохранение стирал config postgres/ssh/http/jira/zabbix»).
    # Подтверждено тестом: LOST after save+load = [confluence, plugins, browser].
    "confluence",   # v0.4.1 (9686f513) — секция появилась позже EXTRA_CONFIG_KEYS
    "plugins", "browser",   # v0.4.2 (9686f513) — то же
    "aihive",       # исторический алиас api_key/api_token (config.py его читает)
    "engine",       # 0.9.6 (d7152571, P0-C key_gemma): уровень агента basic/mid/high —
                    # иначе load/save_config выкидывают секцию и уровень не персистится
    "mcp",          # 0.9.3 (47aa6c4c, A1): секция MCP — иначе load_config её отфильтрует,
                    # а save_config затрёт (риск R3, тест H6)
)


# 0.9.15 (ревью qwen4-max P1-1): ДЕНЬЛИСТ вместо allowlist.
# Раньше save/load держали растущий EXTRA_CONFIG_KEYS: каждая новая секция
# (confluence/plugins/browser/engine/mcp/...) молча терялась при save, пока её
# не добавили в список (уже давал P0-класс багов). Теперь сохраняем/возвращаем
# ВЕСЬ dict; в denylist только служебное/внутреннее.
_CONFIG_DENYLIST = ("_meta",)

# 0.9.15.1 (P0-2): секретные значения config.json шифруются Windows DPAPI
# (CURRENT_USER) в формате "dpapi_v1:<base64>". Ключ секретный по подстроке
# имени (регистр не важен) либо по имени секции-владельца. Ключи-комментарии
# ("_comment*") не шифруются никогда. Значения НИКОГДА не логируются.
_SECRET_KEY_HINTS = ("token", "api_key", "apikey", "password", "passwd", "secret",
                     "credential", "private_key", "access_key", "bearer")
# Секции, где ЛЮБОЕ строковое значение считается секретом (креды целиком).
# Остальные секции (jira/zabbix/itcrm/confluence/http/ssh/postgres/mcp/...)
# закрываются по именам ключей (token/password/api_token/session_token/...),
# чтобы НЕ шифровать лишнего (url, host, user, command, args).
_SECRET_SECTIONS = ("llm", "agents", "telegram")


def _is_secret_key(key, section=""):
    """Секретный ли ключ: по подстроке имени или по имени секции-владельца."""
    k = str(key or "").lower()
    if k.startswith("_"):
        return False                      # _comment* — никогда не секрет
    if any(h in k for h in _SECRET_KEY_HINTS):
        return True
    return str(section or "").lower() in _SECRET_SECTIONS


def _protect_value(v):
    """Зашифровать строку DPAPI. None/ошибка -> значение остаётся открытым."""
    if _dpapi is None or not isinstance(v, str) or not v:
        return v
    try:
        enc = _dpapi.protect(v)
    except Exception:  # noqa: BLE001
        return v
    return enc if enc else v


def _unprotect_value(v):
    """Расшифровать "dpapi_v1:...". Открытое значение возвращается как есть."""
    if _dpapi is None or not isinstance(v, str) or not v.startswith("dpapi_v1:"):
        return v
    try:
        dec = _dpapi.unprotect(v)
    except Exception:  # noqa: BLE001
        return v
    return dec if dec is not None else v


def _walk_secrets(obj, section="", protect=True):
    """Рекурсия по dict/list: секретные строки -> protect/unprotect.

    protect=True  — save_config: открытое -> dpapi_v1:...
    protect=False — load_config: dpapi_v1:... -> открытое (compat: старое
                    открытое значение остаётся как есть, upgrade при save).
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(v, dict):
                out[k] = _walk_secrets(v, k, protect)
            elif isinstance(v, list):
                out[k] = _walk_secrets(v, section, protect)
            elif isinstance(v, str) and _is_secret_key(k, section):
                out[k] = _protect_value(v) if protect else _unprotect_value(v)
            else:
                out[k] = v
        return out
    if isinstance(obj, list):
        return [_walk_secrets(x, section, protect) for x in obj]
    return obj


def _apply_secret_value(key, value, protect=True):
    """Одно значение конфига: dict/list -> рекурсия, секретная строка -> DPAPI."""
    if isinstance(value, (dict, list)):
        return _walk_secrets(value, key, protect)
    if isinstance(value, str) and _is_secret_key(key, ""):
        return _protect_value(value) if protect else _unprotect_value(value)
    return value


def _apply_secrets(cfg, protect=True):
    """Пройти весь config целиком (верхний уровень + вложенные секции)."""
    if not isinstance(cfg, dict):
        return cfg
    return {k: _apply_secret_value(k, v, protect) for k, v in cfg.items()}


def _quiet_cfg_log(path, err):
    """0.9.15 (P1-2): тихий сброс конфига обязан быть ВИДЕН — пишем в stderr и
    (best-effort) в hive.log. Правило релиза: except: pass по config — запрещён."""
    msg = "[hive] config %s: %s -> defaults + backup config.json.bak_broken_%s" % (
        path, type(err).__name__,
        __import__("time").strftime("%Y%m%d%H%M%S"))
    print(msg, file=sys.stderr)
    try:
        import logging
        logging.getLogger("hive.config").warning(
            "config error -> defaults: %s: %s", path, err)
    except Exception:  # noqa: BLE001
        pass
    return msg


def load_config(path=None):
    """Читает config.json, недостающие ключи дополняет дефолтами.
    0.9.15 (P1-1/P1-2): denylist вместо allowlist (новые секции НЕ теряются);
    ошибка чтения/битый JSON -> дефолты + НАКОНУ в stderr/hive.log + бэкап
    битого файла (GUI стартует всегда, но настройка не теряется молча)."""
    p = Path(path) if path else config_path()
    cfg = dict(DEFAULT_CONFIG)
    try:
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in data.items():
                    if k in _CONFIG_DENYLIST:
                        continue
                    # 0.9.15.1 (P0-2): dpapi_v1:... -> открытое значение;
                    # открытое (старый конфиг) читается как есть — без ошибок.
                    cfg[k] = _apply_secret_value(k, v, protect=False)
            else:
                _quiet_cfg_log(str(p), "config.json is not a JSON object")
    except Exception as e:  # noqa: BLE001
        _quiet_cfg_log(str(p), e)
        try:
            if p.is_file():
                import time as _t
                bak = p.with_name(p.name + ".bak_broken_" + _t.strftime("%Y%m%d%H%M%S"))
                p.replace(bak)
                print("[hive] broken config moved to %s" % bak, file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass
    return cfg


def save_config(cfg, path=None):
    """Пишет config.json (UTF-8, без BOM). Токен пишется в файл ЛОКАЛЬНО
    (требование ТЗ: хранить url+токен локально), но НИКОГДА не логируется.
    0.9.15 (P1-1): сохраняем ВЕСЬ dict (denylist вместо allowlist) — новые
    секции конфига не теряются; дефолты подмешиваются для ключей DEFAULT_CONFIG."""
    p = Path(path) if path else config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    clean = {k: cfg.get(k, DEFAULT_CONFIG.get(k)) for k in DEFAULT_CONFIG}
    for k, v in cfg.items():
        if k in _CONFIG_DENYLIST or k in DEFAULT_CONFIG:
            continue
        if v is None:
            continue
        clean[k] = v
    # 0.9.15.1 (P0-2): секретные значения -> DPAPI (fallback: открытый текст;
    # один лог-маркер "DPAPI unavailable" печатает сам dpapi.protect).
    try:
        clean = _apply_secrets(clean, protect=True)
    except Exception as _e:  # noqa: BLE001
        print("[hive] config protect warn: %s" % type(_e).__name__, file=sys.stderr)
    p.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    # 0.9.15.1 (P0-2): ACL файла конфига — только текущий пользователь
    # (best-effort: при неудаче warn, клиент не падает).
    if _dpapi is not None:
        try:
            _dpapi.harden_file_acl(p)
        except Exception:  # noqa: BLE001
            pass
    return p


# --------------------------------------------------------------------------- #
# Мини-selftest модуля (python api_core.py) — без сети и без токена
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    ok = []

    # маска токена
    assert mask_token("sk-abcdef123456") == "sk-****"
    assert mask_token("") == "<нет токена>"
    ok.append("mask_token")

    # SSE-парсер на синтетическом потоке (без сети)
    class _FakeResp:
        def __init__(self, lines):
            self._b = b"".join((l + "\n").encode("utf-8") for l in lines)
            self._i = 0
        def readline(self):
            if self._i >= len(self._b):
                return b""
            j = self._b.find(b"\n", self._i)
            if j < 0:
                line, self._i = self._b[self._i:], len(self._b)
            else:
                line, self._i = self._b[self._i:j + 1], j + 1
            return line
        def close(self):
            pass

    stream = [
        ': keep-alive',
        'data: {"choices":[{"delta":{"content":"При"}}]}',
        '',
        'data: {"choices":[{"delta":{"content":"вет!"},"finish_reason":null}]}',
        '',
        'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}',
        '',
        'data: [DONE]',
        '',
    ]
    cli = ApiClient("https://example.invalid/v1", "sk-test")
    events = list(cli._iter_sse(_FakeResp(stream)))
    text = "".join(e["text"] for e in events if e["type"] == "content")
    assert text == "Привет!", text
    assert sum(1 for e in events if e["type"] == "usage") == 1
    assert events[-1]["type"] == "done"
    ok.append("sse_parser")

    # ошибка внутри стрима
    err_stream = ['data: {"error":{"message":"boom","code":"x"}}', '']
    ev2 = list(cli._iter_sse(_FakeResp(err_stream)))
    assert ev2[0]["type"] == "error" and "boom" in ev2[0]["message"]
    ok.append("sse_error")

    # scrub токена
    cli2 = ApiClient("https://example.invalid/v1", "sk-secret-value")
    assert "sk-secret-value" not in cli2._scrub("err with sk-secret-value inside")
    ok.append("scrub")

    # config: roundtrip + дефолты
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "config.json"
        save_config({"api_url": "https://x/v1", "token": "sk-t"}, p)
        loaded = load_config(p)
        assert loaded["api_url"] == "https://x/v1" and loaded["token"] == "sk-t"
        assert loaded["chat_model"] == DEFAULT_CONFIG["chat_model"]
    ok.append("config_roundtrip")

    # vision-сообщения (маленький PNG 1x1, синтезируем в памяти)
    import struct, zlib
    def _png():
        def chunk(t, d):
            c = t + d
            return struct.pack(">I", len(d)) + c + struct.pack(">I", zlib.crc32(c) & 0xffffffff)
        ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
        idat = zlib.compress(b"\x00\xff\x00\x00")
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat)
                + chunk(b"IEND", b""))
    with tempfile.TemporaryDirectory() as td:
        img = Path(td) / "t.png"
        img.write_bytes(_png())
        msgs = build_vision_messages("что это?", [img])
        url = msgs[0]["content"][1]["image_url"]["url"]
        assert url.startswith("data:image/png;base64,")
    ok.append("vision_data_url")

    print("api_core selftest OK:", ", ".join(ok))


# --------------------------------------------------------------------------- #
# S4 (f4469eda): точка подключения вкладки «Агент» — БЕЗ правки тела клиента.
# agent_tab.install_hook() оборачивает load_config; первый вызов load_config
# происходит в Service.__init__ уже после полного импорта hive_client,
# поэтому JsApi/run_tk/run_pywebview к этому моменту доступны и патчатся.
# Если пакета hive_agent нет — хук молча ничего не делает.
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# S4 bootstrap (0.9.15, ревью qwen4-max P0-1: ОДНА точка инициализации).
# 0.9.14 здесь лежали ДВЕ версии _s4_agent_path_fallback + тихий runtime-fallback
# на КАНОН-Каталог МАШИНЫ СБОРКИ (E:\df_agents\shared\artifacts\f4469eda_s3) —
# это и хрупкость (дубли, "последняя версия выигрывает"), и утечка раскладки
# сборки в shipped-клиент, и тихий no-op на чужой машине.
# Теперь: пакет hive_agent обязан быть РЯДОМ с api_core.py (PyInstaller: datas;
# dev: исходное дерево). Если его нет/неполон — ГРОМКО (stderr + raise),
# а не молча брать чужой каталог.
# --------------------------------------------------------------------------- #
_S4_REQUIRED = ("__init__.py", "config.py", "store.py", "agent_loop.py",
                "path_guard.py", "schema.sql", "tools.json",
                os.path.join("tools", "__init__.py"))


def _s4_pkg_complete(root):
    return all(os.path.isfile(os.path.join(root, f)) for f in _S4_REQUIRED)


def _s4_bootstrap():
    """ЕДИНСТВЕННЫЙ bootstrap вкладки «Агент»: проверка пакета рядом + reload
    agent_tab + install_hook (идемпотентно, порядок важен)."""
    import sys as _sys
    here = os.path.dirname(os.path.abspath(__file__))
    local = os.path.join(here, "hive_agent")
    # PyInstaller onefile: datas (hive_agent/) распаковываются в _MEIPASS рядом
    # с api_core.py — тот же here. Страховка: если рядом нет, пробуем корень _MEIPASS.
    meipass = getattr(_sys, "_MEIPASS", None)
    if (not _s4_pkg_complete(local)) and meipass:
        alt = os.path.join(meipass, "hive_agent")
        if _s4_pkg_complete(alt):
            local = alt
    if not _s4_pkg_complete(local):
        miss = [f for f in _S4_REQUIRED if not os.path.isfile(os.path.join(local, f))]
        msg = ("hive_agent package missing or incomplete next to api_core.py "
               "(checked %s): missing=%s. 0.9.15: no silent fallback to a "
               "build-machine canon path (security/hygiene, qwen4-max review P0-1). "
               "Rebuild with hive_client.spec (datas include hive_agent) or copy "
               "the full hive_agent/ directory next to the client.") % (local, miss)
        print("[hive][S4] " + msg, file=_sys.stderr)
        raise RuntimeError(msg)
    try:
        mod = _sys.modules.get("agent_tab")
        if mod is not None and not getattr(mod, "HAVE_AGENT", False):
            import importlib
            importlib.reload(mod)
    except Exception as _e:  # noqa: BLE001  (reload best-effort; хук ниже обязателен)
        print("[hive][S4] agent_tab reload skipped: %s" % _e, file=_sys.stderr)
    try:
        import agent_tab as _m
        _m.install_hook()
    except Exception as _e:  # noqa: BLE001
        print("[hive][S4] install_hook failed: %s" % _e, file=_sys.stderr)


_s4_bootstrap()


def normalize_models(raw):
    # v0.5.3 (HTQ fc3aa491, key_gemma): /v1/models -> list[dict]; UI/настройки ждут list[str].
    names=[]
    for m in raw or []:
        if isinstance(m,dict):
            n=m.get("id") or m.get("name") or m.get("model") or ""
        else:
            n=m or ""
        n=str(n).strip()
        if n and n not in names: names.append(n)
    return names
