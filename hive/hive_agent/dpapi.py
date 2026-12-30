# -*- coding: utf-8 -*-
"""
hive_agent/dpapi.py — DPAPI at-rest для секретов config.json (0.9.15.1, P0-2).

Назначение
----------
Шифрование «секретных» значений config.json ключом Windows DPAPI в области
CURRENT_USER (crypt32!CryptProtectData / CryptUnprotectData через ctypes).
Формат значения в config.json:  "dpapi_v1:<base64(ciphertext)>".

Гарантии и ограничения
----------------------
* Только stdlib (ctypes) — pywin32 НЕ требуется.
* Не-Windows (или ошибка DPAPI) -> НЕ падаем: protect() возвращает None,
  вызывающий код пишет значение открытым текстом (поведение 0.9.15),
  в лог/stderr уходит РОВНО ОДИН маркер "DPAPI unavailable".
* unprotect() на «чужом»/битом шифртексте возвращает None (не исключение) —
  вызывающий код решает, что делать (оставить как есть / пустая строка).
* Значения НИКОГДА не логируются: ни открытые, ни шифртекст.
* ACL: harden_file_acl() сужает доступ к файлу до текущего пользователя
  (icacls, best-effort; при неудаче — warn, не падать).

Совместимость
-------------
load_config читает и "dpapi_v1:..." (дешифрует), и открытые значения
(как есть) — старый config.json продолжает работать; upgrade происходит
при следующем save_config.
"""

from __future__ import annotations

import base64
import ctypes
import os
import subprocess
import sys

__all__ = [
    "PREFIX", "is_protected", "protect", "unprotect",
    "is_available", "harden_file_acl", "dpapi_unavailable_marker",
]

PREFIX = "dpapi_v1:"

# CRYPTPROTECT_UI_FORBIDDEN — без UI-промптов (важно для headless/GUI-потока)
_CRYPTPROTECT_UI_FORBIDDEN = 0x1

_WARNED = False          # маркер "DPAPI unavailable" печатается ОДИН раз
_AVAILABLE = None        # кэш результата проверки доступности


