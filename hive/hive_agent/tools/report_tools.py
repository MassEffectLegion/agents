# -*- coding: utf-8 -*-
"""hive_agent/tools/report_tools.py — 0.9.17 P9(a): агент САМ пишет человеку.

LIVE-жалоба человека: `human_request` = 0 строк, итог задачи он не видел.
Причина: канал был write-only со стороны UI (агент в него не писал).

Инструмент `report_to_human(text, kind='report'|'question')`:
  * kind='report'   -> INSERT human_request (status='wait', kind='info') — итог
                       задачи виден человеку в панели «Вопросы» (UI #tk-questions);
  * kind='question' -> INSERT human_request (status='wait', kind='question') и
                       ОЖИДАНИЕ ответа человека до 300 с (опрос human_response,
                       stop-событие разблокирует, таймаут не вечный).

RISK-1 (проверено по v05_dev/schema_v2.sql:64-75) — CHECK-ограничения таблицы:
    status CHECK IN ('wait','new','answered','done','canceled')   -> 'replied' НЕЛЬЗЯ
    kind   CHECK IN ('question','confirm_close','permission','info') -> 'report' НЕЛЬЗЯ
Поэтому публичный API остаётся как в ТЗ (kind='report'|'question'), а маппинг в
строку БД делает `_KIND_MAP` = {'report': 'info', 'question': 'question'}.
Схему НЕ меняем. Ответ человека UI пишет как status='answered' + answered_at.

Таймаут: по умолчанию 300 с (ТЗ), кламп 5..600. По таймауту — ok(answered=False):
вопрос ОСТАЁТСЯ в human_request, человек ответит позже, а живой цикл доставит ответ
через agent_loop._drain_human_requests (0.9.16 P9-FIX-4).
"""
from __future__ import annotations

import sqlite3
import time

from ._common import err, ok

__all__ = ["report_to_human", "KIND_MAP", "DEFAULT_TIMEOUT_SEC"]

# Публичный kind -> kind в БД (CHECK-совместимо). См. RISK-1 в шапке.
KIND_MAP = {"report": "info", "question": "question", "info": "info"}
DEFAULT_TIMEOUT_SEC = 300
MAX_TIMEOUT_SEC = 600
MIN_TIMEOUT_SEC = 5
MAX_TEXT_LEN = 4000
POLL_STEP_SEC = 0.5

_INSERT_SQL = (
    "INSERT INTO human_request (task_id, session_id, status, quest, kind, created_at)"
    " VALUES (?,?, 'wait', ?, ?, strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))"
)


# --------------------------------------------------------------------------- #
# доступ к БД: сначала ctx["store"] (Store цикла), иначе sqlite3 по cfg.db_path
# --------------------------------------------------------------------------- #

def _store_of(ctx):
    st = (ctx or {}).get("store")
    if st is not None and hasattr(st, "execute") and hasattr(st, "query_all"):
        return st
    return None


def _fallback_con(ctx):
    """Прямое соединение с БД очереди (когда ctx["store"] не передан — тесты/CLI)."""
    cfg = (ctx or {}).get("cfg")
    db_path = (ctx or {}).get("db_path")
    if not db_path and cfg is not None:
        db_path = getattr(cfg, "db_path", "") or ""
    if not db_path:
        return None
    try:
        con = sqlite3.connect(str(db_path), timeout=10.0)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.Error:
        return None


def _insert(ctx, task_id, session_id, quest, kind_db):
    """INSERT human_request -> (request_id | None, error_text)."""
    st = _store_of(ctx)
    if st is not None:
        try:
            st.execute(_INSERT_SQL, (task_id, session_id, quest, kind_db))
        except Exception as e:  # noqa: BLE001
            return None, "%s: %s" % (type(e).__name__, e)
        try:
            rows = st.query_all(
                "SELECT id FROM human_request WHERE task_id IS ? AND quest=?"
                " ORDER BY id DESC LIMIT 1", (task_id, quest)) or []
            if rows:
                return int(rows[0]["id"]), ""
        except Exception:  # noqa: BLE001
            pass
        return None, ""

    con = _fallback_con(ctx)
    if con is None:
        return None, "нет доступа к БД (ctx['store'] не передан и db_path не задан)"
    try:
        cur = con.execute(_INSERT_SQL, (task_id, session_id, quest, kind_db))
        con.commit()
        return int(cur.lastrowid), ""
    except sqlite3.Error as e:
        return None, "%s: %s" % (type(e).__name__, e)
    finally:
        try:
            con.close()
        except sqlite3.Error:
            pass


