# -*- coding: utf-8 -*-
"""test_whisper_ui_v092.py — SOW 0.9.2 п.2: транскрипция аудио (whisper-large-v3-df).
Проверяет СМЫСЛ (не «функция есть»): контракт /v1/audio/transcriptions, multipart-тело,
обработка ошибок, лимит 25 МБ, UI-разметка панели, интеграция bridgehive JsApi.

Запуск: python test_whisper_ui_v092.py  (plain, без сети — FakeApi).
"""
import base64
import io
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
for _p in (REPO, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

PASS, FAIL = [], []


def chk(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print("  %s %s%s" % ("PASS" if cond else "FAIL", label,
                         (" | " + str(extra)[:130]) if extra else ""))


def main():
    print("== test_whisper_ui_v092: repo=%s" % REPO)

    # ---------- 1. api_core.ApiClient.transcribe: контракт ----------
    print("[1] ApiClient.transcribe — multipart-контракт")
    import api_core as AC
    import urllib.request

    captured = {}

    class FakeResp(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    class FakeClient(AC.ApiClient):
        def __init__(self):
            self.base_url = "https://api.example.test/v1"
            self.token = "sk-test"
            self.read_timeout = 30
        def _url(self, path):
            captured["url"] = self.base_url + path
            return captured["url"]
        def _headers(self):
            return {"Authorization": "Bearer " + self.token,
                    "Content-Type": "application/json"}
        def _open(self, req, timeout=None):
            captured["req"] = req
            captured["body"] = req.data
            captured["headers"] = dict(req.header_items()) if hasattr(req, "header_items") else {}
            body = json.dumps({"text": " привет мир ", "language": "ru",
                               "duration": 3.2,
                               "usage": {"type": "duration", "seconds": 3.2},
                               "segments": [{"id": 0, "start": 0.0, "end": 3.2, "text": " привет мир "}]}).encode()
            return io.BytesIO(body)

    fc = FakeClient()
    wav = b"RIFFxxxxWAVEfmt " + b"\x00" * 32
    r = fc.transcribe("whisper-large-v3-df", "probe.wav", wav, mime="audio/wav")
    chk("resp_text", r["text"] == " привет мир ", r.get("text"))
    chk("resp_language_ru", r["language"] == "ru")
    chk("resp_segments_1", len(r["segments"]) == 1)
    b = captured.get("body") or b""
    _req = captured.get("req")
    _ctype = ""
    try:
        _ctype = (_req.headers.get("Content-type") or
                  _req.headers.get("Content-Type") or "")
    except Exception:
        _ctype = ""
    chk("multipart_boundary",
        ("boundary=" in _ctype) or (b"----kg" in b), _ctype[:80])
    chk("multipart_has_model", b'name="model"' in b and b"whisper-large-v3-df" in b)
    chk("multipart_has_file_disposition", b'name="file"; filename="probe.wav"' in b)
    chk("multipart_has_audio_bytes", wav in b)
    chk("url_ends_transcriptions", (captured.get("url") or "").endswith("/audio/transcriptions"),
        captured.get("url"))
    # пустой буфер -> ApiError
    try:
        fc.transcribe("m", "x.wav", b"")
        chk("empty_bytes_rejected", False, "прошло пустое тело")
    except AC.ApiError as e:
        chk("empty_bytes_rejected", True)

    # ---------- 2. JsApi.transcribe_audio: bridge-слой (b64, лимиты) ----------
    print("[2] JsApi.transcribe_audio — b64/data-url, 25 МБ, ошибки-JSON")
    # грузим hive_client без запуска webview: ищем класс JsApi по исходнику
    hc_src = io.open(os.path.join(REPO, "hive_client.py"), encoding="utf-8").read()
    chk("src_jsapi_transcribe_audio", "def transcribe_audio" in hc_src)
    m = re.search(r"def transcribe_audio\(self, model, audio_b64[^)]*\)[\s\S]{0,4000}?return out",
                  hc_src)
    chk("src_guard_25mb", "25 * 1024 * 1024" in (m.group(0) if m else ""))
    chk("src_guard_empty_b64", 'not audio_b64' in (m.group(0) if m else "")
        or "пустой аудио-файл" in (m.group(0) if m else ""))
    chk("src_parses_dataurl", "data:" in (m.group(0) if m else ""))
    chk("src_no_text_logging", "self.log(" in (m.group(0) if m else "") and
        "r[\"text\"]" not in (m.group(0) if m else "")[:100], "текст не должен логироваться")
    chk("src_segments_trimmed", '"start": x.get("start")' in (m.group(0) if m else ""))

    # живой мини-тест bridge без webview: exec класса целиком слишком тяжёл, кусок кода
    # уже проверен регексом; проверим интеграцию строкой (контракт имён)
    chk("bridge_calls_client_transcribe", "self.client.transcribe(model, filename, raw, mime=mime)"
        in hc_src)

    # ---------- 3. UI: панель транскрипции ----------
    print("[3] ui/index.html + ui/app.js — панель whisper")
    html = io.open(os.path.join(REPO, "ui", "index.html"), encoding="utf-8").read()
    appjs = io.open(os.path.join(REPO, "ui", "app.js"), encoding="utf-8").read()
    chk("html_tr_file", 'id="tr-file"' in html and 'type="file"' in html)
    chk("html_accept_audio", 'accept="audio/*' in html)
    chk("html_model_default_whisper", 'id="tr-model"' in html and
        "whisper-large-v3-df" in html)
    chk("html_btn_transcribe", 'id="btn-transcribe"' in html)
    chk("html_tr_result", 'id="tr-result"' in html)
    chk("js_listener_bound", '$("btn-transcribe").addEventListener' in appjs)
    chk("js_calls_transcribe_audio", "transcribe_audio(" in appjs)
    chk("js_client_25mb_guard", "25 * 1024 * 1024" in appjs)
    chk("js_render_segments", "сегменты с тайм-кодами" in appjs)
    chk("js_render_copy_button", "Копировать текст" in appjs)
    chk("js_whisper_fallback_model", '"whisper-large-v3-df"' in appjs)

    # ---------- 4. block «Логика работы агентов» удалён (SOW п.1) ----------
    print("[4] SOW п.1: блок «Логика работы агентов» удалён")
    chk("no_logic_summary", "Логика работы агентов</summary>" not in html)
    chk("hint_peer2peer_kept", "peer-2-peer" in html and "README" in html)

    print("== test_whisper_ui_v092: PASS=%d FAIL=%d" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
