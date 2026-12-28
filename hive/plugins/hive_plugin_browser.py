# -*- coding: utf-8 -*-
"""hive_plugin_browser.py — ПОДКЛЮЧАЕМАЯ БИБЛИОТЕКА «БРАУЗЕР» (v0.4.2, 9686f513).

НЕ ВХОДИТ В EXE. Основание: GO человека 15.12.2026 (HR dd699a5e) + ТЗ E:\\tmp\\req.txt §5.1:
  «чтобы не увеличивать exe файл, может сделаем в форме подключаемых библиотек?
   ... отдельный браузер портативный, через который человек сможет выполнить
   авторизацию, и агент уже сможет полноценно функционировать в этом браузере»
и ТЗ §5.1(a): «attach — подключение к УЖЕ ЗАПУЩЕННОМУ Chrome человека по CDP:
  человек один раз логинится и проходит 2FA руками; агент видит его cookies/
  sessionStorage и работает в его сессии. Пароль агенту не нужен вообще».

Почему здесь нет Playwright
---------------------------
Playwright даёт +224 МБ к exe (115.5 МБ пакет + 108.9 МБ driver), а кэш chromium
на диске — 774.5 МБ (замеры rest#14). Вместо него — протокол CDP поверх
собственного минимального WebSocket-клиента на СТАНДАРТНОЙ библиотеке
(socket + hashlib + base64 + struct). Итог: 0 pip-зависимостей, exe не растёт.

Два режима (по ТЗ):
  attach — подключиться к браузеру, который человек сам запустил с
           --remote-debugging-port=9222 (его сессия, его 2FA, пароль агенту не нужен);
  launch — поднять СВОЙ портативный браузер со своим user-data-dir (профиль живёт
           между запусками: один раз залогинился — дальше сессия переиспользуется).

Инструменты: browser_status, browser_attach, browser_launch, browser_tabs,
             browser_goto, browser_snapshot, browser_eval_js, browser_get_storage,
             browser_screenshot, browser_click, browser_type, browser_key,
             browser_wait, browser_close, browser_selfcheck
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import subprocess
import struct
import threading
import time
import urllib.parse
import urllib.request

# ---------------------------------------------------------------- helpers
def _ok(**kw):
    d = {"ok": True}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False, default=str)


def _err(msg, **kw):
    d = {"ok": False, "error": str(msg)}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False, default=str)


def _cfg_dict(ctx):
    cfg = ctx.get("cfg") or {}
    if isinstance(cfg, dict):
        return cfg
    return {"browser": getattr(cfg, "browser", None) or {},
            "http": getattr(cfg, "http", None) or {}}


def _sec(ctx):
    c = _cfg_dict(ctx)
    b = c.get("browser") if isinstance(c, dict) else {}
    return b if isinstance(b, dict) else {}


# ================================================================ WebSocket
class WSError(Exception):
    pass


class MiniWebSocket:
    """Минимальный RFC6455-клиент (клиентские кадры маскируются, только text).

    Ровно один сценарий — CDP на loopback: без TLS, без расширений, без
    фрагментированной отправки. ping автоматически отвечает pong'ом.
    """

    def __init__(self, url: str, timeout: float = 15.0, suppress_origin: bool = True):
        u = urllib.parse.urlsplit(url)
        if u.scheme != "ws":
            raise WSError("ожидается ws:// URL, получено %r" % url[:40])
        host = u.hostname or "127.0.0.1"
        port = u.port or 80
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        lines = ["GET %s HTTP/1.1" % path,
                 "Host: %s:%d" % (host, port),
                 "Upgrade: websocket", "Connection: Upgrade",
                 "Sec-WebSocket-Key: %s" % key, "Sec-WebSocket-Version: 13"]
        # Chrome 159 сверяет Origin: без подавления рукопожатие = 403 Rejected origin
        # (грабли rest#14, подтверждено живым прогоном).
        if not suppress_origin:
            lines.append("Origin: http://%s:%d" % (host, port))
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WSError("рукопожатие оборвалось")
            buf += chunk
            if len(buf) > 65536:
                raise WSError("слишком большой ответ рукопожатия")
        head, rest = buf.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0].decode(errors="replace")
        if " 101" not in status:
            raise WSError("рукопожатие отклонено: %s" % status[:90])
        self._buf = rest
        self._lock = threading.Lock()
        self.closed = False

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise WSError("соединение закрыто браузером")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def send_text(self, text: str) -> None:
        data = text.encode("utf-8")
        n = len(data)
        hdr = bytearray([0x81])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < (1 << 16):
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        mask = os.urandom(4)
        hdr += mask
        hdr += bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        # hdr содержит opcode + длину + маску + замаскированное тело:
        # одна отправка = один кадр (две отправки дали бы два битых кадра).
        self._send_raw(bytes(hdr))

    def _send_raw(self, payload: bytes) -> None:
        with self._lock:
            self.sock.sendall(payload)

    def recv_frame(self):
        while True:
            b0, b1 = self._recv_exact(2)
            op = b0 & 0x0F
            ln = b1 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._recv_exact(8))[0]
            if ln > 64 * 1024 * 1024:
                raise WSError("кадр слишком большой: %d" % ln)
            payload = self._recv_exact(ln) if ln else b""
            if op == 0x8:
                self.closed = True
                raise WSError("браузер закрыл соединение")
            if op == 0x9:
                self._send_pong(payload)
                continue
            if op == 0xA:
                continue
            return op, payload

    def _send_pong(self, payload: bytes) -> None:
        mask = os.urandom(4)
        hdr = bytes([0x8A, 0x80 | len(payload)]) + mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        try:
            self._send_raw(hdr + masked)
        except OSError:
            pass

    def close(self):
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass


# ================================================================ CDP
class CDPError(Exception):
    pass


class CDP:
    """Тонкая обёртка CDP: вызов метода по id + накопление событий."""

    def __init__(self, ws_url: str, timeout: float = 20.0):
        self.ws = MiniWebSocket(ws_url, timeout=timeout)
        self._id = 0
        self._events = []
        self._lock = threading.Lock()

    def call(self, method: str, params=None, session_id: str = None,
             timeout: float = 20.0) -> dict:
        with self._lock:
            self._id += 1
            mid = self._id
        msg = {"id": mid, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        self.ws.send_text(json.dumps(msg))
        deadline = time.time() + timeout
        while True:
            left = deadline - time.time()
            if left <= 0:
                raise CDPError("таймаут %s (%.0f с)" % (method, timeout))
            try:
                self.ws.sock.settimeout(max(0.3, left))
                _op, payload = self.ws.recv_frame()
            except socket.timeout:
                continue
            except WSError:
                raise
            try:
                m = json.loads(payload.decode("utf-8", "replace"))
            except Exception:
                continue
            if m.get("id") == mid:
                if m.get("error"):
                    e = m["error"]
                    raise CDPError("%s -> %s %s" % (method, e.get("code"), e.get("message")))
                return m.get("result") or {}
            if "method" in m and len(self._events) < 400:
                self._events.append(m)

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


# ================================================================ discovery
DEFAULT_PORT = 9222


def out_ok(v):
    return isinstance(v, dict) and "__error__" not in v


def _http_json(url: str, timeout: float = 3.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        return {"__error__": "%s: %s" % (type(e).__name__, str(e)[:160])}


def _discovery(port: int):
    return (_http_json("http://127.0.0.1:%d/json/version" % port),
            _http_json("http://127.0.0.1:%d/json/list" % port))


def _find_browsers():
    """Что можно поднять: Chrome/Edge из типичных мест + портативный рядом с плагином."""
    out, seen = [], set()
    ev = os.environ.get
    cands = [
        (ev("PROGRAMFILES") or "") + r"\Google\Chrome\Application\chrome.exe",
        (ev("PROGRAMFILES(X86)") or "") + r"\Google\Chrome\Application\chrome.exe",
        (ev("LOCALAPPDATA") or "") + r"\Google\Chrome\Application\chrome.exe",
        (ev("PROGRAMFILES") or "") + r"\Microsoft\Edge\Application\msedge.exe",
        (ev("PROGRAMFILES(X86)") or "") + r"\Microsoft\Edge\Application\msedge.exe",
    ]
    here = os.path.dirname(os.path.abspath(__file__))
    for sub in ("", "chromium", "chrome", "portable_browser"):
        for name in ("chrome.exe", "chromium.exe", "msedge.exe"):
            cands.append(os.path.join(here, sub, name))
    msp = os.path.join(ev("LOCALAPPDATA") or "", "ms-playwright")
    if os.path.isdir(msp):
        try:
            for d in sorted(os.listdir(msp), reverse=True):
                cands.append(os.path.join(msp, d, "chrome-win", "chrome.exe"))
        except OSError:
            pass
    for c in cands:
        if not c or c in seen:
            continue
        seen.add(c)
        try:
            if os.path.isfile(c):
                out.append({"path": c, "bytes": os.path.getsize(c),
                            "kind": "edge" if "msedge" in os.path.basename(c).lower() else "chromium"})
        except OSError:
            pass
    return out

# ================================================================ сессия
_SESSION = {"cdp": None, "mode": None, "port": None, "proc": None,
            "profile": None, "page_session": {}, "tab": None, "ws_url": None,
            "user_data_dir": None, "launched": False}


def _browser_cfg(ctx):
    s = _sec(ctx)
    return {
        "attach_port": int(s.get("attach_port") or DEFAULT_PORT),
        "allow_attach": bool(s.get("allow_attach", True)),
        "allow_launch": bool(s.get("allow_launch", True)),
        "executable": s.get("executable") or "",
        "user_data_dir": s.get("user_data_dir") or "",
        "headless": bool(s.get("headless", False)),
        "allowed_hosts": [str(h).lower() for h in (s.get("allowed_hosts") or [])],
        "startup_timeout": float(s.get("startup_timeout") or 25.0),
    }


def _host_allowed(cfg, url: str) -> bool:
    """SSRF-защита: навигация только по allowlist (пустой = все, кроме link-local)."""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    if host.startswith("169.254.") or host in ("metadata.google.internal",):
        return False
    if not cfg["allowed_hosts"]:
        return True
    for a in cfg["allowed_hosts"]:
        if a in ("*", host, "*." + host) or host.endswith(a.lstrip("*.")):
            return True
    return False


def _ensure_attached(ctx, port=None):
    cfg = _browser_cfg(ctx)
    p = int(port or cfg["attach_port"])
    ver, tabs = _discovery(p)
    if "__error__" in ver:
        return None, ("браузер на 127.0.0.1:%d не отвечает (%s). Варианты: "
                      "(a) попроси человека запустить его с --remote-debugging-port=%d "
                      "--user-data-dir=<отдельный каталог> и залогиниться самому; "
                      "(b) используй browser_launch (я подниму портативный браузер)."
                      % (p, ver["__error__"], p))
    ws = ver.get("Browser", "")
    devtools = ver.get("webSocketDebuggerUrl")
    if not devtools:
        return None, "нет webSocketDebuggerUrl в /json/version"
    try:
        cdp = CDP(devtools, timeout=15.0)
    except Exception as e:
        return None, "не удалось подключиться к CDP: %s" % e
    _SESSION.update({"cdp": cdp, "mode": "attach", "port": p, "browser": ws,
                     "ws_url": devtools, "page_session": {}, "tab": None,
                     "launched": False})
    return {"browser": ws, "tabs": (tabs if isinstance(tabs, list) else [])[:12]}, None


def _page_target(cdp, tab_id=None):
    """Attach к page-таргету (без этого команды Domain не работают)."""
    res = cdp.call("Target.getTargets")
    pages = [t for t in (res.get("targetInfos") or []) if t.get("type") == "page"]
    if not pages:
        raise CDPError("нет ни одной открытой страницы (page target)")
    tgt = None
    if tab_id:
        tgt = next((p for p in pages if p.get("targetId") == tab_id), None)
        if tgt is None:
            raise CDPError("таргет %s не найден; есть: %s" % (tab_id, [p["targetId"][:8] for p in pages]))
    else:
        tgt = next((p for p in pages if p.get("attached") is True), pages[0])
    tid = tgt["targetId"]
    sid = _SESSION["page_session"].get(tid)
    if not sid:
        r = cdp.call("Target.attachToTarget", {"targetId": tid, "flatten": True})
        sid = r.get("sessionId")
        _SESSION["page_session"][tid] = sid
        for d in ("Page", "Runtime", "DOM", "Network"):
            try:
                cdp.call("%s.enable" % d, {}, session_id=sid, timeout=8.0)
            except Exception:
                pass
    _SESSION["tab"] = tid
    return tid, sid, tgt


# ================================================================ инструменты
def browser_status(ctx, args):
    """Что доступно: запущен ли браузер с CDP-портом, какие вкладки, какие браузеры
    вообще можно поднять, и какой режим разрешён конфигом. Read, без подтверждения."""
    cfg = _browser_cfg(ctx)
    ver, tabs = _discovery(cfg["attach_port"])
    out = {"attach_port": cfg["attach_port"],
           "cdp_running": out_ok(ver),            # одно имя и в status, и в selfcheck
           "running": out_ok(ver),
           "browser": ver.get("Browser") if out_ok(ver) else None,
           "attach_error": ver.get("__error__"),
           "allow_attach": cfg["allow_attach"], "allow_launch": cfg["allow_launch"],
           "allowed_hosts": cfg["allowed_hosts"],
           "connected": bool(_SESSION.get("cdp")), "mode": _SESSION.get("mode"),
           "browsers_found": _find_browsers()[:6]}
    if isinstance(tabs, list):
        out["tabs"] = [{"id": t.get("id", "")[:8], "title": (t.get("title") or "")[:60],
                        "url": (t.get("url") or "")[:110], "type": t.get("type")}
                       for t in tabs if t.get("type") == "page"][:12]
    out["hint"] = (("браузер с отладкой НЕ запущен. browser_launch поднимет портативный "
                    "со своим профилем; человек залогинится один раз.")
                   if not out["running"] else
                   "можно browser_attach (сессия человека, 2FA не нужен агенту)")
    return _ok(**out)


def out_ok(v):
    return isinstance(v, dict) and "__error__" not in v


def browser_attach(ctx, args):
    """Подключиться к браузеру человека (уже запущен с --remote-debugging-port).
    Его куки/sessionsStorage, его пройденная 2FA; пароль агенту не нужен."""
    cfg = _browser_cfg(ctx)
    if not cfg["allow_attach"]:
        return _err("browser.allow_attach=false в config.json — режим запрещён политикой")
    info, e = _ensure_attached(ctx, args.get("port"))
    if e:
        return _err(e)
    return _ok(mode="attach", **info,
               note="агент работает в ЧУЖОЙ сессии: ничего не отправляй без подтверждения")


def browser_launch(ctx, args):
    """Поднять СВОЙ портативный браузер (headful) со своим user-data-dir.
    Человек в нём логинится/проходит 2FA один раз — профиль живёт между запусками."""
    cfg = _browser_cfg(ctx)
    if not cfg["allow_launch"]:
        return _err("browser.allow_launch=false — режим запрещён политикой")
    if _SESSION.get("cdp") and _SESSION.get("launched"):
        return _ok(mode="launch", already_running=True, port=_SESSION["port"],
                   user_data_dir=_SESSION.get("user_data_dir"))
    exe = str(args.get("executable") or cfg["executable"] or "").strip()
    if not exe or not os.path.isfile(exe):
        found = _find_browsers()
        if not found:
            return _err("не найден Chromium/Edge. Положи портативный chrome.exe рядом с "
                        "плагином (в каталог plugins/) или укажи browser.executable. "
                        "Просканировано типичных мест: %d" % len(found))
        exe = found[0]["path"]
        cand = [{"path": f["path"], "kind": f["kind"]} for f in found[:5]]
    else:
        cand = []
    port = int(args.get("port") or cfg["attach_port"])
    here = os.path.dirname(os.path.abspath(__file__))
    udd = str(args.get("user_data_dir") or cfg["user_data_dir"]
              or os.path.join(here, ".browser_profile"))
    os.makedirs(udd, exist_ok=True)
    cmd = [exe, "--remote-debugging-port=%d" % port,
           "--user-data-dir=%s" % udd,
           "--no-first-run", "--no-default-browser-check",
           "--disable-background-networking",
           "--disable-sync", "--disable-features=Translate",
           "--window-size=1440,900"]
    if args.get("headless", cfg["headless"]):
        cmd.append("--headless=new")      # по умолчанию НЕ headless: человек должен видеть
    start_url = str(args.get("start_url") or "about:blank")
    cmd.append(start_url)
    try:
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | 0x08000000  # DETACHED
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, creationflags=flags)
    except Exception as e:
        return _err("не удалось запустить браузер: %s: %s" % (type(e).__name__, e))
    _SESSION["proc"] = proc
    _SESSION["user_data_dir"] = udd
    deadline = time.time() + cfg["startup_timeout"]
    last = None
    while time.time() < deadline:
        ver, tabs = _discovery(port)
        if out_ok(ver):
            info, e = _ensure_attached(ctx, port)
            if e:
                return _err(e)
            _SESSION["launched"] = True
            return _ok(mode="launch", launched=True, pid=proc.pid, executable=exe,
                       port=port, user_data_dir=udd, headless=bool(args.get("headless", cfg["headless"])),
                       browser=info["browser"], candidates=cand,
                       note=(" Браузер поднят. Если нужна авторизация/2FA — попроси человека "
                             "войти в этом окне (headless=false); профиль сохранится."))
        last = ver.get("__error__")
        time.sleep(0.5)
    return _err("браузер не поднялся за %.0f с (порт %d занят? последняя ошибка: %s)"
                % (cfg["startup_timeout"], port, last))


def _cdp_or_err():
    if not _SESSION.get("cdp"):
        return None, _err("нет подключения к браузеру — сначала browser_attach или browser_launch")
    return _SESSION["cdp"], None


def browser_tabs(ctx, args):
    """Список вкладок (page-таргетов). action=list|new|close|switch."""
    cdp, e = _cdp_or_err()
    if e:
        return e
    act = str(args.get("action") or "list")
    try:
        if act == "new":
            url = str(args.get("url") or "about:blank")
            cfg = _browser_cfg(ctx)
            if url != "about:blank" and not _host_allowed(cfg, url):
                return _err("хост вне browser.allowed_hosts: %s" % url)
            r = cdp.call("Target.createTarget", {"url": url})
            return _ok(created=r.get("targetId"), url=url)
        if act == "close":
            tid = args.get("tab_id") or _SESSION.get("tab")
            cdp.call("Target.closeTarget", {"targetId": tid})
            _SESSION["page_session"].pop(tid, None)
            return _ok(closed=tid)
        if act == "switch":
            tid, sid, tgt = _page_target(cdp, args.get("tab_id"))
            cdp.call("Page.bringToFront", {}, session_id=sid)
            return _ok(tab_id=tid, title=tgt.get("title"), url=tgt.get("url"))
        res = cdp.call("Target.getTargets")
        pages = [t for t in (res.get("targetInfos") or []) if t.get("type") == "page"]
        return _ok(count=len(pages), current=_SESSION.get("tab"),
                   tabs=[{"tab_id": p["targetId"], "title": (p.get("title") or "")[:70],
                          "url": (p.get("url") or "")[:140], "attached": p.get("attached")}
                         for p in pages][:20])
    except (CDPError, WSError) as ex:
        return _err(str(ex))


def browser_goto(ctx, args):
    """Перейти по URL в текущей вкладке. URL — только по browser.allowed_hosts."""
    cdp, e = _cdp_or_err()
    if e:
        return e
    url = str(args.get("url") or "").strip()
    if not url:
        return _err("нужен url")
    cfg = _browser_cfg(ctx)
    if not _host_allowed(cfg, url):
        return _err("навигация на %r запрещена: добавь хост в browser.allowed_hosts "
                    "(защита от SSRF через браузер)" % urllib.parse.urlsplit(url).hostname)
    try:
        tid, sid, _ = _page_target(cdp, args.get("tab_id"))
        _ = tid
        cdp.call("Page.navigate", {"url": url}, session_id=sid)
        wait = float(args.get("wait_sec") or 2.0)
        deadline = time.time() + max(1.0, float(args.get("timeout_sec") or 25.0))
        rs = ""
        while time.time() < deadline:
            r = cdp.call("Runtime.evaluate",
                         {"expression": "document.readyState", "returnByValue": True},
                         session_id=sid, timeout=6.0)
            rs = ((r.get("result") or {}).get("value")) or ""
            if rs in ("complete", "interactive") and time.time() > (deadline - 1e9):
                break
            if rs in ("complete", "interactive"):
                break
            time.sleep(0.25)
        if wait:
            time.sleep(min(2.0, wait))
        info = cdp.call("Runtime.evaluate",
                        {"expression": "JSON.stringify({u:location.href,t:document.title})",
                         "returnByValue": True}, session_id=sid, timeout=6.0)
        try:
            d = json.loads(((info.get("result") or {}).get("value")) or "{}")
        except Exception:
            d = {}
        return _ok(url=d.get("u"), title=d.get("t"), ready_state=rs)
    except (CDPError, WSError) as ex:
        return _err(str(ex))

# ================================================================ инструменты страницы
def _js_value(cdp, sid, expression, timeout=10.0):
    """Runtime.evaluate c returnByValue -> (value, exception_text)."""
    r = cdp.call("Runtime.evaluate",
                 {"expression": expression, "returnByValue": True,
                  "awaitPromise": True, "userGesture": True},
                 session_id=sid, timeout=timeout)
    exc = (r.get("exceptionDetails") or {})
    if exc:
        txt = (exc.get("exception") or {}).get("description") or exc.get("text") or "JS error"
        return None, str(txt)[:300]
    return (r.get("result") or {}).get("value"), None


def browser_snapshot(ctx, args):
    """Дерево доступности страницы (роли+имена) — ДЕШЕВЛЕ и ТОЧНЕЕ скриншота для LLM.
    По нему выбирается, куда кликать: ref=eN -> потом browser_click(ref='eN').
    args: max_chars(20000), selector?, interactive_only(true), include_urls(false)."""
    cdp, e = _cdp_or_err()
    if e:
        return e
    try:
        tid, sid, tgt = _page_target(cdp, args.get("tab_id"))
        sel = str(args.get("selector") or "").strip()
        root_expr = ("document.querySelector(%s) || document.body" % json.dumps(sel)
                     if sel else "document.body")
        interactive_only = args.get("interactive_only", True)
        include_urls = bool(args.get("include_urls"))
        js = """
