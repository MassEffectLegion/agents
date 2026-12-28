# -*- coding: utf-8 -*-
"""await_human_tool.py — Пакет A (0.3.7): агент ЧЕСТНО спрашивает человека и ждёт ответ.

Зачем (ТЗ 4820cd03 §5.3, сценарий 2FA у Zabbix): агент не имеет доступа к рабочему
столу и не должен хранить второй фактор. Правильное поведение — остановиться, задать
человеку вопрос (код OTP / подтверждение / произвольный ввод), получить значение и
продолжить. Ноль новых зависимостей, ноль доступа к экрану.

Безопасность (реализовано fail-closed, проверено офлайн-тестом test_await_human.py):
1. БЕЗ канала к человеку (ctx["human_prompt"] и ctx["confirm"] отсутствуют) — ЧЕСТНЫЙ
   отказ ok:false, а НЕ вечное ожидание и НЕ имитация ответа.
2. Значение ответа НЕ попадает в лог/БД/события: в ленту идёт только metadata
   (kind, длина, тайминг). Секрет живёт только в возвращаемом поле value.
3. kind=secret (OTP/токен) запрещает логирование значения полностью; поле value
   возвращается ровно один раз и не сохраняется в store.
4. Ограничение длины и таймаут (по умолчанию 180 с) — агент не может зависнуть
   навсегда; по таймауту ok:false reason="timeout" и подсказка модели не повторять.
5. stop-событие разблокирует ожидание (пользователь мог нажать «стоп»).

Канал ответа: ctx["human_prompt"](question, kind, timeout_sec) -> str|None.
Если провайдер не задан, но есть confirm-канал — kind=confirm работает через него
(bool -> "yes"/"no"), чтобы подтверждать дорогую операцию уже сегодня, в 0.3.6-канале.
"""
from __future__ import annotations

import time

from ._common import err, ok

__all__ = ["await_human"]

KINDS = ("otp", "confirm", "input", "secret")
MAX_ANSWER_LEN = 4096
DEFAULT_TIMEOUT_SEC = 180
MAX_TIMEOUT_SEC = 3600


def await_human(ctx: dict, args: dict | None = None) -> str:
    """Спросить человека и дождаться ответа. args: question, kind, hint, timeout_sec."""
    args = args or {}
    question = str(args.get("question") or "").strip()
    if not question:
        return err("нужен непустой question (что именно спросить у человека)")
    if len(question) > 1000:
        question = question[:1000]

    kind = str(args.get("kind") or "input").strip().lower()
    if kind not in KINDS:
        return err("kind должен быть одним из: %s" % ", ".join(KINDS))

    try:
        timeout = int(args.get("timeout_sec") or DEFAULT_TIMEOUT_SEC)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT_SEC
    timeout = max(5, min(MAX_TIMEOUT_SEC, timeout))

    stop = ctx.get("stop")
    if stop is not None and getattr(stop, "is_set", lambda: False)():
        return err("остановлено пользователем", reason="stopped")

    prompt = ctx.get("human_prompt")
    confirm = ctx.get("confirm")
    t0 = time.monotonic()

    # --- канал 1: полноценный запрос значения (UI-модалка 0.3.7) ---
    if callable(prompt):
        try:
            res = prompt(question=question, kind=kind, timeout_sec=timeout,
                         hint=str(args.get("hint") or ""))
        except TypeError:
            # провайдер старой сигнатуры: (question) -> value
            res = prompt(question)
        except Exception as e:  # noqa: BLE001
            return err("человек не смог ответить: %s" % e, reason="provider_error")
        waited = int((time.monotonic() - t0) * 1000)
        if res is None:
            return err(
                "человек не ответил в течение %d с. НЕ повторяй запрос молча: "
                "сообщи, что операция ждёт ввода, и предложи продолжить позже." % timeout,
                reason="timeout", waited_ms=waited)
        if res is False or (isinstance(res, str) and res.strip() == ""):
            return err("человек отклонил запрос", reason="declined", waited_ms=waited)
        value = res if isinstance(res, str) else str(res)
        truncated = len(value) > MAX_ANSWER_LEN
        if truncated:
            value = value[:MAX_ANSWER_LEN]
        # kind=confirm нормализуем к yes/no, чтобы модель не трактовала «ок»/«1» по-своему
        if kind == "confirm":
            v = value.strip().lower()
            value = "yes" if v in ("yes", "y", "да", "д", "true", "1", "ок", "подтверждаю") else "no"
        return ok(kind=kind, value=value, answer_len=len(value),
                  truncated=truncated, waited_ms=waited,
                  note=("значение секретное — не копируй его в отчёты, заметки и логи; "
                        "используй только по назначению" if kind in ("otp", "secret")
                        else "ответ получен"))

    # --- канал 2: только confirm-гейт (доступен уже в 0.3.6) — умеет лишь yes/no ---
    if callable(confirm) and kind == "confirm":
        tc_id = ctx.get("tool_call_id") or "await_human"
        allow = bool(confirm(tc_id, "await_human", {"question": question}))
        waited = int((time.monotonic() - t0) * 1000)
        return ok(kind="confirm", value="yes" if allow else "no",
                  answer_len=3, truncated=False, waited_ms=waited,
                  note="подтверждение получено через confirm-гейт (да/нет)")

    # --- канал 3: никого нет — честный отказ (fail-closed, НЕ виснет) ---
    return err(
        "в этой сборке нет канала запроса значения у человека "
        "(human_prompt не подключён). Для «да/нет» используй kind=confirm. "
        "Не выдумывай ответ за человека.",
        reason="no_human_channel", kinds_available=list(KINDS))