def _read_answer(ctx, request_id):
    """(status, human_response) строки human_request."""
    st = _store_of(ctx)
    if st is not None:
        try:
            rows = st.query_all(
                "SELECT status, human_response FROM human_request WHERE id=?",
                (int(request_id),)) or []
            if rows:
                r = rows[0]
                return str(r.get("status") or ""), str(r.get("human_response") or "")
        except Exception:  # noqa: BLE001
            return "", ""
        return "", ""
    con = _fallback_con(ctx)
    if con is None:
        return "", ""
    try:
        row = con.execute(
            "SELECT status, human_response FROM human_request WHERE id=?",
            (int(request_id),)).fetchone()
        if row is None:
            return "", ""
        return str(row["status"] or ""), str(row["human_response"] or "")
    except sqlite3.Error:
        return "", ""
    finally:
        try:
            con.close()
        except sqlite3.Error:
            pass


def _as_task_id(v):
    """task_id в human_request — INTEGER REFERENCES task_queue(id); мусор -> None."""
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# инструмент
# --------------------------------------------------------------------------- #

_WAIT_WHERE = ("status NOT IN ('done','failed','canceled','waiting_human',"
               "'need_confirm_close')")


def _set_waiting_human(ctx, task_id):
    """0.9.19 FIX-3(a): синхронно перевести задачу в waiting_human.

    Паттерн kg_queue.ask_human (m2/kg_queue.py): UPDATE task_queue SET
    status='waiting_human' с WHERE-гейтом — терминальные (done/failed/
    canceled), уже waiting_human и need_confirm_close НЕ трогаем, иначе
    вопрос «оживлял» бы закрытую задачу.

    Возвращает (True, '') если статус изменён, (False, причина) при ошибке
    доступа к БД. Канал — как в _insert/_read_answer: ctx['store'] (Store
    цикла), иначе sqlite3 по cfg.db_path.
    """
    if task_id is None:
        return False, "task_id отсутствует — waiting_human не выставлен"
    sql = ("UPDATE task_queue SET status='waiting_human', updated_at="
           "strftime('%Y-%m-%dT%H:%M:%f+00:00','now') "
           "WHERE id=? AND " + _WAIT_WHERE)
    st = _store_of(ctx)
    if st is not None:
        try:
            cur = st.execute(sql, (int(task_id),))
            changed = getattr(cur, "rowcount", 1)
            _cm = getattr(st, "commit", None)
            if callable(_cm):
                try:
                    _cm()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            return False, "%s: %s" % (type(e).__name__, e)
        return (changed != 0), ""
    con = _fallback_con(ctx)
    if con is None:
        return False, "нет доступа к БД (ctx['store'] не передан и db_path не задан)"
    try:
        cur = con.execute(sql, (int(task_id),))
        con.commit()
        return (cur.rowcount != 0), ""
    except sqlite3.Error as e:
        return False, "%s: %s" % (type(e).__name__, e)
    finally:
        try:
            con.close()
        except sqlite3.Error:
            pass