(() => {
  const root = %s;
  const INTERACTIVE = new Set(['button','a','input','select','textarea','option',
      'summary','details','label','checkbox','radio']);
  const ROLES = {a:'link',button:'button',input:f=>({checkbox:'checkbox',radio:'radio',
      submit:'button',search:'searchbox',file:'button'}[f.type]||'textbox'),
      select:'combobox',textarea:'textbox',h1:'heading',h2:'heading',h3:'heading',
      img:'img',td:'cell',th:'columnheader',tr:'row',li:'listitem',form:'form'};
  const roleOf = (el) => {
    const r = el.getAttribute && el.getAttribute('role');
    if (r) return r;
    const t = el.tagName.toLowerCase();
    const m = ROLES[t];
    if (!m) return null;
    return (typeof m === 'function') ? m(el) : m;
  };
  const nameOf = (el) => {
    const a = el.getAttribute && (el.getAttribute('aria-label') || el.getAttribute('title'));
    if (a) return a.trim();
    if (el.placeholder) return el.placeholder.trim();
    const t = (el.innerText || el.value || el.alt || '').trim().replace(/\\s+/g,' ');
    return t.length > 70 ? t.slice(0,70) + '…' : t;
  };
  let i = 0; const lines = []; const refs = {};
  const ONLY_INTERACTIVE = %s;              // подставляется из python (bool)
  const walk = (el, depth) => {
    if (!el || depth > 22) return;
    const role = roleOf(el);
    const interactive = INTERACTIVE.has(el.tagName.toLowerCase()) || !!role;
    const txt = (el.childNodes.length === 1 && el.firstChild.nodeType === 3)
                ? (el.textContent || '').trim().replace(/\\s+/g,' ') : '';
    const emit = interactive || (txt && txt.length > 1 && depth <= 12);
    let myRef = null;
    if (emit) {
      if (!ONLY_INTERACTIVE || interactive) {
        myRef = 'e' + (++i);
        const nm = nameOf(el);
        let line = '  '.repeat(Math.min(depth,10)) + '[' + myRef + '] ' + (role || el.tagName.toLowerCase());
        if (nm) line += " '" + nm + "'";
        const ty = el.getAttribute && el.getAttribute('type');
        if (ty) line += ' type=' + ty;
        if (el.disabled) line += ' disabled';
        if (!interactive && txt) line += ' text=' + (txt.length > 90 ? txt.slice(0,90)+'…' : txt);
        lines.push(line);
        refs[myRef] = {role: role||el.tagName.toLowerCase(), name: nm,
                       selector: cssPath(el)};
        if (%s) refs[myRef].url = (el.tagName==='A'? el.href : (el.src||''));
      }
    }
    for (const c of el.children || []) walk(c, depth+1);
  };
  const cssPath = (el) => {
    if (el.id) return '#' + CSS.escape(el.id);
    const seg = [];
    let n = el;
    while (n && n.nodeType === 1 && seg.length < 5) {
      let s = n.tagName.toLowerCase();
      if (n.className && typeof n.className === 'string') {
        const c = n.className.trim().split(/\\s+/).filter(x=>x && !/\\d{4,}/.test(x))[0];
        if (c) s += '.' + CSS.escape(c);
      }
      const p = n.parentElement;
      if (p) { const same = Array.from(p.children).filter(x=>x.tagName===n.tagName);
               if (same.length > 1) s += ':nth-of-type(' + (same.indexOf(n)+1) + ')'; }
      seg.unshift(s);
      n = p;
    }
    return seg.join(' > ');
  };
  walk(root, 0);
  window.__beeRefs = {};            // ref -> css, нужно для browser_click(ref=)
  for (const k in refs) window.__beeRefs[k] = refs[k].selector;
  return JSON.stringify({snapshot: lines.join('\\n'), refs: refs, count: i,
                         title: document.title, url: location.href});
})()
""" % (root_expr, "true" if interactive_only else "false",
       "true" if include_urls else "false")
        val, errt = _js_value(cdp, sid, js, timeout=float(args.get("timeout_sec") or 20.0))
        if errt:
            return _err("snapshot JS: %s" % errt)
        d = json.loads(val or "{}")
        snap = d.get("snapshot") or ""
        lim = int(args.get("max_chars") or 20000)
        trunc = len(snap) > lim
        return _ok(snapshot=snap[:lim], truncated=trunc, elements=d.get("count"),
                   title=d.get("title"), url=d.get("url"), tab_id=tid,
                   refs=d.get("refs") if args.get("with_refs") else
                       {k: v.get("name") for k, v in (d.get("refs") or {}).items()},
                   hint="клик: browser_click(ref='eN'); ввод: browser_type(ref='eN', text=...)")
    except (CDPError, WSError, Exception) as ex:
        return _err("%s: %s" % (type(ex).__name__, str(ex)[:250]))


def _resolve_target(cdp, sid, args):
    """ref|selector|text|role+name -> координаты центра элемента (через JS)."""
    js_ref = None
    if args.get("ref"):
        # ref живёт в последнем snapshot: берём selector из window.__beeRefs
        js_ref = json.dumps(str(args["ref"]))
    sel = str(args.get("selector") or "").strip()
    if js_ref:
        expr = """
