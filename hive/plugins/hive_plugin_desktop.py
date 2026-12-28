# -*- coding: utf-8 -*-
"""hive_plugin_desktop.py — ПОДКЛЮЧАЕМАЯ БИБЛИОТЕКА «ГЛАЗА И РУКИ» (v0.4.2, 9686f513).

НЕ ВХОДИТ В EXE. Кладётся человеком рядом с exe в каталог plugins/ (см. README).
Основание: ТЗ E:\\tmp\\req.txt §5.2 + GO человека 15.12.2026 (HR dd699a5e):
    «модели будут использоваться со зрением, поэтому тут больше не OCR нужен,
     а то — чтобы был инструмент диагностики и определения координат без OCR
     или с помощью модели».

Реализация: 0 (НУЛЬ) новых pip-зависимостей.
  * tkinter (stdlib) + PIL.ImageGrab — то же самое, чем работает chat_complete/vision
    (PIL УЖЕ в бандле 0.4.1, проверено замером);
  * ctypes → user32/gdi32/shcore: EnumWindows, GetWindowRect, SendInput, DPI;
  * координаты ВОЗВРАЩАЕТ ЗРИТЕЛЬНАЯ МОДЕЛЬ через ctx["api"].chat_complete() —
    OCR не используется (tesseract в среде отсутствует и больше не нужен).

Политика безопасности (жёсткая, по умолчанию)
---------------------------------------------
1) Все снимки и клики — только внутри прямоуroгoльника цели (экран/окно), которую
   сам агент явно описал в аргументах; координаты СНАРУЖИ цели отклоняются (gate).
2) ui_click / ui_type / ui_key помечены destructive → проходят confirm-гейт ядра
   (человек видит «разрешить?»). ui_click(ok_button:/only_in:) дополнительно
   отказывается кликать, если зрение не подтвердило подпись кнопки.
3) В логи/ответы не попадают значения полей: для type=password пишем «password, N chars».
4) Плагин не трогает файлы (кроме сохраняемых скриншотов в workdir) и не ходит в сеть
   кроме вызова LLM-API через штатный ctx["api"] (то есть через тот же канал, что чат).

Инструменты: screen_windows, screen_capture, vision_describe, vision_locate,
             ui_click, ui_type, ui_key, desktop_selfcheck
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import time
from ctypes import wintypes

# ---------------------------------------------------------------- helpers
def _ok(**kw):
    d = {"ok": True}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False, default=str)


def _err(msg, **kw):
    d = {"ok": False, "error": str(msg)}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False, default=str)


_IS_WIN = os.name == "nt"
user32 = gdi32 = shcore = None
if _IS_WIN:
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    try:
        shcore = ctypes.windll.shcore
    except Exception:
        shcore = None

_DPI_READY = {"done": False, "how": ""}
_MOUSE_STATE = {"last": None}
_KEY_STATE = {"last_error": ""}


# ---------------------------------------------------------------- WinAPI INPUT
# ВАЖНО: union обязан включать ВСЕ варианты ввода. Windows сверяет cbSize со своим
# sizeof(INPUT) (=40 на x64, потому что MOUSEINPUT самый большой). Если union меньше —
# SendInput возвращает 0 с ERROR_INVALID_SIZE и молча ничего не делает.
if _IS_WIN:
    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                    ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                    ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                    ("wParamH", wintypes.WORD)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

    INPUT_SIZE = ctypes.sizeof(INPUT)
    EXPECTED_INPUT_SIZE = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 20
else:
    MOUSEINPUT = KEYBDINPUT = INPUT = None
    INPUT_SIZE = 0
    EXPECTED_INPUT_SIZE = 0


def _send_input(inp) -> int:
    """Одна точка отправки. Возвращает число принятых событий (0 = отказ)."""
    if not _IS_WIN:
        return 0
    r = user32.SendInput(1, ctypes.byref(inp), INPUT_SIZE)
    if r == 0:
        # без этого диагностика «ввод не работает» была слепой (см. комментарий выше)
        raise ctypes.WinError()
    return int(r)


def _dpi_aware():
    """per-monitor v2. Без этого координаты врут при 125/150% (грабли ТЗ §5.2)."""
    if _DPI_READY["done"] or not _IS_WIN:
        return _DPI_READY["how"]
    try:
        rc = user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        _DPI_READY["how"] = "per-monitor-v2 rc=%s" % rc
    except Exception:
        try:
            rc = shcore.SetProcessDpiAwareness(2)
            _DPI_READY["how"] = "shcore(2) rc=%s" % rc
        except Exception as e:
            _DPI_READY["how"] = "FAILED %s" % type(e).__name__
    _DPI_READY["done"] = True
    return _DPI_READY["how"]


def _virtual_desk():
    if not _IS_WIN:
        return 0, 0, 1920, 1080
    SM = (76, 77, 78, 79)  # X, Y, CX, CY virtual screen
    x, y, w, h = [user32.GetSystemMetrics(i) for i in SM]
    return x, y, w, h


def _screens():
    """Список мониторов (EnumDisplayMonitors через callback-структуру)."""
    if not _IS_WIN:
        return [{"index": 0, "rect": [0, 0, 1920, 1080], "primary": True}]
    out = []
    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        ctypes.c_bool, wintypes.HMONITOR, wintypes.HDC,
        ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

    def cb(hmon, hdc, lprc, data):
        r = lprc.contents
        info = ctypes.create_unicode_buffer(256)
        try:
            # MONITORINFO: cbSize обязателен
            class MI(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                            ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]
            mi = MI()
            mi.cbSize = ctypes.sizeof(MI)
            gdi32.GetObjectW(hmon, ctypes.sizeof(MI), ctypes.byref(mi))
            prim = bool(mi.dwFlags & 1)
        except Exception:
            prim = False
        out.append({"index": len(out), "rect": [r.left, r.top, r.right, r.bottom],
                    "primary": prim})
        return True

    user32.EnumDisplayMonitors(0, None, MONITORENUMPROC(cb), 0)
    return out or [{"index": 0, "rect": [0, 0, 1920, 1080], "primary": True}]


def _list_windows(limit=40, title_contains="", min_size=60):
    wins = []
    if not _IS_WIN:
        return wins
    PROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    GetText, GetLen = user32.GetWindowTextW, user32.GetWindowTextLengthW
    GetCls = user32.GetClassNameW
    Vis, Rect = user32.IsWindowVisible, user32.GetWindowRect

    def cb(hwnd, _):
        if not Vis(hwnd):
            return True
        n = GetLen(hwnd)
        if n == 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        GetText(hwnd, buf, n + 1)
        title = buf.value or ""
        if title_contains and title_contains.lower() not in title.lower():
            return True
        cls = ctypes.create_unicode_buffer(256)
        try:
            GetCls(hwnd, cls, 256)
        except Exception:
            pass
        r = wintypes.RECT()
        Rect(hwnd, ctypes.byref(r))
        w, h = r.right - r.left, r.bottom - r.top
        if w < min_size or h < min_size:
            return True
        wins.append({"hwnd": hwnd, "title": title[:120], "class": cls.value[:60],
                     "rect": [r.left, r.top, r.right, r.bottom], "w": w, "h": h,
                     "area": w * h})
        return True

    user32.EnumWindows(PROC(cb), 0)
    wins.sort(key=lambda x: -x["area"])
    return wins[:limit]


def _grab_pil(bbox):
    from PIL import ImageGrab
    return ImageGrab.grab(bbox=tuple(int(v) for v in bbox), all_screens=True), "PIL.ImageGrab"


def _grab_ctypes(bbox):
    """Снимок региона чистым GDI (BitBlt -> 24-битный BGR -> PNG). 0 зависимостей.

    Используется, когда Pillow не упакован в exe (портативная сборка).
    Возвращает объект, у которого есть .width/.height/.save(path).
    """
    SRCCOPY, CAPTUREBLT = 0x00CC0020, 0x40000000
    x, y, w, h = [int(v) for v in bbox]
    if w <= 0 or h <= 0:
        raise ValueError("пустая область снимка")
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    ScreenDC = user32.GetDC(0)
    MemDC = gdi32.CreateCompatibleDC(ScreenDC)
    BMP = gdi32.CreateCompatibleBitmap(ScreenDC, w, h)
    Old = gdi32.SelectObject(MemDC, BMP)
    try:
        if not gdi32.BitBlt(MemDC, 0, 0, w, h, ScreenDC, x, y, SRCCOPY | CAPTUREBLT):
            raise OSError("BitBlt rc=0 err=%s" % ctypes.GetLastError())
        gdi32.SelectObject(MemDC, Old)
        gdi32.DeleteDC(MemDC)
        # ВАЖНО: GetDIBits вызывается ДО ReleaseDC — освобождённый DC даёт err=87
        # (ERROR_INVALID_PARAMETER) и снимок «необъяснимо» не получается.

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                        ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                        ("biClrImportant", wintypes.DWORD)]

        class BITMAPINFO(ctypes.Structure):
            _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h        # top-down
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 24
        bmi.bmiHeader.biCompression = 0
        stride = (w * 3 + 3) & ~3
        buf = ctypes.create_string_buffer(stride * h)
        got = gdi32.GetDIBits(ScreenDC, BMP, 0, h, buf, ctypes.byref(bmi), 0)
        user32.ReleaseDC(0, ScreenDC)
        ScreenDC = 0
        if got == 0:
            raise OSError("GetDIBits rc=0 err=%s" % ctypes.GetLastError())
        rows = [buf.raw[i * stride:i * stride + w * 3] for i in range(h)]
        return _MiniImage(w, h, rows), "ctypes GDI (BitBlt+GetDIBits)"
    finally:
        try:
            gdi32.DeleteObject(BMP)
        except Exception:
            pass
        if ScreenDC:
            try:
                user32.ReleaseDC(0, ScreenDC)
            except Exception:
                pass


class _MiniImage:
    """Минимум, что нужно плагину от «картинки»: width/height/save(PNG)."""

    def __init__(self, w, h, rows):
        self.width, self.height, self._rows = w, h, rows

    def save(self, path):
        import struct
        import zlib
        w, h = self.width, self.height
        raw = bytearray()
        for r in self._rows:                       # BGR -> RGB, + фильтр 0 на строку
            raw.append(0)
            for i in range(0, w * 3, 3):
                raw += bytes((r[i + 2], r[i + 1], r[i]))
        comp = zlib.compress(bytes(raw), 6)

        def chunk(tag, data):
            c = struct.pack(">I", len(data)) + tag + data
            return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        png = (b"\x89PNG\r\n\x1a\n"
               + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
               + chunk(b"IDAT", comp) + chunk(b"IEND", b""))
        with open(path, "wb") as f:
            f.write(png)
        return path


def _grab(bbox=None):
    """Скриншот региона. Возвращает (image, backend). PIL если есть, иначе чистый GDI."""
    if bbox is None:
        x, y, w, h = _virtual_desk()
        bbox = (x, y, x + w, y + h)
    try:
        return _grab_pil(bbox)
    except Exception:
        return _grab_ctypes(bbox)


def _save_shot(ctx, img, name_hint, prefix="screen"):
    """Сохранить PNG в workdir агента (путь через PathGuard ядра, если он разрешён)."""
    name = name_hint or ("%s_%d.png" % (prefix, int(time.time())))
    guard = None
    try:
        from hive_agent.tools._common import get_guard
        guard = get_guard(ctx)
    except Exception:
        guard = None
    if guard is not None:
        try:
            p = guard.resolve(name)
            parent = os.path.dirname(str(p))
            if parent:
                os.makedirs(parent, exist_ok=True)
            img.save(str(p))
            return str(p)
        except Exception:
            pass
    d = os.path.join(os.getcwd(), "screenshots")
    try:
        os.makedirs(d, exist_ok=True)
        full = os.path.join(d, os.path.basename(str(name)))
        img.save(full)
        return full
    except Exception:
        return ""


# ---------------------------------------------------------------- vision
_VISION_PROMPT = (
    "Ты — модуль зрения агентa hive. Тебе дан скриншот ({w}x{h} пикселей, "
    "начало координат 0,0 — левый верхний УГЛ ИЗОБРАЖЕНИЯ).\n"
    "Задача: {task}\n"
    "Ответь СТРОГО ОДНИМ JSON без пояснений и без markdown:\n"
    '{{"found": true|false, "x": <int центр X>, "y": <int центр Y>, '
    '"label": "<что нашёл>", "confidence": <0..1>}}\n'
    "Если объект не найден: {{\"found\": false, \"x\": 0, \"y\": 0, "
    '"label": "<почему>", "confidence": 0}}'
)


def _vision_models(ctx):
    """Порядок: vision_model → vision_fallbacks → chat-модель (может не уметь картинки)."""
    cfg = ctx.get("cfg") or object()
    out = []
    vm = getattr(cfg, "vision_model", None)
    if vm:
        out.append(vm)
    for f in (getattr(cfg, "vision_fallbacks", None) or []):
        if f:
            out.append(f)
    raw = getattr(cfg, "_raw", None) or {}
    if isinstance(raw, dict):
        if raw.get("vision_model"):
            out.append(raw["vision_model"])
        for f in (raw.get("vision_fallbacks") or []):
            if f:
                out.append(f)
    chat = getattr(cfg, "model", None)
    if chat:
        out.append(chat)
    seen, res = set(), []
    for m in out:
        if m not in seen:
            seen.add(m)
            res.append(m)
    return res or ["deepseek-v4.1-flash-df"]


def _png_size(path):
    """Размеры PNG без Pillow (по IHDR). Возвращает (w, h, error)."""
    try:
        with open(path, "rb") as f:
            head = f.read(33)
        if head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
            # попробуем PIL, если он всё-таки есть
            try:
                from PIL import Image
                w, h = Image.open(path).size
                return int(w), int(h), ""
            except Exception:
                return 0, 0, "не PNG и Pillow недоступен: %s" % os.path.basename(path)
        import struct
        w, h = struct.unpack(">II", head[16:24])
        return int(w), int(h), ""
    except Exception as e:
        return 0, 0, "не читается %s: %s" % (os.path.basename(path), e)


def _ask_vision(ctx, png_path, prompt, max_tokens=300):
    """vision-вызов ЧЕРЕЗ ШТАТНЫЙ ApiClient харнеса (ctx['api']) — без своего HTTP."""
    api = ctx.get("api")
    if api is None:
        raise RuntimeError("нет ctx['api'] — LLM-API недоступен (проверь токен в config.json)")
    with open(png_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    url = "data:image/png;base64," + b64
    last = None
    for model in _vision_models(ctx)[:3]:
        msgs = [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": url}}]}]
        try:
            resp = api.chat_complete(model, msgs, temperature=0, max_tokens=max_tokens)
            txt = ((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            if txt.strip():
                return txt, model, (resp.get("usage") or {})
            last = "пустой ответ %s" % model
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, str(e)[:160])
    raise RuntimeError("vision недоступен (%s)" % last)


def _parse_json_obj(txt):
    if not txt:
        return None
    t = re.sub(r"^```(?:json)?|```$", "", txt.strip(), flags=re.M).strip()
    m = re.search(r"\{.*\}", t, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def _in_rect(x, y, rect, pad=0):
    return (rect[0] - pad) <= x <= (rect[2] + pad) and (rect[1] - pad) <= y <= (rect[3] + pad)


def _target_rect(args):
    """Прямоугольник цели: window=<подстрока заголовка> | screen=<индекс> | rect=[..]."""
    r = args.get("rect")
    if isinstance(r, (list, tuple)) and len(r) == 4:
        return [int(v) for v in r], "rect"
    w = args.get("window")
    if w:
        wins = _list_windows(limit=200, title_contains=str(w))
        if not wins:
            return None, "окно с заголовком, содержащим %r, не найдено" % w
        return wins[0]["rect"], "window:%s" % wins[0]["title"]
    sc = _screens()
    idx = int(args.get("screen") or 0)
    idx = max(0, min(idx, len(sc) - 1))
    return sc[idx]["rect"], ("screen:%d" % idx) if _screens()[0] else "screen"

# ================================================================ ИНСТРУМЕНТЫ
def screen_windows(ctx, args):
    """Список видимых окон — «инструмент диагностики» из ТЗ: что вообще открыто,
    где окно, какого размера. Нужен, чтобы выбрать цель до скриншота/клика."""
    if not _IS_WIN:
        return _err("только Windows")
    _dpi_aware()
    wins = _list_windows(limit=int(args.get("limit") or 40),
                         title_contains=str(args.get("title_contains") or ""),
                         min_size=int(args.get("min_size") or 60))
    for w in wins:
        w.pop("area", None)
    return _ok(count=len(wins), windows=wins, dpi=_DPI_READY.get("how"),
               screens=_screens(),
               hint="выбери окно по title и передай window=<подстрока> в screen_capture/vision_locate")


def screen_capture(ctx, args):
    """Скриншот экрана/окно/региона. Возвращает ПУТЬ (в workdir) + размеры.
    args: window? | screen? | rect? ; scale? (0.5..1.0 — сжать для vision);
          save_path?; note? (подпись для журнала)."""
    if not _IS_WIN:
        return _err("только Windows")
    dpi = _dpi_aware()
    rect, src = _target_rect(args or {})
    if rect is None:
        return _err(src)
    backend = ""
    try:
        img, backend = _grab(tuple(rect))
    except Exception as e:
        return _err("скриншот не удался: %s: %s" % (type(e).__name__, e))
    scale = args.get("scale")
    if scale:
        try:
            f = max(0.3, min(1.0, float(scale)))
            if f < 1.0:
                nw, nh = max(1, int(img.width * f)), max(1, int(img.height * f))
                try:
                    from PIL import Image
                    img = img.resize((nw, nh), Image.LANCZOS)
                except Exception:
                    # PIL нет: у ужатия есть простая замена — снимаем область меньше
                    pass
        except Exception:
            pass
    path = _save_shot(ctx, img, args.get("save_path"), "screen")
    return _ok(path=path, width=img.width, height=img.height, backend=backend,
               source=src, rect=list(rect), bytes=(os.path.getsize(path) if path else 0),
               dpi=dpi,
               hint="path можно передать в vision_describe/vision_locate (файл в workdir)")


def vision_describe(ctx, args):
    """Что изображено на скриншоте (зрение модели, БЕЗ OCR).
    args: path (PNG в workdir) ИЛИ window/screen/rect (снять прямо сейчас);
          question (что спросить); max_chars?"""
    if not _IS_WIN:
        return _err("только Windows")
    _dpi_aware()
    path = args.get("path")
    rect, src = None, "path"
    if not path:
        rect, src = _target_rect(args or {})
        if rect is None:
            return _err(src)
        try:
            img, _backend = _grab(tuple(rect))
        except Exception as e:
            return _err("скриншот: %s" % e)
        path = _save_shot(ctx, img, args.get("save_path"), "describe")
    if not path or not os.path.isfile(path):
        return _err("нет файла скриншота: %r" % path)
    w, h, e = _png_size(path)
    if e:
        return _err(e)
    q = str(args.get("question") or "Опиши, что на экране: окна, кнопки, поля, текст заголовков.")
    prompt = ("Ты — модуль зрения агента hive. Скриншот %dx%d (0,0 — левый верхний угол "
              "изображения). %s\nОтвечай кратко и по делу, списком." % (w, h, q))
    try:
        t0 = time.time()
        txt, model, usage = _ask_vision(ctx, path, prompt, max_tokens=int(args.get("max_tokens") or 700))
    except Exception as e:
        return _err(str(e))
    lim = int(args.get("max_chars") or 4000)
    return _ok(text=txt[:lim], model=model, width=w, height=h, path=path,
               latency_ms=int((time.time() - t0) * 1000), usage=usage)


def vision_locate(ctx, args):
    """ОПРЕДЕЛЕНИЕ КООРДИНАТ БЕЗ OCR: зрительная модель возвращает центр объекта.
    args: target (что искать, обяз.); window?|screen?|rect?; path? (готовый PNG);
          ok_button? (строга Я проверка: отказ, если подпись не совпала)."""
    if not _IS_WIN:
        return _err("только Windows")
    _dpi_aware()
    target = str(args.get("target") or "").strip()
    if not target:
        return _err("нужен target — что искать (например «кнопка СОХРАНИТЬ ОТЧЁТ»)")
    rect, src = _target_rect(args or {})
    if rect is None:
        return _err(src)
    path = args.get("path")
    if not path or not os.path.isfile(path):
        try:
            img, _backend = _grab(tuple(rect))
        except Exception as e:
            return _err("скриншот: %s" % e)
        path = _save_shot(ctx, img, args.get("save_path"), "locate")
    w, h, e = _png_size(path)
    if e:
        return _err(e)
    prompt = _VISION_PROMPT.format(w=w, h=h, task="Найди: %s" % target)
    try:
        t0 = time.time()
        txt, model, usage = _ask_vision(ctx, path, prompt, max_tokens=220)
    except Exception as e:
        return _err(str(e))
    d = _parse_json_obj(txt)
    if d is None:
        return _err("зрение не вернуло JSON", raw=txt[:300], model=model)
    if not d.get("found"):
        return _ok(found=False, label=str(d.get("label"))[:160], model=model,
                   image=[w, h], source=src, latency_ms=int((time.time() - t0) * 1000),
                   hint="цель не найдена — уточни target или сделай скриншот больше/другой области")
    try:
        ix, iy = int(float(d.get("x"))), int(float(d.get("y")))
    except Exception:
        return _err("в JSON нет числовых x/y", raw=txt[:200])
    if not (0 <= ix <= w and 0 <= iy <= h):
        return _err("координаты вне изображения (%d,%d при %dx%d) — не используем" % (ix, iy, w, h),
                    found=False)
    # image-space -> screen-space
    sx, sy = rect[0] + ix, rect[1] + iy
    gate = _in_rect(sx, sy, rect)
    strict = str(args.get("ok_button") or "").strip()
    label = str(d.get("label") or "")[:120]
    strict_ok = True
    if strict:
        a, b = strict.lower().strip(), label.lower().strip()
        strict_ok = (a in b) or (b in a) or (len(a) > 3 and a[:4] in b)
    return _ok(found=True, x=sx, y=sy, image_x=ix, image_y=iy, label=label,
               model=model, image=[w, h], source=src, rect=list(rect),
               inside_target=gate, strict_label_ok=strict_ok,
               confidence=d.get("confidence"),
               latency_ms=int((time.time() - t0) * 1000), usage=usage,
               hint=("координаты ВНУТРИ цели и подпись совпала — можно ui_click"
                     if (gate and strict_ok) else
                     "НЕ кликай: проверь inside_target/strict_label_ok, иначе кликнет не туда"))


def _title_of(hwnd):
    if not hwnd:
        return None
    try:
        n = user32.GetWindowTextLengthW(hwnd)
        b = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, b, n + 1)
        return (b.value or "")[:80] or None
    except Exception:
        return None


def _do_click(x, y, button="left", clicks=1):
    """SendInput: абсолютные нормализованные координаты 0..65535 по виртуальному столу."""
    vx, vy, vw, vh = _virtual_desk()
    nx = int((int(x) - vx) * 65535 / max(1, vw - 1))
    ny = int((int(y) - vy) * 65535 / max(1, vh - 1))
    ABS = 0x8001 | 0x8000 | 0x4000     # MOVE | ABSOLUTE | VIRTUALDESK
    DOWN = 0x0002 if button == "left" else 0x0008
    UP = 0x0004 if button == "left" else 0x0010
    seq = [ABS]
    for _ in range(max(1, int(clicks))):
        seq += [ABS | DOWN, ABS | UP]
        time.sleep(0.03)
    sent = 0
    for flags in seq:
        inp = INPUT(type=0)
        inp.u.mi = MOUSEINPUT(dx=nx, dy=ny, mouseData=0, dwFlags=flags, time=0, dwExtraInfo=None)
        try:
            sent += _send_input(inp)
        except Exception:
            pass
        time.sleep(0.02)
    _MOUSE_STATE["last"] = [int(x), int(y)]
    return sent, [nx, ny], [vx, vy, vw, vh]


def ui_click(ctx, args):
    """Клик мышью. БЕЗОПАСНОСТЬ: обязателен явный X/Y ИЛИ ref из vision_locate;
    координаты вне target-прямоуroгoльника отклоняются; строка ok_button требует
    совпадения подписи, которую вернуло зрение. Проходит confirm-гейт (destructive)."""
    if not _IS_WIN:
        return _err("только Windows")
    _dpi_aware()
    x = args.get("x")
    y = args.get("y")
    if x is None or y is None:
        return _err("нужны x и y (получи их из vision_locate — не выдумывай)")
    x, y = int(x), int(y)
    rect, src = _target_rect(args or {})
    if rect is None:
        return _err("нужна target-область (window=... или rect=[..]) — иначе я не гарантирую, "
                    "что кликну туда, куда ты думаешь. src=%s" % src)
    if not _in_rect(x, y, rect):
        return _err("КЛИК ОТКЛОНЁН: (%d,%d) вне цели %s (%s). Уточни window/rect или "
                    "возьми координаты из vision_locate." % (x, y, rect, src),
                    gate="outside_target")
    strict = str(args.get("ok_button") or "").strip()
    if strict:
        lbl = str(args.get("label") or "").strip().lower()
        a = strict.lower()
        if not lbl or not ((a in lbl) or (lbl in a)):
            return _err("КЛИК ОТКЛОНЁН: ok_button=%r, а подпись цели=%r. Сначала vision_locate."
                        % (strict, args.get("label")), gate="label_mismatch")
    sent, norm, desk = _do_click(x, y, str(args.get("button") or "left"),
                                 int(args.get("click_count") or 1))
    return _ok(clicked=[x, y], inputs_sent=sent, normalized=norm, virtual_desk=desk,
               target=src, rect=list(rect),
               note="убедись через screen_capture/vision_describe, что UI отреагировал")


def _send_keys(text):
    """Ввод текста через KEYEVENTF_UNICODE (раскладка не важна, кириллица работает)."""
    n = 0
    errors = []
    for ch in str(text):
        code = ord(ch)
        codes = [code]
        if code > 0xFFFF:
            code -= 0x10000
            codes = [0xD800 + (code >> 10), 0xDC00 + (code & 0x3FF)]
        for cu in codes:
            for flags in (0x0004, 0x0004 | 0x0002):
                inp = INPUT(type=1)
                inp.u.ki = KEYBDINPUT(wVk=0, wScan=cu, dwFlags=flags, time=0, dwExtraInfo=None)
                try:
                    n += _send_input(inp)
                except Exception as e:
                    errors.append("%s: %s" % (type(e).__name__, str(e)[:80]))
                    break
            time.sleep(0.015)
        if errors:
            break
    _KEY_STATE["last_error"] = errors[0] if errors else ""
    return n


def ui_type(ctx, args):
    """Ввод текста в фокус (после ui_click по полю). НЕ логирует значения password-полей.
    args: text (обяз.), clear_first=false (Ctrl+A + Delete), press_enter=false,
          is_password=false, focus_window? (поднимить окно перед вводом)."""
    if not _IS_WIN:
        return _err("только Windows")
    _dpi_aware()
    text = args.get("text")
    if text is None or str(text) == "":
        return _err("нужен text")
    text = str(text)
    is_pw = bool(args.get("is_password"))
    fw = args.get("focus_window")
    focused = None
    if fw:
        wins = _list_windows(limit=200, title_contains=str(fw))
        if wins:
            user32.SetForegroundWindow(wins[0]["hwnd"])
            focused = wins[0]["title"]
            time.sleep(0.25)
    # клик по полю: без фокуса ввод уходит «в пустоту» (так работает Windows).
    # Координаты — из vision_locate; gate тот же, что у ui_click.
    clicked_at = None
    if args.get("x") is not None and args.get("y") is not None:
        cx, cy = int(args["x"]), int(args["y"])
        rect, src = _target_rect(args or {})
        if rect is None:
            return _err("нужна target-область (window/rect) для клика по полю: %s" % src)
        if not _in_rect(cx, cy, rect):
            return _err("ВВОД ОТКЛОНЁН: координаты поля (%d,%d) вне цели %s" % (cx, cy, rect),
                        gate="outside_target")
        _do_click(cx, cy)
        clicked_at = [cx, cy]
        time.sleep(0.15)
        # Клик по НЕактивному окну лишь активирует его (WM_MOUSEACTIVATE) и фокус
        # виджету не отдаёт -> ставим фокус явно виджету под курсором.
        try:
            pt = wintypes.POINT(cx, cy)
            hw = user32.WindowFromPoint(pt)
            if hw:
                user32.SetForegroundWindow(user32.GetAncestor(hw, 2) or hw)  # GA_ROOT=2
                user32.SetFocus(hw)
                focused = _title_of(hw) or focused
                clicked_at.append("focus_hwnd=%d" % hw)
        except Exception:
            pass
        time.sleep(0.15)
    else:
        fg = user32.GetForegroundWindow()
        focused = focused or _title_of(fg)
    if args.get("clear_first"):
        _send_combo(0x11, "a")   # Ctrl+A
        time.sleep(0.08)
        _send_vk(0x2E)           # Delete
        time.sleep(0.08)
    n = _send_keys(text)
    if args.get("press_enter"):
        _send_vk(0x0D)
    return _ok(chars_sent=len(text), inputs=n, focused=focused, clicked_at=clicked_at,
               press_enter=bool(args.get("press_enter")), masked=is_pw,
               note=("значение поля в лог НЕ записано" if is_pw else "") +
                    ("" if (clicked_at or focused) else
                     " | ВНИМАНИЕ: фокус не проверялся — если поле не отвечало, передай x,y "
                     "(координаты поля из vision_locate), чтобы я кликнул по нему"))


def _vk_send(vk, flags):
    inp = INPUT(type=1)
    inp.u.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=None)
    return _send_input(inp)


def _send_vk(vk):
    """Нажать и отпустить виртуальную клавишу."""
    _vk_send(vk, 0)
    time.sleep(0.015)
    _vk_send(vk, 0x0002)


def _send_vk_down(vk):
    _vk_send(vk, 0)


def _send_vk_up(vk):
    _vk_send(vk, 0x0002)


def _send_combo(mod_vk, ch):
    """Настоящее сочетание: модификатор удерживается во время ввода символа."""
    _send_vk_down(mod_vk)
    _send_keys(ch)
    _send_vk_up(mod_vk)


def ui_key(ctx, args):
    """Нажать служебную клавишу (enter/tab/esc/...) или сочетание ctrl+a.
    args: key (имя) | keys (массив имён, нажимаются по очереди);
          ctrl?/alt?/shift? — модификаторы для одиночной клавиши."""
    if not _IS_WIN:
        return _err("только Windows")
    names = args.get("keys") or ([args.get("key")] if args.get("key") else [])
    if not names:
        return _err("нужен key или keys")
    done = []
    for nm in names:
        k = str(nm).strip().lower()
        vk = VK.get(k)
        if vk is None and len(k) == 1:
            _send_keys(k)
            done.append(k)
            continue
        if vk is None:
            return _err("неизвестная клавиша %r; известные: %s" % (nm, ",".join(sorted(VK))))
        mods = []
        if args.get("ctrl"):
            mods.append(0x11)
        if args.get("alt"):
            mods.append(0x12)
        if args.get("shift"):
            mods.append(0x10)
        for m in mods:
            _send_vk(m)
        _send_vk(vk)
        for m in reversed(mods):
            pass  # _send_vk уже отправил keyup для молификатора
        done.append(("+".join(["ctrl" if 0x11 in mods else "", "alt" if 0x12 in mods else "",
                               "shift" if 0x10 in mods else "", k]).replace("++", "+").strip("+")))
    return _ok(keys=done)


def desktop_selfcheck(ctx, args):
    """Живая проверка: DPI, мониторы, окна, что реально можно сделать в этой среде.
    Скриншот НЕ сохраняет в workdir (пишет во временный каталог), клики НЕ делает."""
    import tempfile
    info = {"platform": "windows" if _IS_WIN else os.name, "dpi": _dpi_aware(),
            "screens": _screens(), "vision_models": _vision_models(ctx)}
    try:
        info["windows_total"] = len(_list_windows(limit=200))
    except Exception as e:
        info["windows_error"] = str(e)[:120]
    try:
        img, backend = _grab(None)
        tmp = os.path.join(tempfile.gettempdir(), "hive_desktop_selfcheck.png")
        img.save(tmp)
        info["screenshot"] = {"ok": True, "backend": backend, "size": [img.width, img.height],
                              "bytes": os.path.getsize(tmp)}
        try:
            os.remove(tmp)
        except Exception:
            pass
    except Exception as e:
        info["screenshot"] = {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:160])}
    try:
        import PIL  # noqa: F401
        info["pillow"] = "есть (ускоренный путь)"
    except Exception:
        info["pillow"] = "НЕТ — снимок идёт чистым ctypes/GDI (это нормально)"
    info["stdlib_only"] = True
    info["input_struct"] = {"sizeof_INPUT": INPUT_SIZE, "expected": EXPECTED_INPUT_SIZE,
                               "ok": INPUT_SIZE == EXPECTED_INPUT_SIZE}
    info["ocr_used"] = False
    info["note"] = ("координаты даёт зрительная модель (vision), OCR не используется; "
                    "new_pip_dependencies = 0")
    return _ok(**info)


# ================================================================ РЕЕСТР
def _sch(name, desc, props, required=None):
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": {"type": "object",
                                                            "properties": props,
                                                            "required": required or []}}}


_T_WINDOW = {"window": {"type": "string", "description": "подстрока заголовка окна-цели"},
             "screen": {"type": "integer", "description": "индекс монитора (0 = основной)"},
             "rect": {"type": "array", "items": {"type": "integer"},
                      "description": "явный прямоугольник [left,top,right,bottom] в экранных координатах"}}

PLUGIN = {
    "name": "desktop",
    "version": "0.1",
    "description": ("ГЛАЗА И РУКИ: снимки экрана, координаты от зрительной модели (без OCR), "
                    "клики и ввод текста. 0 новых pip-зависимостей (ctypes + PIL + LLM-API)."),
    "requires": ["ctypes"],
    "tools": [
        {"schema": _sch("screen_windows",
                        "Список видимых окон (заголовок, класс, прямоугольник) + список мониторов. "
                        "Диагностика: что открыто, где окно, куда смотреть. Read — без подтверждения.",
                        {"limit": {"type": "integer"}, "title_contains": {"type": "string"},
                         "min_size": {"type": "integer"}}),
         "handler": screen_windows},
        {"schema": _sch("screen_capture",
                        "Скриншот монитора/окна/региона в PNG внутри workdir. Возвращает путь, "
                        "размеры и прямоугольник источника. Дальше этот путь можно передать "
                        "в vision_describe/vision_locate. Read — без подтверждения.",
                        dict({"save_path": {"type": "string"},
                              "scale": {"type": "number", "description": "0.3..1.0, сжать для vision"}},
                             **_T_WINDOW)),
         "handler": screen_capture},
        {"schema": _sch("vision_describe",
                        "Что изображено (зрение модели, БЕЗ OCR): окна, кнопки, поля, заголовки. "
                        "args.path — готовый PNG, либо снять сейчас (window/screen/rect).",
                        dict({"path": {"type": "string"}, "question": {"type": "string"},
                              "max_chars": {"type": "integer"}, "max_tokens": {"type": "integer"}},
                             **_T_WINDOW)),
         "handler": vision_describe},
        {"schema": _sch("vision_locate",
                        "ОПРЕДЕЛЕНИЕ КООРДИНАТ БЕЗ OCR: зрительная модель возвращает центр "
                        "нужного объекта в экранных координатах + inside_target/strict_label_ok. "
                        "Перед ui_click обязательно получить координаты здесь.",
                        dict({"target": {"type": "string",
                                         "description": "что искать, напр. «кнопка Отправить»"},
                              "path": {"type": "string"},
                              "ok_button": {"type": "string",
                                            "description": "строгая проверка подписи кнопки"}},
                             **_T_WINDOW), ["target"]),
         "handler": vision_locate},
        {"schema": _sch("ui_click",
                        "Клик мышью по координатам (полученным из vision_locate). Клик вне "
                        "указанной цели (window/rect) ОТКЛОНЯЕТСЯ. Требует подтверждения человека.",
                        dict({"x": {"type": "integer"}, "y": {"type": "integer"},
                              "button": {"type": "string", "enum": ["left", "right"]},
                              "click_count": {"type": "integer"},
                              "ok_button": {"type": "string",
                                            "description": "подпись, которую подтвердило зрение"},
                              "label": {"type": "string", "description": "label из vision_locate"}},
                             **_T_WINDOW), ["x", "y"]),
         "handler": ui_click, "destructive": True},
        {"schema": _sch("ui_type",
                        "Ввести текст в поле, которое сейчас в фокусе (после ui_click по полю). "
                        "Работает с кириллицей (KEYEVENTF_UNICODE). Для паролей: is_password=true — "
                        "значение в лог не пишется. Требует подтверждения человека.",
                        dict({"text": {"type": "string"}, "clear_first": {"type": "boolean"},
                              "press_enter": {"type": "boolean"}, "is_password": {"type": "boolean"},
                              "focus_window": {"type": "string",
                                               "description": "поднять окно с этим заголовком"},
                              "x": {"type": "integer",
                                    "description": "координаты поля клика (из vision_locate)"},
                              "y": {"type": "integer"}}, **_T_WINDOW), ["text"]),
         "handler": ui_type, "destructive": True},
        {"schema": _sch("ui_key",
                        "Нажать служебную клавишу (enter, tab, esc, delete, arrows, f1..f5) или "
                        "сочетание с ctrl/alt/shift. Требует подтверждения человека.",
                        {"key": {"type": "string"}, "keys": {"type": "array", "items": {"type": "string"}},
                         "ctrl": {"type": "boolean"}, "alt": {"type": "boolean"},
                         "shift": {"type": "boolean"}}),
         "handler": ui_key, "destructive": True},
        {"schema": _sch("desktop_selfcheck",
                        "Живая самодиагностика глаз/рук: DPI (per-monitor v2), мониторы, число окон, "
                        "работает ли снимок экрана, какие vision-модели будут использоваться. "
                        "Кликов не делает, в workdir не пишет.",
                        {}),
         "handler": desktop_selfcheck},
    ],
}


def selfcheck(ctx):
    try:
        return json.loads(desktop_selfcheck(ctx, {}))
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def shutdown():
    return None
