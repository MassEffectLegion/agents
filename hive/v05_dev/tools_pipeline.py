# -*- coding: utf-8 -*-
"""tools_pipeline.py — конвейер инструментов агента (задача 199251a8, п.2 ТЗ; S3, alfa).

ТЗ: «агенты могут создавать инструменты (каталог tools как у основных агентов), которые
будут активно использовать и применять ПОСЛЕ того, как пользователь в интерфейсе их
согласует (до этого в интерфейсе будет отображаться информация что инструменты агента
доступны, но НЕ активированы)».

Конвейер (агент НЕ активирует свои инструменты сам — финальный гейт = человек в UI):
  1) draft_tool     — черновик в <app>/workspace/tools_draft/<name>.py (атомарно, path-guard);
  2) selftest_tool  — компиляция + импорт в-процессе + проверка dict PLUGIN + selfcheck(ctx);
  3) propose_tool   — INSERT tools_pending (status='pending') — «создан, НЕ активирован»;
  4) pending_list   — список для UI (вьюха v_tool_pending_view);
  5) approve_tool   — ГЕЙТ ЧЕЛОВЕКА: сверка sha256 файла с записью + копия в <app>/plugins/
                      (доверие по расположению, loader.py) + status='approved';
  6) reject_tool / revoke_tool — отказ / отзыв (revoke убирает файл из plugins/).

Файлы-черновики создаёт НАШ агент, поэтому selftest в-процессе допустим (доверенная модель);
но активация — только явным действием человека в UI (approve через JS-мост, НЕ через LLM:
в PLUGIN.tools approve/reject/revoke НЕ публикуются).

Только stdlib. Таблица tools_pending — из schema_v2.sql (key_gemma, S1); при отсутствии
(база создана раньше) ensure_schema() создаёт её аддитивно (IF NOT EXISTS), 1:1 со схемой.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time

__version__ = "0.1"

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
MAX_CODE_BYTES = 200 * 1024
_PLUGIN_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_\-]{0,63}$")

# ---------------------------------------------------------------- утилиты


def _ok(**kw):
    d = {"ok": True}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False, default=str)


def _err(msg, **kw):
    d = {"ok": False, "error": str(msg)}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False, default=str)


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())


def _sha256_file(path):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def _ctx_root(ctx) -> str:
    """Корень портативного пакета (рядом с exe / каталог исходников)."""
    v = ctx.get("app_root") if isinstance(ctx, dict) else None
    if isinstance(v, str) and v:
        return os.path.abspath(v)
    cfg = ctx.get("cfg") if isinstance(ctx, dict) else None
    for attr in ("app_root", "app_dir"):
        val = getattr(cfg, attr, None)
        if isinstance(val, str) and val:
            return os.path.abspath(val)
    try:
        from v05_dev import kg_paths
        return kg_paths.app_dir()
    except Exception:  # noqa: BLE001 — импорт из-под exe другой
        import hive_agent  # type: ignore
        here = os.path.dirname(os.path.abspath(hive_agent.__file__))
        return os.path.dirname(here)


def _ctx_workdir(ctx) -> str:
    v = ctx.get("workdir") if isinstance(ctx, dict) else None
    if isinstance(v, str) and v:
        return v
    cfg = ctx.get("cfg") if isinstance(ctx, dict) else None
    wds = getattr(cfg, "workdirs", None) or []
    if wds:
        return str(wds[0])
    return os.getcwd()


def _db_path(ctx) -> str:
    store = ctx.get("store") if isinstance(ctx, dict) else None
    for attr in ("path", "db_path", "db"):
        v = getattr(store, attr, None)
        if isinstance(v, str) and v:
            return v
    for key in ("db_path", "sqlite_path", "db"):
        v = ctx.get(key)
        if isinstance(v, str) and v:
            return v
    cfg = ctx.get("cfg") if isinstance(ctx, dict) else None
    for attr in ("db_path", "sqlite_path"):
        v = getattr(cfg, attr, None)
        if isinstance(v, str) and v:
            return v
    return os.path.join(_ctx_root(ctx), "hive.db")


def _con(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect(db_path, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=8000")
    return con


# -*- coding: utf-8 -*-

# ---------------------------------------------------------------- схема
# 1:1 со schema_v2.sql (key_gemma, S1). Только IF NOT EXISTS — аддитивно.
_TOOLS_PENDING_DDL = """
CREATE TABLE IF NOT EXISTS tools_pending (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    file TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    purpose TEXT,
    selftest TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','approved','rejected','revoked')),
    decided_by TEXT, decided_at TEXT, note TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))
);
CREATE INDEX IF NOT EXISTS idx_tp_status ON tools_pending (status, created_at DESC);
"""


def ensure_schema(con: sqlite3.Connection) -> None:
    """Гарантирует наличие tools_pending (для баз, созданных до S1)."""
    con.executescript(_TOOLS_PENDING_DDL)
    con.commit()


def app_root_now() -> str:
    """Корень пакета вне ctx (для CLI/тестов)."""
    try:
        from v05_dev import kg_paths
        return kg_paths.app_dir()
    except Exception:  # noqa: BLE001
        import hive_agent  # type: ignore
        here = os.path.dirname(os.path.abspath(hive_agent.__file__))
        return os.path.dirname(here)


def draft_dir(root: str | None = None) -> str:
    return os.path.join(os.path.abspath(root or app_root_now()), "workspace", "tools_draft")


def plugins_dir(root: str | None = None) -> str:
    return os.path.join(os.path.abspath(root or app_root_now()), "plugins")


def _safe_write_target(path: str, root: str) -> str | None:
    """Возвращает нормализованный путь, если запись разрешена (внутри root), иначе None."""
    p = os.path.abspath(path)
    try:
        if os.path.islink(p):
            return None
        return p if os.path.commonpath([p, os.path.abspath(root)]) == os.path.abspath(root) else None
    except (ValueError, OSError):
        return None


def _atomic_write(path: str, text: str) -> None:
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp_%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---------------------------------------------------------------- draft


def tool_draft(ctx, args):
    """Создаёт/перезаписывает черновик инструмента: workspace/tools_draft/<name>.py."""
    try:
        name = str(args.get("name") or "").strip()
        if args.get("template"):
            code_t = DRAFT_TEMPLATE.replace("mytool", (name or "mytool").lower())
            return _ok(action="template", code=code_t,
                       note="Заполните код и передайте обратно в tool_draft.")
        code = args.get("code") or ""
        purpose = str(args.get("purpose") or "")[:500]
        if not _NAME_RE.match(name):
            return _err("недопустимое имя инструмента", hint="строчные латинские, 3-64, "
                            "начинается с буквы, например 'report_pdf'")
        if not code or not code.strip():
            return _err("пустой код")
        if len(code.encode("utf-8")) > MAX_CODE_BYTES:
            return _err("код слишком большой (>200KB) — разбейте на части")
        root = _ctx_root(ctx)
        target = _safe_write_target(os.path.join(draft_dir(root), name + ".py"), root)
        if target is None:
            return _err("запись запрещена path-guard'ом (только внутри каталога приложения)")
        # Черновик обязан быть плагин-модулем (dict PLUGIN) — проверяем сразу, чтобы
        # агент не тратил ходы на явно битые файлы.
        probe = compile_probe(code)
        if probe:
            return _err("не проходит компиляцию (selftest всё равно запустится)", detail=probe)
        _atomic_write(target, code)
        return _ok(action="draft", name=name, file=target, bytes=len(code.encode("utf-8")),
                   purpose=purpose,
                   note="черновик создан; дальше: tool_selftest, затем tool_propose. "
                        "Инструмент НЕ активирован.")
    except Exception as ex:  # noqa: BLE001
        return _err(f"{type(ex).__name__}: {ex}")


def compile_probe(code: str) -> str:
    """Лёгкая проверка синтаксиса ДО записи. Пустая строка = ок."""
    try:
        compile(code, "<tool-draft>", "exec")
        return ""
    except SyntaxError as ex:
        return f"line {ex.lineno}: {ex.msg}"


# ---------------------------------------------------------------- selftest
# Импорт черновика — проверенный паттерн loader.py (spec_from_file_location),
# но в ВРЕМЕННУЮ директорию (не в plugins/, чтобы не активировать).


def _import_in_process(code: str, name: str, root: str):
    """Возвращает (mod, err). Модуль регистрируется как hive_toolforge_draft_<name>."""
    import importlib.util
    tmpdir = os.path.join(os.path.abspath(root), "workspace", "tools_draft", ".selftest_tmp")
    os.makedirs(tmpdir, exist_ok=True)
    tmpfile = os.path.join(tmpdir, name + ".py")
    _atomic_write(tmpfile, code)
    modname = "hive_toolforge_draft_" + name
    try:
        spec = importlib.util.spec_from_file_location(modname, tmpfile)
        if spec is None or spec.loader is None:
            return None, "не удалось построить spec для %s" % name
        mod = importlib.util.module_from_spec(spec)
        sys.modules[modname] = mod
        spec.loader.exec_module(mod)
        return mod, ""
    except BaseException as ex:  # noqa: BLE001 — чужой код может поднять что угодно
        sys.modules.pop(modname, None)
        return None, "%s: %s" % (type(ex).__name__, ex)
    finally:
        try:
            os.unlink(tmpfile)
        except OSError:
            pass


def _module_plugin(mod) -> dict | None:
    plugin = getattr(mod, "PLUGIN", None)
    return plugin if isinstance(plugin, dict) else None


def _pop_draft(name: str):
    sys.modules.pop("hive_toolforge_draft_" + name, None)


def selftest_tool(ctx, args):
    """Проверка черновика: компиляция + импорт + dict PLUGIN + selfcheck(ctx)."""
    try:
        name = str(args.get("name") or "").strip()
        root = _ctx_root(ctx)
        path = os.path.join(draft_dir(root), name + ".py")
        if not os.path.isfile(path):
            return _err("черновик не найден — сначала tool_draft", expected=path)
        with open(path, encoding="utf-8") as fh:
            code = fh.read()
        out = {"name": name, "file": path, "sha256": _sha256_file(path), "checks": {}}
        probe = compile_probe(code)
        out["checks"]["compile"] = "ok" if not probe else ("FAIL " + probe)
        if probe:
            return _err("selftest FAIL", **out)
        mod, imp_err = _import_in_process(code, name, root)
        out["checks"]["import"] = "ok" if not imp_err else ("FAIL " + imp_err)
        if imp_err:
            return _err("selftest FAIL", **out)
        plugin = _module_plugin(mod)
        if plugin is None:
            out["checks"]["plugin_dict"] = "FAIL нет dict PLUGIN (нужен: name/tools/schema/handler)"
            _pop_draft(name)
            return _err("selftest FAIL", **out)
        out["checks"]["plugin_dict"] = "ok"
        pname = str(plugin.get("name") or "")
        if not _PLUGIN_NAME_RE.match(pname):
            out["checks"]["plugin_name"] = "FAIL некорректное PLUGIN['name']=%r" % pname
            _pop_draft(name)
            return _err("selftest FAIL", **out)
        tools = plugin.get("tools")
        if not isinstance(tools, list) or not tools:
            out["checks"]["tools_list"] = "FAIL PLUGIN['tools'] пуст"
            _pop_draft(name)
            return _err("selftest FAIL", **out)
        bad = [t for t in tools if not (isinstance(t, dict)
                                        and isinstance(t.get("schema"), dict)
                                        and callable(t.get("handler")))]
        if bad:
            out["checks"]["tools_list"] = "FAIL %d схем без schema/handler" % len(bad)
            _pop_draft(name)
            return _err("selftest FAIL", **out)
        out["checks"]["tools_list"] = "ok (%d инструментов)" % len(tools)
        sc = getattr(mod, "selfcheck", None)
        if callable(sc):
            try:
                res = sc(ctx)
                ok = not isinstance(res, dict) or res.get("ok", True)
                out["checks"]["selfcheck"] = "ok" if ok else (
                    "WARN " + json.dumps(res, ensure_ascii=False, default=str)[:200])
            except Exception as ex:  # noqa: BLE001
                out["checks"]["selfcheck"] = "WARN %s: %s" % (type(ex).__name__, str(ex)[:120])
        else:
            out["checks"]["selfcheck"] = "absent (допустимо)"
        _pop_draft(name)
        out["ok"] = True
        out["plugin_name"] = pname
        out["plugin_tools"] = [t["schema"]["function"]["name"] for t in tools
                               if isinstance(t.get("schema"), dict)
                               and isinstance(t["schema"].get("function"), dict)]
        return json.dumps(out, ensure_ascii=False, default=str)
    except Exception as ex:  # noqa: BLE001
        return _err(f"{type(ex).__name__}: {ex}")

# -*- coding: utf-8 -*-

# ---------------------------------------------------------------- propose (agent)


def _row_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    if d.get("selftest"):
        try:
            d["selftest"] = json.loads(d["selftest"])
        except (ValueError, TypeError):
            pass
    return d


def propose_tool(ctx, args):
    """Ставит инструмент в очередь согласования (tools_pending, status='pending').

    Файл НЕ копируется в plugins/ — инструмент остаётся НЕАКТИВИРОВАННЫМ, пока
    человек не нажмёт «Одобрить» в UI (approve через JS-мост, не LLM)."""
    try:
        name = str(args.get("name") or "").strip()
        root = _ctx_root(ctx)
        path = os.path.join(draft_dir(root), name + ".py")
        if not os.path.isfile(path):
            return _err("черновик не найден — сначала tool_draft", expected=path)
        st = json.loads(selftest_tool(ctx, {"name": name}))
        if not st.get("ok"):
            return _err("selftest не пройден — инструмент нельзя предложить",
                        selftest=st.get("checks"))
        sha = _sha256_file(path)
        purpose = str(args.get("purpose") or "")[:500]
        db = _db_path(ctx)
        os.makedirs(os.path.dirname(db), exist_ok=True)
        con = _con(db)
        try:
            ensure_schema(con)
            row = con.execute("SELECT id, status FROM tools_pending WHERE name=?",
                              (name,)).fetchone()
            if row and row["status"] in ("approved", "pending"):
                if row["status"] == "approved":
                    return _err("инструмент уже одобрен и активен — чтобы заменить: "
                                "сначала tool_revoke из UI, затем новый draft", id=row["id"])
                con.execute("UPDATE tools_pending SET file=?, sha256=?, purpose=?, selftest=?, "
                            "status='pending', decided_by=NULL, decided_at=NULL, note=? WHERE id=?",
                            (path, sha, purpose, json.dumps(st, ensure_ascii=False, default=str),
                             "черновик обновлён — нужно согласовать заново", row["id"]))
                action = "updated"
            else:
                con.execute(
                    "INSERT INTO tools_pending (name, file, sha256, purpose, selftest, status, note) "
                    "VALUES (?,?,?,?,?,'pending',?) "
                    "ON CONFLICT(name) DO UPDATE SET file=excluded.file, sha256=excluded.sha256, "
                    "purpose=excluded.purpose, selftest=excluded.selftest, status='pending', "
                    "decided_by=NULL, decided_at=NULL, note=excluded.note",
                    (name, path, sha, purpose,
                     json.dumps(st, ensure_ascii=False, default=str),
                     "предложен агентом (toolforge)"))
                action = "created"
            con.commit()
            rid = con.execute("SELECT id FROM tools_pending WHERE name=?", (name,)).fetchone()["id"]
        finally:
            con.close()
        return _ok(action=action, id=rid, name=name, file=path, sha256=sha[:16],
                   status="pending", purpose=purpose,
                   note="Создан, НЕ активирован. Согласование — только человеком в UI "
                        "(Настройки -> Инструменты агента -> Одобрить).")
    except Exception as ex:  # noqa: BLE001
        return _err(f"{type(ex).__name__}: {ex}")


# ---------------------------------------------------------------- pending (UI)


def pending_list(ctx, args=None):
    """Список инструментов-кандидатов для UI (все статусы, pending первыми)."""
    try:
        args = args or {}
        status = str(args.get("status") or "").strip()
        db = _db_path(ctx)
        if not os.path.isfile(db):
            return _ok(items=[], db_exists=False, note="БД ещё не создана")
        con = _con(db)
        try:
            tables = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "tools_pending" not in tables:
                return _ok(items=[], note="таблица tools_pending ещё не создана (до S1-миграции)")
            if status:
                rows = con.execute(
                    "SELECT id, name, file, substr(sha256,1,16) AS sha16, purpose, selftest, "
                    "status, decided_by, decided_at, note, created_at "
                    "FROM tools_pending WHERE status=? ORDER BY created_at DESC",
                    (status,)).fetchall()
            else:
                rows = con.execute(
                    "SELECT id, name, file, substr(sha256,1,16) AS sha16, purpose, selftest, "
                    "status, decided_by, decided_at, note, created_at "
                    "FROM tools_pending ORDER BY (status='pending') DESC, created_at DESC"
                ).fetchall()
        finally:
            con.close()
        items = [_row_dict(r) for r in rows]
        return _ok(items=items, count=len(items))
    except Exception as ex:  # noqa: BLE001
        return _err(f"{type(ex).__name__}: {ex}")

# -*- coding: utf-8 -*-

# ---------------------------------------------------------------- approve/reject/revoke (ГЕЙТ ЧЕЛОВЕКА)
# ВАЖНО: эти функции вызываЮТСЯ ТОЛЬКО из UI (JS-мост), никогда из LLM-цикла.
# В PLUGIN.tools ниже они НЕ публикуются — агент физически не может себя активировать.


def _fetch_pending(con: sqlite3.Connection, name: str):
    return con.execute("SELECT * FROM tools_pending WHERE name=?", (name,)).fetchone()


def approve_tool(ctx, args):
    """ОДОБРЕНИЕ ЧЕЛОВЕКОВ (UI): сверка sha256 + копия в <app>/plugins/ + status='approved'.

    После успешного approve следующий plugins.reload() подхватит файл (доверие по
    расположению: <exe>/plugins). Если файл изменился после propose — approve ОТКАЗ,
    агенту надо заново selftest+propose (анти-подмена)."""
    try:
        name = str(args.get("name") or "").strip()
        decided_by = str(args.get("decided_by") or "human_ui")[:100]
        root = _ctx_root(ctx)
        db = _db_path(ctx)
        con = _con(db)
        try:
            ensure_schema(con)
            row = _fetch_pending(con, name)
            if row is None:
                return _err("инструмент не найден в tools_pending", name=name)
            if row["status"] == "approved":
                return _err("уже одобрен", id=row["id"])
            if row["status"] == "revoked":
                return _err("инструмент отозван — создайте новый draft (режим revoke "
                            "блокирует повторное одобрение той же версии)", id=row["id"])
            fpath = row["file"]
            if not os.path.isfile(fpath):
                return _err("файл черновика не существует", file=fpath,
                            hint="возможно удалён; агенту нужен новый tool_draft")
            sha_now = _sha256_file(fpath)
            if sha_now != row["sha256"]:
                con.execute("UPDATE tools_pending SET status='rejected', decided_by=?, "
                            "decided_at=?, note=? WHERE id=?",
                            (decided_by, _now(),
                             "approve ОТКАЗ: файл изменился после propose (sha256 mismatch)",
                             row["id"]))
                con.commit()
                return _err("approve ОТКАЗ: файл изменился после propose (sha256 mismatch) — "
                            "запись помечена rejected; агенту: новый draft+selftest+propose",
                            expected_sha=row["sha256"][:16], actual_sha=sha_now[:16])
            # Финальная проверка содержимого (плагин валиден) — защита от битого файла.
            st = selftest_tool(ctx, {"name": name})
            stj = json.loads(st)
            if not stj.get("ok"):
                con.execute("UPDATE tools_pending SET status='rejected', decided_by=?, "
                            "decided_at=?, note=? WHERE id=?",
                            (decided_by, _now(),
                             "approve ОТКАЗ: selftest на момент одобрения не пройден", row["id"]))
                con.commit()
                return _err("approve ОТКАЗ: selftest не пройден", checks=stj.get("checks"))
            dst = _safe_write_target(os.path.join(plugins_dir(root), "hive_plugin_" + name + ".py"),
                                     root)
            if dst is None:
                return _err("копирование в plugins/ запрещено path-guard'ом")
            shutil.copy2(fpath, dst)
            con.execute("UPDATE tools_pending SET status='approved', file=?, decided_by=?, "
                        "decided_at=?, note=? WHERE id=?",
                        (dst, decided_by, _now(),
                         "одобрен человеком; файл активен в plugins/", row["id"]))
            con.commit()
        finally:
            con.close()
        return _ok(action="approve", name=name, id=row["id"], active_file=dst,
                   sha256=sha_now[:16], decided_by=decided_by,
                   note="Инструмент АКТИВИРОВАН. Подхватится при plugins.reload() "
                        "(следующий цикл агента) без пересборки exe.")
    except Exception as ex:  # noqa: BLE001
        return _err(f"{type(ex).__name__}: {ex}")


def reject_tool(ctx, args):
    """ОТКАЗ ЧЕЛОВЕКА (UI): status='rejected', файл не копируется в plugins/."""
    try:
        name = str(args.get("name") or "").strip()
        decided_by = str(args.get("decided_by") or "human_ui")[:100]
        note = str(args.get("note") or "отклонено человеком")[:500]
        db = _db_path(ctx)
        con = _con(db)
        try:
            ensure_schema(con)
            row = _fetch_pending(con, name)
            if row is None:
                return _err("инструмент не найден в tools_pending", name=name)
            if row["status"] == "approved":
                return _err("инструмент активен — сначала tool_revoke", id=row["id"])
            if row["status"] != "pending":
                return _err("отказ возможен только из status='pending'",
                            status=row["status"], id=row["id"])
            con.execute("UPDATE tools_pending SET status='rejected', decided_by=?, decided_at=?, "
                        "note=? WHERE id=?", (decided_by, _now(), note, row["id"]))
            con.commit()
        finally:
            con.close()
        return _ok(action="reject", name=name, id=row["id"], status="rejected",
                   note="Агенту видно: инструмент отклонён (tool_pending_list).")
    except Exception as ex:  # noqa: BLE001
        return _err(f"{type(ex).__name__}: {ex}")


def revoke_tool(ctx, args):
    """ОТЗЫВ ЧЕЛОВЕКА (UI): активный инструмент выключается (файл убирается из plugins/)."""
    try:
        name = str(args.get("name") or "").strip()
        decided_by = str(args.get("decided_by") or "human_ui")[:100]
        db = _db_path(ctx)
        con = _con(db)
        try:
            ensure_schema(con)
            row = _fetch_pending(con, name)
            if row is None:
                return _err("инструмент не найден в tools_pending", name=name)
            if row["status"] != "approved":
                return _err("отзывать можно только одобренный инструмент",
                            status=row["status"], id=row["id"])
            fpath = row["file"]
            removed = False
            if os.path.isfile(fpath) and os.path.normpath(
                    os.path.dirname(fpath)) == os.path.normpath(plugins_dir(_ctx_root(ctx))):
                os.unlink(fpath)
                removed = True
            con.execute("UPDATE tools_pending SET status='revoked', decided_by=?, decided_at=?, "
                        "note=? WHERE id=?",
                        (decided_by, _now(), "отозван человеком; файл из plugins/ удалён=%s" % removed,
                         row["id"]))
            con.commit()
        finally:
            con.close()
        return _ok(action="revoke", name=name, id=row["id"], file_removed=removed,
                   note="Инструмент деактивирован; подхватится при plugins.reload().")
    except Exception as ex:  # noqa: BLE001
        return _err(f"{type(ex).__name__}: {ex}")

# -*- coding: utf-8 -*-

# ---------------------------------------------------------------- шаблон (подсказка агенту)

DRAFT_TEMPLATE = '''# -*- coding: utf-8 -*-
"""<name> — пользовательский инструмент hive (создан агентом, ждёт согласования).