def report_to_human(ctx: dict, args: dict | None = None) -> str:
    """Отчёт/вопрос человеку через human_request (0.9.19 FIX-3(a): question =>

    args: text (обязательно), kind ('report'|'question', default 'report'),
          timeout_sec (только для question, default 300), task_id (опц.).
    """
    args = args or {}
    text = args.get("text")
    if text is None:
        text = args.get("message")
    if not isinstance(text, str) or not text.strip():
        return err("нужен непустой text — что именно сообщить человеку")
    text = text.strip()
    if len(text) > MAX_TEXT_LEN:
        text = text[:MAX_TEXT_LEN]

    kind_in = str(args.get("kind") or "report").strip().lower()
    if kind_in not in KIND_MAP:
        return err("kind должен быть 'report' или 'question'",
                   allowed=["report", "question"])
    kind_db = KIND_MAP[kind_in]

    try:
        timeout = int(args.get("timeout_sec") or DEFAULT_TIMEOUT_SEC)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT_SEC
    timeout = max(MIN_TIMEOUT_SEC, min(MAX_TIMEOUT_SEC, timeout))

    stop = (ctx or {}).get("stop")
    if stop is not None and getattr(stop, "is_set", lambda: False)():
        return err("остановлено пользователем", reason="stopped")

    task_id = _as_task_id(args.get("task_id") if args.get("task_id") is not None
                          else (ctx or {}).get("task_id"))
    session_id = (ctx or {}).get("session_id")

    req_id, ins_err = _insert(ctx, task_id, session_id, text, kind_db)
    if ins_err:
        return err("не удалось записать human_request: %s" % ins_err,
                   kind=kind_in, kind_db=kind_db)
    if req_id is None:
        return err("human_request записан, но id не получен — проверь таблицу",
                   kind=kind_in, kind_db=kind_db)

    # 0.9.19 FIX-3(a) (SPEC §3, P3): вопрос => задача ОБЯЗАНА уйти в
    # waiting_human, иначе агент тут же зовёт finish_task и задача
    # закрывается, а человек вопроса не видел (hive.db человека: task 3=done
    # при human_request #7 kind='question' status='wait'). Диспетчер
    # waiting_human не берёт (v_next_runnable); finish_task откажет
    # (apply_0919_fix3b.py). Ошибка перевода НЕ роняет инструмент: вопрос
    # уже записан — причину отдаём полями waiting_set/waiting_err.
    waiting_set, waiting_err = True, ""
    if kind_db == "question":
        waiting_set, waiting_err = _set_waiting_human(ctx, task_id)

    # --- отчёт (report/info): человек увидит итог в панели «Вопросы», ждать нечего ---
    if kind_db != "question":
        return ok(request_id=req_id, kind=kind_in, kind_db=kind_db,
                  status="wait", task_id=task_id, text_len=len(text),
                  note="итог записан в human_request (kind='info') — человек увидит "
                       "его в панели «Вопросы»")

    # --- вопрос: ждём ответ человека (не вечно) ---
    t0 = time.monotonic()
    deadline = t0 + timeout
    while time.monotonic() < deadline:
        if stop is not None and getattr(stop, "is_set", lambda: False)():
            return err("остановлено пользователем во время ожидания ответа",
                       reason="stopped", request_id=req_id, kind=kind_in,
                       kind_db=kind_db, waited_ms=int((time.monotonic() - t0) * 1000))
        status, answer = _read_answer(ctx, req_id)
        if answer.strip():
            return ok(request_id=req_id, kind=kind_in, kind_db=kind_db,
                      answered=True, status=status or "answered",
                      answer=answer.strip()[:MAX_TEXT_LEN],
                      waited_ms=int((time.monotonic() - t0) * 1000),
                      note="ответ человека получен — используй его и продолжай")
        time.sleep(POLL_STEP_SEC)

    return ok(request_id=req_id, kind=kind_in, kind_db=kind_db,
              answered=False, status="wait", reason="timeout",
              # 0.9.19 FIX-3(a): задача в waiting_human — finish_task откажет
              # (apply_0919_fix3b.py), ждём ответ человека, НЕ закрываем.
              waiting_human=True, waiting_set=waiting_set, waiting_err=waiting_err,
              waited_ms=int((time.monotonic() - t0) * 1000),
              note="человек не ответил за %d с. Вопрос ОСТАЛСЯ в human_request — "
                   "не выдумывай ответ; продолжай то, что не зависит от ответа, "
                   "либо заверши задачу с пометкой «ждёт ответа человека»." % timeout)