def dpapi_unavailable_marker():
    """Вернуть (и один раз напечатать) маркер недоступности DPAPI."""
    global _WARNED
    msg = "[hive] DPAPI unavailable: секреты config.json хранятся открытым текстом"
    if not _WARNED:
        _WARNED = True
        try:
            print(msg, file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass
        try:
            import logging
            logging.getLogger("hive.dpapi").warning(msg)
        except Exception:  # noqa: BLE001
            pass
    return msg


def is_windows():
    return os.name == "nt"


# --------------------------------------------------------------------------- #
# ctypes-обвязка crypt32
# --------------------------------------------------------------------------- #

def _crypt32_call(func_name, data):
    """Вызвать CryptProtectData/CryptUnprotectData. Вернуть bytes или None."""
    if not is_windows():
        return None
    try:
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [
                ("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char)),
            ]

        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        fn = getattr(crypt32, func_name)
        fn.restype = wintypes.BOOL
        fn.argtypes = [
            ctypes.POINTER(DATA_BLOB),   # pDataIn
            ctypes.c_void_p,             # szDataDescr / ppszDataDescr
            ctypes.c_void_p,             # pOptionalEntropy
            ctypes.c_void_p,             # pvReserved
            ctypes.c_void_p,             # pPromptStruct
            wintypes.DWORD,              # dwFlags
            ctypes.POINTER(DATA_BLOB),   # pDataOut
        ]

        buf = ctypes.create_string_buffer(data, len(data))
        blob_in = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        blob_out = DATA_BLOB()

        ok = fn(ctypes.byref(blob_in), None, None, None, None,
                _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
        if not ok:
            return None
        try:
            out = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            try:
                kernel32.LocalFree(blob_out.pbData)
            except Exception:  # noqa: BLE001
                pass
        return out
    except Exception:  # noqa: BLE001
        return None


def is_available():
    """True, если DPAPI реально работает (проверка round-trip, кэшируется)."""
    global _AVAILABLE
    if _AVAILABLE is not None:
        return _AVAILABLE
    if not is_windows():
        _AVAILABLE = False
        return False
    probe = b"hive-dpapi-probe"
    enc = _crypt32_call("CryptProtectData", probe)
    if not enc:
        _AVAILABLE = False
        return False
    dec = _crypt32_call("CryptUnprotectData", enc)
    _AVAILABLE = bool(dec == probe)
    return _AVAILABLE


# --------------------------------------------------------------------------- #
# Публичный API
# --------------------------------------------------------------------------- #

def is_protected(value):
    """True, если значение уже в формате dpapi_v1:<base64>."""
    return isinstance(value, str) and value.startswith(PREFIX)


def protect(plaintext):
    """Зашифровать строку. Вернуть "dpapi_v1:<b64>" или None (DPAPI недоступен).

    None -> вызывающий код пишет значение открытым текстом (fallback).
    """
    if plaintext is None:
        return None
    if is_protected(plaintext):
        return plaintext                      # идемпотентно
    if not isinstance(plaintext, str):
        plaintext = str(plaintext)
    if plaintext == "":
        return ""                             # пустое значение не шифруем
    if not is_available():
        dpapi_unavailable_marker()
        return None
    raw = _crypt32_call("CryptProtectData", plaintext.encode("utf-8"))
    if not raw:
        dpapi_unavailable_marker()
        return None
    return PREFIX + base64.b64encode(raw).decode("ascii")


def unprotect(value):
    """Расшифровать "dpapi_v1:<b64>". Вернуть str или None при неудаче.

    Открытое значение возвращается как есть (compat со старым config.json).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        return value
    if not value.startswith(PREFIX):
        return value                          # открытое значение — compat
    if not is_available():
        dpapi_unavailable_marker()
        return None
    try:
        raw = base64.b64decode(value[len(PREFIX):].encode("ascii"), validate=False)
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    dec = _crypt32_call("CryptUnprotectData", raw)
    if dec is None:
        return None
    try:
        return dec.decode("utf-8")
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# ACL: доступ к файлу только текущему пользователю (best-effort)
# --------------------------------------------------------------------------- #

def _current_user():
    """"DOMAIN\\user" или "user" — для icacls."""
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    dom = os.environ.get("USERDOMAIN") or ""
    if user and dom:
        return "%s\\%s" % (dom, user)
    return user


def harden_file_acl(path):
    """Сузить ACL файла/каталога до текущего пользователя (icacls).

    Best-effort: при любой ошибке — warn в stderr, НЕ исключение.
    Возвращает True при успехе.
    """
    if not is_windows():
        return False
    user = _current_user()
    if not user:
        return False
    try:
        p = str(path)
        # /inheritance:r — убрать наследование, /grant:r — заменить права
        r = subprocess.run(
            ["icacls", p, "/inheritance:r", "/grant:r", "%s:(F)" % user],
            capture_output=True, timeout=15,
        )
        if r.returncode != 0:
            try:
                print("[hive] ACL warn: icacls rc=%s for %s" % (r.returncode, p),
                      file=sys.stderr)
            except Exception:  # noqa: BLE001
                pass
            return False
        return True
    except Exception as e:  # noqa: BLE001
        try:
            print("[hive] ACL warn: %s: %s" % (type(e).__name__, path), file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass
        return False


# --------------------------------------------------------------------------- #
# Мини-selftest (python -m hive_agent.dpapi)
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    print("is_windows=%s is_available=%s" % (is_windows(), is_available()))
    if is_available():
        enc = protect("sk-selftest-value")
        assert enc and enc.startswith(PREFIX), "protect failed"
        assert "sk-selftest-value" not in enc, "plaintext leaked into ciphertext"
        assert unprotect(enc) == "sk-selftest-value", "unprotect mismatch"
        assert protect(enc) == enc, "protect not idempotent"
        print("dpapi selftest OK (roundtrip)")
    else:
        assert protect("x") is None, "protect must return None when unavailable"
        assert unprotect("plain") == "plain", "compat passthrough broken"
        print("dpapi selftest OK (fallback mode)")