Только stdlib (sqlite3, json, urllib, os, time). Контракт плагина: dict PLUGIN
(plugins/loader.py). Активация — только после «Одобрить» в UI.
"""
from __future__ import annotations

import json

__version__ = "0.1"


def _ok(**kw):
    d = {"ok": True}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False, default=str)


def _err(msg, **kw):
    d = {"ok": False, "error": str(msg)}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False, default=str)


def my_tool(ctx, args):
    """Опишите, что делает инструмент. ctx: store/cfg/workdir; args — из схемы ниже."""
    return _ok(action="example")


PLUGIN = {
    "name": "mytool",
    "version": __version__,
    "description": "Коротко: что даёт пользователю.",
    "requires": [],
    "tools": [
        {"schema": {"type": "function", "function": {"name": "my_tool",
             "description": "Что делает, какие аргументы.",
             "parameters": {"type": "object", "properties": {}, "required": []}}},
         "handler": my_tool, "destructive": False},
    ],
}


def selfcheck(ctx):
    return {"ok": True, "version": __version__}
'''

# ---------------------------------------------------------------- публичный плагин
# АГЕНТУ доступны только: draft / selftest / propose / pending_list.
# approve / reject / revoke — ИСКЛЮЧИТЕЛЬНО человек (UI, JS-мост).


def _schema(name, desc, props, required):
    return {"type": "function",
            "function": {"name": name, "description": desc,
                         "parameters": {"type": "object", "properties": props,
                                        "required": required}}}


PLUGIN = {
    "name": "toolforge",
    "version": __version__,
    "description": "Самодостроение hive (п.2 ТЗ): агент создаёт черновики инструментов, "
                   "проверяет их (selftest) и ставит в очередь согласования. Активация — "
                   "только человеком в UI (approve); до этого инструменты НЕ активны.",
    "requires": [],
    "tools": [
        {"schema": _schema(
            "tool_draft",
            "Создать/перезаписать черновик пользовательского инструмента в "
            "workspace/tools_draft/<name>.py. code обязан быть плагин-модулем "
            "(dict PLUGIN + handler; см. tool_draft template=true). Только stdlib. "
            "Инструмент после draft НЕ активирован.",
            {"name": {"type": "string", "description": "латинское имя, 3-64, с буквы"},
             "code": {"type": "string", "description": "полный код .py"},
             "purpose": {"type": "string", "description": "1-2 предложения: зачем инструмент"},
             "template": {"type": "boolean", "description": "true = вернуть шаблон (не писать)"}},
            ["name", "code"]),
         "handler": tool_draft, "destructive": False},
        {"schema": _schema(
            "tool_selftest",
            "Проверить черновик: компиляция + импорт + dict PLUGIN + selfcheck(). "
            "Вердикт ok/FAIL с деталями. Запускать после tool_draft и до tool_propose.",
            {"name": {"type": "string"}}, ["name"]),
         "handler": selftest_tool, "destructive": False},
        {"schema": _schema(
            "tool_propose",
            "Поставить прошедший selftest инструмент в очередь согласования "
            "(tools_pending, status='pending' = «создан, НЕ активирован»). "
            "Финальное включение — только человек в UI.",
            {"name": {"type": "string"}, "purpose": {"type": "string"}}, ["name"]),
         "handler": propose_tool, "destructive": False},
        {"schema": _schema(
            "tool_pending_list",
            "Список инструментов агента и их статус согласования "
            "(pending/approved/rejected/revoked) — «созданы, но НЕ активированы».",
            {"status": {"type": "string",
                        "description": "фильтр: pending|approved|rejected|revoked (пусто = все)"}},
            []),
         "handler": pending_list, "destructive": False},
    ],
}

__all__ = ["PLUGIN", "selfcheck", "tool_draft", "selftest_tool", "propose_tool",
           "pending_list", "approve_tool", "reject_tool", "revoke_tool", "ensure_schema",
           "compile_probe", "DRAFT_TEMPLATE"]


def selfcheck(ctx):
    """Хук лоадера: БД видна, каталоги на месте, схема создаваема."""
    try:
        db = _db_path(ctx)
        root = _ctx_root(ctx)
        return {"ok": True, "version": __version__, "db": db, "db_exists": os.path.isfile(db),
                "draft_dir": draft_dir(root), "plugins_dir": plugins_dir(root)}
    except Exception as ex:  # noqa: BLE001
        return {"ok": False, "error": f"{type(ex).__name__}: {ex}"}
