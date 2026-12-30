# -*- coding: utf-8 -*-
"""run_python.py — run_python_script с confirm-гейтом и GUARD само-модификации."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time

from ._common import ToolError, ok, err, clamp, get_guard, get_cfg, log_dir
from ..path_guard import PathDenied

__all__ = ["run_python_script"]


def _python_interpreter_ex(cfg):
    """0.9.16 P5-FIX-1: (путь, источник) интерпретатора Python.

    В замороженном exe (PyInstaller) sys.executable = сам exe клиента, и запуск
    [sys.executable, script] означает «запустить себя с аргументами скрипта»
    (argparse -> usage -> rc=2). Поэтому «запуск себя» отсекается не выбором
    бинарника, а ФЛАГОМ --hive-run-script (см. hive_client.py::main, P5-FIX-2).

    Приоритет (senior-порядок):
      1) sys.executable (frozen) — свой exe с флагом --hive-run-script  -> "self"
      2) python внутри _MEIPASS (если положен как datas)                -> "meipass"
      3) config agent.python_executable                                 -> "config"
      4) env HIVE_PYTHON                                                -> "env"
      5) python/python3/py в PATH                                       -> "path"
      6) типовые пути установки                                         -> "typical"
    Пустая строка = не найден (вызывающий обязан вернуть внятную ошибку).
    """
    if not getattr(sys, "frozen", False):
        return sys.executable, "self"
    # 1) свой exe: он умеет «запустить скрипт» по флагу (P5-FIX-2)
    try:
        if getattr(sys, "executable", "") and os.path.isfile(sys.executable):
            return sys.executable, "self"
    except OSError:
        pass
    # 2) интерпретатор внутри бандла (если положен как datas)
    meipass = getattr(sys, "_MEIPASS", "") or ""
    if meipass:
        for rel in (("python", "python.exe"), ("python311", "python.exe"),
                    ("runtime", "python.exe")):
            p = os.path.join(meipass, *rel)
            try:
                if os.path.isfile(p):
                    return p, "meipass"
            except OSError:
                continue
    # 3..6) внешний — только fallback (как раньше)
    cand = []
    try:
        agent = dict(getattr(cfg, "agent", None) or {})
    except Exception:
        agent = {}
    own = str(agent.get("python_executable") or "").strip()
    if own:
        cand.append((own, "config"))
    env_p = str(os.environ.get("HIVE_PYTHON") or "").strip()
    if env_p:
        cand.append((env_p, "env"))
    for name in ("python", "python3", "py"):
        w = shutil.which(name)
        if w:
            cand.append((w, "path"))
    for base in (os.environ.get("LOCALAPPDATA", ""), r"C:\Program Files",
                 r"C:\Python311", r"C:\Python312"):
        if not base:
            continue
        for pat in (("Programs", "Python", "Python311", "python.exe"),
                    ("Programs", "Python", "Python312", "python.exe"),
                    ("Python311", "python.exe"), ("Python312", "python.exe")):
            cand.append((os.path.join(base, *pat), "typical"))
    for c, src in cand:
        try:
            if c and os.path.isfile(c):
                return c, src
        except OSError:
            continue
    return "", ""


def _python_interpreter(cfg) -> str:
    """Совместимая обёртка: только путь (источник — в _python_interpreter_ex)."""
    try:
        return _python_interpreter_ex(cfg)[0]
    except Exception:
        return ""


_GUARD_TOKENS = ("hive_agent/", "hive_agent\\", "main.py", "config.json", ".db")


def _guard_check(code_or_path: str) -> str | None:
    low = code_or_path.lower()
    for tok in _GUARD_TOKENS:
        if tok in low:
            return "GUARD: попытка записи в ядро клиента (%s) запрещена; артефакты — в workdirs " \
                   "(0.9.14 п.11: одноразовые скрипты — в workspace/tools/<task_id>/, проверенные — в tools/)" % tok
    return None


# ------------------------------------------- trusted-script (v0.3.6, P0-5) ---
import hashlib as _hashlib
import re as _re

# Токены, наличие которых ЗАПРЕЩАЕТ считать скрипт доверенным (сеть/процессы/
# удаление файлов): доверенный запуск = локальная обработка данных без sides-effects.
_NETWORK_TOKENS = ("import requests", "import urllib", "import socket",
                   "import http", "from requests", "from urllib", "from socket",
                   "from http", "import ftplib", "import smtplib", "import imaplib",
                   "import paramiko", "import psycopg2", "subprocess",
                   "shutil.rmtree", "os.system", "os.popen", "os.remove",
                   "os.rmdir", "webbrowser", "ctypes")
_RISKY_RE = _re.compile(r"\bos\.(remove|rmdir|system|popen|unlink)\b|\bopen\s*\(\s*['\"][a-z]:", _re.I)


def _net_tokens(text: str) -> list:
    low = text.lower()
    hits = [t for t in _NETWORK_TOKENS if t in low]
    m = _RISKY_RE.search(text)
    if m:
        hits.append(m.group(0).strip()[:40])
    return sorted(set(hits))


def _sha256_file(path) -> str:
    try:
        return _hashlib.sha256(open(str(path), "rb").read()).hexdigest()
    except OSError:
        return ""


def _path_in_list(sp, paths: list) -> bool:
    """Совпадение пути с элементом allowlist: точное (регистронезависимо) или по
    полному пути элемента; «просто имя файла» не считается (слишком широко)."""
    sp_low = os.path.normcase(os.path.abspath(str(sp)))
    for p in paths:
        if not p:
            continue
        if sp_low == os.path.normcase(os.path.abspath(p)):
            return True
    return False


def _trusted_script_check(cfg, sp, code: str):
    """(bool, str) — доверен ли ЭТОТ запуск; причина обязательна (поле ответа)."""
    agent = {}
    try:
        agent = dict(getattr(cfg, "agent", None) or {})
    except Exception:
        agent = {}
    if not agent.get("trusted_scripts_enabled", True):
        return False, "trusted_scripts_enabled=false"
    if sp is None:
        return False, "код строкой, а не файл — доверие не применяется"
    if code:
        return False, "передан и код — доверие не применяется"
    sha = _sha256_file(sp)
    if not sha:
        return False, "sha256 файла недоступен"
    paths = [str(x).strip() for x in (agent.get("trusted_scripts") or []) if str(x).strip()]
    hashes = [str(x).strip().lower() for x in (agent.get("trusted_script_hashes") or []) if str(x).strip()]
    on_list = _path_in_list(sp, paths)
    on_hash = sha.lower() in hashes
    if not (on_list or on_hash):
        return False, ("не в allowlist agent.trusted_scripts / trusted_script_hashes "
                       "(sha256=%s)" % sha[:16])
    try:
        text = open(str(sp), encoding="utf-8", errors="replace").read()
    except OSError as e:
        return False, "не удалось прочитать скрипт: %s" % e
    hits = _net_tokens(text)
    if hits:
        return False, "в скрипте есть сетевые/рискованные вызовы: %s" % ", ".join(hits[:6])
    how = "sha256 в allowlist" if on_hash else "путь в allowlist"
    return True, "trusted: %s, sha256=%s, сетевых вызовов нет" % (how, sha[:16])


def run_python_script(ctx, script_path="", code="", script_args=None, cwd="",
                      timeout_sec=60, max_output=6000, env=None):
    cfg = get_cfg(ctx)
    if not script_path and not code:
        return err("нужен script_path или code")
    guard = get_guard(ctx)
    try:
        if script_path:
            sp = guard.resolve(script_path)
            if not sp.exists():
                return err("нет скрипта: %s" % sp)
        else:
            sp = None
        if cwd:
            cwd_p = guard.resolve(cwd)
        elif sp is not None:
            cwd_p = sp.parent
        else:
            cwd_p = guard.resolve("")
    except PathDenied as e:
        return err(str(e))

    g = _guard_check(script_path or code)
    if g:
        return err(g)

    # confirm-гейт. v0.3.4 (99446aca): если цикл агента УЖЕ спросил человека об этом
    # вызове (ctx["already_confirmed"]) — второй вопрос НЕ задаём. Раньше два вопроса на
    # один tool_call_id затирали друг друга в UI-гейте, и поток агента зависал навсегда
    # («нажал кнопку через 10 секунд — агент больше не функционирует»).
    require_confirm = True
    if cfg is not None:
        require_confirm = bool(getattr(cfg, "agent", {}).get("require_confirm_run_python", True))
    if ctx.get("already_confirmed"):
        require_confirm = False
    # v0.3.6 (4820cd03, P0-5): «доверенный скрипт» = запуск без клика (см. выше).
    trusted_note = None
    if require_confirm:
        try:
            _tr, _why = _trusted_script_check(cfg, sp, code)
        except Exception as e:                     # проверка не должна ронять запуск
            _tr, _why = False, "проверка доверия не удалась: %s" % type(e).__name__
        if _tr:
            require_confirm = False
            trusted_note = _why
        else:
            trusted_note = "not trusted: " + _why
    confirmed_by_user = None
    if require_confirm:
        confirm = ctx.get("confirm")
        preview = "запуск %s\ncwd=%s\nargs=%s" % (
            script_path or ("код: " + (code or "")[:200]), cwd_p, script_args or [])
        if confirm is None:
            return err("подтверждение недоступно (нет UI-колбэка) — запуск отклонён")
        try:
            allow = confirm(ctx.get("tool_call_id", ""), "run_python_script", preview)
        except Exception as e:
            return err("подтверждение недоступно: %s" % e)
        confirmed_by_user = bool(allow)
        if not allow:
            return err("отклонено пользователем")
        stop = ctx.get("stop")
        if stop is not None and stop.is_set():
            return err("остановлено пользователем")

    timeout_sec = clamp(timeout_sec, 5, 600, 60)
    max_output = clamp(max_output, 1000, 20000, 6000)
    args = list(script_args or [])
    # 0.9.16 P5-FIX-1: приоритет СВОЕГО интерпретатора + источник (P5-FIX-4)
    interp, python_source = _python_interpreter_ex(cfg)
    if not interp:
        return err("python-интерпретатор не найден: клиент собран в exe, а рядом нет "
                   "Python. Укажите agent.python_executable в config.json (путь к "
                   "python.exe) или задайте переменную окружения HIVE_PYTHON.")
    # 0.9.16 P5-FIX-2: свой exe (frozen) запускает скрипт по флагу --hive-run-script;
    # для code-строки пишем временный .py в cwd (runpy не принимает -c).
    _self_run = bool(getattr(sys, "frozen", False)) and \
        os.path.normcase(os.path.abspath(interp)) == os.path.normcase(os.path.abspath(sys.executable))
    _tmp_code_path = None
    if _self_run:
        if sp is not None:
            cmd = [interp, "--hive-run-script", str(sp)] + args
        else:
            try:
                _tmp_code_path = os.path.join(
                    str(cwd_p), "_hive_run_%s_%s.py" % (
                        (ctx.get("session_id") or "s")[:8], ctx.get("step", 0)))
                with open(_tmp_code_path, "w", encoding="utf-8") as _f:
                    _f.write(code or "")
            except OSError as e:
                return err("не удалось создать временный скрипт в cwd: %s" % e)
            cmd = [interp, "--hive-run-script", _tmp_code_path] + args
    elif sp is not None:
        cmd = [interp, "-u", str(sp)] + args
    else:
        cmd = [interp, "-u", "-c", code] + args

    # v0.3.3 (81679b76): переменные среды из конфигурации (секция env, панель
    # «Интеграции и переменные среды») + точечные env конкретного вызова.
    # ЗНАЧЕНИЯ В ВЫВОД НЕ ПОПАДАЮТ: наружу идут только ИМЕНА переменных.
    # 0.9.16 P5-FIX-3: НЕ наследуем _PYI_* (висячий _MEIPASS ломает дочерний процесс).
    env_used = {k: v for k, v in os.environ.items() if not k.startswith("_PYI_")}
    cfg_env = {}
    if cfg is not None:
        cfg_env = getattr(cfg, "env", None) or {}
    for k, v in (cfg_env or {}).items():
        if v not in (None, ""):
            env_used[str(k)] = str(v)
    if isinstance(env, dict):
        for k, v in env.items():
            env_used[str(k)] = str(v)

    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout_sec,
                              cwd=str(cwd_p), env=env_used)
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode("utf-8", "replace")
        errt = (e.stderr or b"").decode("utf-8", "replace")
        return err("timeout %ds (увеличьте timeout_sec или уменьшите объём)" % timeout_sec,
                   returncode=-1, stdout=out[:max_output], stderr=errt[:max_output])
    except FileNotFoundError as e:
        return err("python не найден: %s" % e)
    finally:
        if _tmp_code_path:
            try:
                os.remove(_tmp_code_path)
            except OSError:
                pass
    duration = int((time.monotonic() - t0) * 1000)
    stdout = proc.stdout.decode("utf-8", "replace")
    stderr = proc.stderr.decode("utf-8", "replace")
    full_path = None
    truncated = False
    if len(stdout) + len(stderr) > max_output:
        truncated = True
        try:
            d = log_dir(ctx)
            full_path = os.path.join(d, "run_python_%s_%s.log" % (
                (ctx.get("session_id") or "s")[:8], ctx.get("step", 0)))
            with open(full_path, "w", encoding="utf-8") as f:
                f.write("STDOUT:\n" + stdout + "\n\nSTDERR:\n" + stderr)
        except OSError:
            full_path = None
        stdout = stdout[:max_output]
        stderr = stderr[:max(0, max_output - len(stdout))]
    return ok(returncode=proc.returncode, stdout=stdout, stderr=stderr,
              python_executable=interp,
              # 0.9.16 P5-FIX-4: откуда взят интерпретатор (self|meipass|config|env|path|typical)
              python_source=python_source,
              # v0.3.6 P0-5: основание «спросили / не спросили» (аудит)
              trusted_script=trusted_note,
              truncated=truncated, full_output_path=full_path, cwd=str(cwd_p),
              timeout_sec=timeout_sec, duration_ms=duration,
              confirmed_by_user=confirmed_by_user,
              # v0.3.3 (81679b76): ИМЕНА применённых переменных среды —
              # значения (токены Jira/Zabbix) в вывод не попадают намеренно.
              env_applied=sorted(set(list(cfg_env.keys()) +
                                     list((env if isinstance(env, dict) else {}).keys()))))