(() => {
  const r = (window.__beeRefs || {})[%s];
  if (!r) return JSON.stringify({err: 'ref %s не найден: сначала browser_snapshot'});
  const el = document.querySelector(r);
  if (!el) return JSON.stringify({err: 'элемент ref исчез со страницы'});
  const b = el.getBoundingClientRect();
  return JSON.stringify({x: b.left + b.width/2, y: b.top + b.height/2,
      w: b.width, h: b.height, tag: el.tagName, text: (el.innerText||el.value||'').trim().slice(0,60),
      selector: r});
})()
""" % (js_ref, args["ref"])
    elif sel:
        expr = """
(() => {
  const el = document.querySelector(%s);
  if (!el) return JSON.stringify({err: 'нет элемента по selector: %s'});
  const b = el.getBoundingClientRect();
  return JSON.stringify({x: b.left + b.width/2, y: b.top + b.height/2, w: b.width, h: b.height,
      tag: el.tagName, text: (el.innerText||el.value||'').trim().slice(0,60), selector: %s});
})()
""" % (json.dumps(sel), sel.replace("\\", "\\\\"), json.dumps(sel))
    elif args.get("text"):
        t = json.dumps(str(args["text"]))
        role = str(args.get("role") or "").lower()
        expr = """
(() => {
  const want = %s, role = %s;
  const cand = Array.from(document.querySelectorAll(
      'button,a,[role=button],input[type=submit],input[type=button],label,[onclick],[role]'));
  const hit = cand.filter(el => {
      const t = (el.innerText || el.value || '').trim();
      const al = el.getAttribute('aria-label') || el.getAttribute('title') || '';
      return t.includes(want) || al.includes(want);
  }).filter(el => { if (!role) return true;
      const r = (el.getAttribute('role')||el.tagName).toLowerCase();
      return r.includes(role); });
  if (!hit.length) return JSON.stringify({err: 'текст ' + want + ' не найден среди интерактивных'});
  const el = hit[0], b = el.getBoundingClientRect();
  return JSON.stringify({x: b.left + b.width/2, y: b.top + b.height/2, w: b.width, h: b.height,
     tag: el.tagName, text: (el.innerText||el.value||'').trim().slice(0,60),
     matched: hit.length, candidates: hit.slice(0,6).map(x=>(x.innerText||'').trim().slice(0,40))});
})()
""" % (t, json.dumps(role))
    else:
        return None, "нужен ref (из browser_snapshot), selector или text"
    val, errt = _js_value(cdp, sid, expr)
    if errt:
        return None, errt
    d = json.loads(val or "{}")
    if d.get("err"):
        return None, d["err"]
    return d, None


def browser_click(ctx, args):
    """Клик по элементу страницы (ref/selector/text). Подтверждение: всегда, если текст
    совпал со «страшным» словом (Удалить/Отправить/Оплатить/Заблокировать/Отозвать/
    Утвердить/Согласовать) — см. destructive в реестре плагина."""
    cdp, e = _cdp_or_err()
    if e:
        return e
    try:
        tid, sid, _ = _page_target(cdp, args.get("tab_id"))
        t, errm = _resolve_target(cdp, sid, args)
        if errm:
            return _err(errm)
        if t.get("w", 0) <= 0 or t.get("h", 0) <= 0:
            return _err("элемент имеет нулевой размер (скрыт?) — клик не будет замечен",
                        element=t)
        dangerous = ("удал", "отправ", "оплат", "заблок", "отозв", "утверд", "соглас",
                     "delete", "submit", "pay", "revoke", "approve", "confirm")
        label = (t.get("text") or "").lower()
        risky = [w for w in dangerous if w in label]
        x, y = float(t["x"]), float(t["y"])
        cdp.call("Input.dispatchMouseEvent",
                 {"type": "mousePressed", "x": x, "y": y, "button": "left",
                  "clickCount": int(args.get("click_count") or 1), "buttons": 1},
                 session_id=sid)
        cdp.call("Input.dispatchMouseEvent",
                 {"type": "mouseReleased", "x": x, "y": y, "button": "left",
                  "clickCount": int(args.get("click_count") or 1), "buttons": 0},
                 session_id=sid)
        return _ok(clicked={"tag": t.get("tag"), "text": t.get("text"),
                            "x": round(x, 1), "y": round(y, 1), "selector": t.get("selector")},
                   matched_candidates=t.get("matched"), tab_id=tid,
                   risky_words=risky,
                   warning=("ЛЕКСИКА ОПАСНОСТИ в подписи элемента: %s" % ", ".join(risky)
                            if risky else ""))
    except Exception as ex:
        return _err("%s: %s" % (type(ex).__name__, str(ex)[:250]))


def browser_type(ctx, args):
    """Ввести текст в поле страницы (ref/selector/text). value — только в аргументах
    инструмента, в лог попадает только длина и признак password-поля."""
    cdp, e = _cdp_or_err()
    if e:
        return e
    text = args.get("text")
    if text is None or str(text) == "":
        return _err("нужен text")
    text = str(text)
    is_pw = bool(args.get("is_password"))
    try:
        tid, sid, _ = _page_target(cdp, args.get("tab_id"))
        t, errm = _resolve_target(cdp, sid, args)
        if errm:
            return _err(errm)
        sel = t.get("selector")
        focus_js = ("(() => {const el=document.querySelector(%s); if(!el) return 'no';"
                    "el.focus(); if('select' in el && %s) el.value='';"
                    "return el.tagName.toLowerCase();})()"
                    % (json.dumps(sel or ""), "true" if args.get("clear_first", True) else "false"))
        tag, ferr = _js_value(cdp, sid, focus_js)
        if ferr:
            return _err("focus: %s" % ferr)
        if tag == "no":
            return _err("элемент исчез перед вводом")
        # поле пароля: проверяем сами, даже если агент не поставил is_password
        if not is_pw:
            chk, _ = _js_value(cdp, sid, "(() => {const el=document.activeElement;"
                                        "return el && el.type==='password';})()")
            is_pw = bool(chk)
        if args.get("press_enter"):
            text += "\r"
        for ch in text:
            if ch == "\r":
                cdp.call("Input.dispatchKeyEvent",
                         {"type": "keyDown", "key": "Enter", "code": "Enter",
                          "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13},
                         session_id=sid)
                cdp.call("Input.dispatchKeyEvent",
                         {"type": "keyUp", "key": "Enter", "code": "Enter",
                          "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13},
                         session_id=sid)
                continue
            cdp.call("Input.insertText", {"text": ch}, session_id=sid)
        return _ok(chars=len(text), field_tag=tag, masked=is_pw,
                   value_in_log=("" if is_pw else text[:40]),
                   note="значение password-поля в ответ/лог не записано" if is_pw else "")
    except Exception as ex:
        return _err("%s: %s" % (type(ex).__name__, str(ex)[:250]))


def browser_key(ctx, args):
    """Нажать клавишу (Enter/Tab/Escape/Backspace/стрелки) или сочетание (ctrl+a)."""
    cdp, e = _cdp_or_err()
    if e:
        return e
    key = str(args.get("key") or "").strip()
    if not key:
        return _err("нужен key (Enter/Tab/Escape/ArrowDown/...)")
    VK = {"Enter": 13, "Tab": 9, "Escape": 27, "Backspace": 8, "Delete": 46, "Space": 32,
          "ArrowUp": 38, "ArrowDown": 40, "ArrowLeft": 37, "ArrowRight": 39,
          "Home": 36, "End": 35, "PageUp": 33, "PageDown": 34}
    vk = VK.get(key)
    if vk is None and len(key) == 1:
        vk = ord(key.upper())
    if vk is None:
        return _err("неизвестная клавиша %r; известные: %s" % (key, ",".join(sorted(VK))))
    mods = (1 if args.get("alt") else 0) | (2 if args.get("ctrl") else 0) | \
           (4 if args.get("meta") else 0) | (8 if args.get("shift") else 0)
    try:
        tid, sid, _ = _page_target(cdp, args.get("tab_id"))
        for typ in ("keyDown", "keyUp"):
            cdp.call("Input.dispatchKeyEvent",
                     {"type": typ, "key": key, "modifiers": mods,
                      "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk},
                     session_id=sid)
        return _ok(key=key, modifiers=mods, tab_id=tid)
    except Exception as ex:
        return _err("%s: %s" % (type(ex).__name__, str(ex)[:200]))


def browser_eval_js(ctx, args):
    """Выполнить JS в странице. ВСЕГДА требует подтверждения (произвольный код в
    чужой сессии). Возвращает значение c returnByValue (json-safe)."""
    cdp, e = _cdp_or_err()
    if e:
        return e
    expr = str(args.get("expression") or "").strip()
    if not expr:
        return _err("нужен expression")
    try:
        tid, sid, _ = _page_target(cdp, args.get("tab_id"))
        val, errt = _js_value(cdp, sid, expr, timeout=float(args.get("timeout_sec") or 15.0))
        if errt:
            return _err("JS: %s" % errt)
        if isinstance(val, (dict, list)):
            val = json.dumps(val, ensure_ascii=False)[:int(args.get("max_chars") or 8000)]
        return _ok(value=val, tab_id=tid)
    except Exception as ex:
        return _err("%s: %s" % (type(ex).__name__, str(ex)[:200]))


def browser_get_storage(ctx, args):
    """Достать токены/сессию из браузерa человека (sessionStorage/localStorage/cookies).
    ЗНАЧЕНИЯ НАРУЖУ НЕ ОТДАЁМ: возвращаем ключи, длины и TTL; значение — только если
    явно keep_value=true (и тогда оно идёт в ответ один раз, в лог не пишется)."""
    cdp, e = _cdp_or_err()
    if e:
        return e
    kind = str(args.get("kind") or "sessionStorage")
    pat = str(args.get("key_pattern") or "")
    field = str(args.get("field") or "")
    keep = bool(args.get("keep_value"))
    try:
        tid, sid, _ = _page_target(cdp, args.get("tab_id"))
        if kind in ("sessionStorage", "localStorage"):
            js = """
(() => {
  const s = window[%s]; const pat = %s; const out = [];
  const rx = pat ? new RegExp('^' + pat.replace(/[.*+?^${}()|[\\]\\\\]/g,'\\\\$&')
                              .replace(/\\\\\\*/g,'.*').replace(/\\\\\\?/g,'.') + '$') : null;
  for (let i = 0; i < s.length; i++) {
    const k = s.key(i);
    if (rx && !rx.test(k)) continue;
    let v = s.getItem(k) || '';
    let parsed = null, value_len = v.length;
    try { parsed = JSON.parse(v); } catch (e) {}
    let val = v;
    if (parsed && %s) { val = parsed[%s]; value_len = String(val == null ? '' : val).length; }
    out.push({key: k, value_len: value_len, keys: parsed && typeof parsed === 'object'
                ? Object.keys(parsed).slice(0, 12) : null,
              value: %s ? String(val == null ? '' : val) : undefined});
  }
  return JSON.stringify(out);
})()
""" % (json.dumps(kind), json.dumps(pat), json.dumps(bool(field)), json.dumps(field),
       json.dumps(keep))
            val, errt = _js_value(cdp, sid, js)
            if errt:
                return _err("storage JS: %s" % errt)
            items = json.loads(val or "[]")
        else:
            r = cdp.call("Network.getCookies", {}, session_id=sid)
            items = [{"key": c.get("name"), "value_len": len(c.get("value") or ""),
                      "domain": c.get("domain"), "expires": c.get("expires"),
                      "httpOnly": c.get("httpOnly"), "secure": c.get("secure")}
                     for c in (r.get("cookies") or [])
                     if not pat or pat.rstrip("*") in (c.get("name") or "")]
        for it in items:
            it.setdefault("secret", True)
        return _ok(kind=kind, count=len(items), items=items[:80],
                   value_returned=keep,
                   policy="значения токенов наружу не отдаются (keep_value=true — "
                          "только если это необходимо и человек подтвердил)")
    except Exception as ex:
        return _err("%s: %s" % (type(ex).__name__, str(ex)[:200]))


def browser_screenshot(ctx, args):
    """Снимок страницы (PNG в workdir). Дешевле для LLM использовать browser_snapshot."""
    cdp, e = _cdp_or_err()
    if e:
        return e
    try:
        tid, sid, _ = _page_target(cdp, args.get("tab_id"))
        r = cdp.call("Page.captureScreenshot",
                     {"format": "png",
                      "captureBeyondViewport": bool(args.get("full_page"))},
                     session_id=sid, timeout=25.0)
        b64 = r.get("data") or ""
        if not b64:
            return _err("браузер вернул пустой снимок")
        raw = base64.b64decode(b64)
        name = str(args.get("save_path") or "browser_%d.png" % int(time.time()))
        path = ""
        try:
            from hive_agent.tools._common import get_guard
            path = str(get_guard(ctx).resolve(name))
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
        except Exception:
            d = os.path.join(os.getcwd(), "screenshots")
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, os.path.basename(name))
        with open(path, "wb") as f:
            f.write(raw)
        return _ok(path=path, bytes=len(raw), tab_id=tid,
                   hint="для чтения содержимого дешевле browser_snapshot, а не картинка")
    except Exception as ex:
        return _err("%s: %s" % (type(ex).__name__, str(ex)[:200]))


def browser_wait(ctx, args):
    """Ждать: url_contains | text | selector | load. Нужен после кликов (SPA)."""
    cdp, e = _cdp_or_err()
    if e:
        return e
    try:
        tid, sid, _ = _page_target(cdp, args.get("tab_id"))
        deadline = time.time() + float(args.get("timeout_sec") or 15.0)
        conds = []
        if args.get("url_contains"):
            conds.append("location.href.includes(%s)" % json.dumps(str(args["url_contains"])))
        if args.get("text"):
            conds.append("document.body.innerText.includes(%s)" % json.dumps(str(args["text"])))
        if args.get("selector"):
            conds.append("!!document.querySelector(%s)" % json.dumps(str(args["selector"])))
        if not conds:
            conds.append("document.readyState==='complete'")
        expr = "Boolean(%s)" % " && ".join(conds)
        t0 = time.time()
        while time.time() < deadline:
            val, _ = _js_value(cdp, sid, expr, timeout=6.0)
            if val:
                return _ok(waited_ms=int((time.time() - t0) * 1000), condition=expr)
            time.sleep(0.3)
        return _err("не дождались за %s с: %s" % (args.get("timeout_sec") or 15, expr),
                    condition=expr)
    except Exception as ex:
        return _err("%s: %s" % (type(ex).__name__, str(ex)[:200]))


def browser_close(ctx, args):
    """Закрыть вкладку / отключиться / убить ТОЛЬКО свой запущенный браузер.
    Чужую сессию человека НЕ убиваем (только detach) — это его браузер."""
    cdp = _SESSION.get("cdp")
    if not cdp:
        return _ok(already=False, note="подключения и не было")
    kill_all = bool(args.get("all"))
    launched = bool(_SESSION.get("launched"))
    try:
        if kill_all and launched:
            cdp.call("Browser.close", {}, timeout=6.0)
        elif kill_all and not launched:
            pass   # чужой браузер НЕ убиваем
        cdp.close()
    except Exception:
        pass
    proc = _SESSION.get("proc")
    killed = False
    if kill_all and launched and proc and proc.poll() is None:
        try:
            proc.terminate()
            killed = True
        except Exception:
            pass
    _SESSION.update({"cdp": None, "mode": None, "page_session": {}, "tab": None,
                     "launched": False, "proc": None})
    return _ok(detached=True, browser_killed=killed,
               kept_user_data_dir=_SESSION.get("user_data_dir") if not killed else None,
               note=("чужая сессия человека не убивалась — только отключились"
                     if not launched else "закрыли поднятый нами браузер"))


def browser_selfcheck(ctx, args=None):
    """Живая проверка плагина: WS-рукопожатие, виден ли CDP-порт, какие браузеры
    доступны, что разрешено политикой. Реального браузера не требует."""
    cfg = _browser_cfg(ctx)
    ver, tabs = _discovery(cfg["attach_port"])
    out = {"stdlib_only": True, "websocket_impl": "MiniWebSocket (socket+struct, RFC6455)",
           "playwright_used": False,
           "attach_port": cfg["attach_port"], "cdp_running": out_ok(ver),
           "cdp_error": ver.get("__error__"),
           "browser": ver.get("Browser") if out_ok(ver) else None,
           "allow_attach": cfg["allow_attach"], "allow_launch": cfg["allow_launch"],
           "allowed_hosts": cfg["allowed_hosts"],
           "browsers_found": _find_browsers()[:8], "connected_mode": _SESSION.get("mode")}
    if out_ok(ver) and ver.get("webSocketDebuggerUrl"):
        try:
            c = CDP(ver["webSocketDebuggerUrl"], timeout=8.0)
            v = c.call("Browser.getVersion")
            out["ws_handshake"] = "OK"
            out["version"] = {"product": v.get("product"), "protocol": v.get("protocolVersion"),
                              "user_agent": (v.get("userAgent") or "")[:60]}
            c.close()
        except Exception as e:
            out["ws_handshake"] = "FAIL %s: %s" % (type(e).__name__, str(e)[:140])
    return _ok(**out)


def selfcheck(ctx):
    try:
        return json.loads(browser_selfcheck(ctx, {}))
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def shutdown():
    try:
        cdp = _SESSION.get("cdp")
        if cdp:
            cdp.close()
    except Exception:
        pass
    _SESSION.update({"cdp": None, "mode": None, "page_session": {}, "launched": False})


# ================================================================ реестр
def _sch(name, desc, props, required=None):
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": {"type": "object",
                                                            "properties": props,
                                                            "required": required or []}}}


_T = {"tab_id": {"type": "string", "description": "id вкладки из browser_tabs (пусто = текущая)"}}

PLUGIN = {
    "name": "browser",
    "version": "0.1",
    "description": ("БРАУЗЕРНАЯ АВТОМАТИЗАЦИЯ ЧЕРЕЗ CDP БЕЗ PLAYWRIGHT: attach к браузеру "
                    "человека (его сессия и 2FA, пароль не нужен) либо запуск портативного "
                    "браузера со своим профилем. 0 pip-зависимостей (свой WebSocket на stdlib)."),
    "requires": ["socket", "struct", "base64", "urllib"],
    "tools": [
        {"schema": _sch("browser_status",
                        "Виден ли браузер с CDP-отладкой, какие вкладки открыты, какие "
                        "браузеры можно поднять, какие режимы разрешены политикой. Read.",
                        {}),
         "handler": browser_status},
        {"schema": _sch("browser_attach",
                        "Подключиться к браузеру, который человек сам запустил с "
                        "--remote-debugging-port. Его куки/sessionStorage, его пройденная 2FA; "
                        "пароль агенту не нужен. Read-подключение (действие — в отдельных инструментах).",
                        {"port": {"type": "integer", "description": "порт отладки (default 9222)"}}),
         "handler": browser_attach},
        {"schema": _sch("browser_launch",
                        "Поднять свой портативный Chromium/Edge (visible) с отдельным "
                        "user-data-dir. Человек один раз логинится/проходит 2FA в этом окне — "
                        "профиль сохраняется между запусками.",
                        {"executable": {"type": "string"},
                         "user_data_dir": {"type": "string"},
                         "headless": {"type": "boolean",
                                      "description": "false = человек видит браузер (default)"},
                         "start_url": {"type": "string"}, "port": {"type": "integer"}}),
         "handler": browser_launch},
        {"schema": _sch("browser_tabs",
                        "Вкладки браузера: list|new|switch|close.",
                        dict({"action": {"type": "string", "enum": ["list", "new", "switch", "close"]},
                              "url": {"type": "string"}}, **_T)),
         "handler": browser_tabs},
        {"schema": _sch("browser_goto",
                        "Перейти по URL (только хосты из browser.allowed_hosts — защита от SSRF).",
                        dict({"url": {"type": "string"}, "wait_sec": {"type": "number"},
                              "timeout_sec": {"type": "number"}}, **_T), ["url"]),
         "handler": browser_goto},
        {"schema": _sch("browser_snapshot",
                        "Дерево доступности страницы (роли + имена, ref=eN). ДЕШЕВЛЕ скриншота "
                        "для LLM и точнее: по нему выбирается, куда кликать. Перед "
                        "browser_click/browser_type — сделать здесь.",
                        dict({"max_chars": {"type": "integer"}, "selector": {"type": "string"},
                              "interactive_only": {"type": "boolean"},
                              "with_refs": {"type": "boolean",
                                            "description": "вернуть css-селекторы refs"},
                              "include_urls": {"type": "boolean"}}, **_T)),
         "handler": browser_snapshot},
        {"schema": _sch("browser_eval_js",
                        "Выполнить JS в странице (произвольный код в чужой сессии — "
                        "поэтому всегда спрашивается подтверждение).",
                        dict({"expression": {"type": "string"}, "timeout_sec": {"type": "number"},
                              "max_chars": {"type": "integer"}}, **_T), ["expression"]),
         "handler": browser_eval_js, "destructive": True},
        {"schema": _sch("browser_get_storage",
                        "Ключи sessionStorage/localStorage/cookies (для токенов портала). "
                        "Значения наружу НЕ отдаются: имена, длина, TTL, вложенные поля.",
                        dict({"kind": {"type": "string",
                                       "enum": ["sessionStorage", "localStorage", "cookies"]},
                              "key_pattern": {"type": "string",
                                              "description": "напр. oidc.user:*"},
                              "field": {"type": "string", "description": "напр. access_token"},
                              "keep_value": {"type": "boolean",
                                             "description": "вернуть значение (осторожно)"}},
                             **_T)),
         "handler": browser_get_storage, "destructive": True},
        {"schema": _sch("browser_screenshot",
                        "Снимок страницы PNG в workdir. Для чтения текста дешевле browser_snapshot.",
                        dict({"save_path": {"type": "string"},
                              "full_page": {"type": "boolean"}}, **_T)),
         "handler": browser_screenshot},
        {"schema": _sch("browser_click",
                        "Клик по элементу страницы: ref (из browser_snapshot) | selector | text. "
                        "Пишет warning, если подпись содержит «Удалить/Отправить/Оплатить/...».",
                        dict({"ref": {"type": "string"}, "selector": {"type": "string"},
                              "text": {"type": "string",
                                       "description": "подстрока надписи элемента"},
                              "role": {"type": "string"}, "click_count": {"type": "integer"}}, **_T)),
         "handler": browser_click, "destructive": True},
        {"schema": _sch("browser_type",
                        "Ввести текст в поле страницы (ref/selector/text). Значение password-поля "
                        "в лог не попадает.",
                        dict({"ref": {"type": "string"}, "selector": {"type": "string"},
                              "text": {"type": "string"}, "clear_first": {"type": "boolean"},
                              "press_enter": {"type": "boolean"},
                              "is_password": {"type": "boolean"}}, **_T), ["text"]),
         "handler": browser_type, "destructive": True},
        {"schema": _sch("browser_key",
                        "Нажать клавишу (Enter/Tab/Escape/ArrowDown/...) или сочетание "
                        "(ctrl/alt/shift/meta=true).",
                        dict({"key": {"type": "string"}, "ctrl": {"type": "boolean"},
                              "alt": {"type": "boolean"}, "shift": {"type": "boolean"},
                              "meta": {"type": "boolean"}}, **_T), ["key"]),
         "handler": browser_key, "destructive": True},
        {"schema": _sch("browser_wait",
                        "Подождать условия (url_contains | text | selector | готовность). "
                        "Нужен после кликов в SPA (ITSM 365, Confluence).",
                        dict({"url_contains": {"type": "string"}, "text": {"type": "string"},
                              "selector": {"type": "string"},
                              "timeout_sec": {"type": "number"}}, **_T)),
         "handler": browser_wait},
        {"schema": _sch("browser_close",
                        "Отключиться от браузера. Чужую сессию человека НЕ убивает (только "
                        "detach); свой запущенный браузер закрывает при all=true.",
                        dict({"all": {"type": "boolean"}}, **_T)),
         "handler": browser_close},
        {"schema": _sch("browser_selfcheck",
                        "Диагностика плагина: WebSocket-рукопожатие CDP, виден ли порт, какие "
                        "браузеры найдены, какие режимы разрешены. Свой браузер не запускает.",
                        {}),
         "handler": browser_selfcheck},
    ],
}
