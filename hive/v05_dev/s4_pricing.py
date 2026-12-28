# -*- coding: utf-8 -*-
"""s4_pricing.py — hive v0.5.0 (задача 199251a8, шаг S4_tools_parity, bravo c279/c280).

П.1 GAP-карты (b2463f55, 199251a8_s4gap_final.md): Тарифы.
  - таблица models_price (новая, в v2; в v1 её НЕТ — grep по стейджу = 0);
  - сид моделей aihive (цены ₽/млн токенов, прайс Token Factory 25.11.2026, RAG
    alfa rest128 / beegate usage_hourly: 1 условная единица = 100 RUB, кэш по
    сниженной ставке);
  - cost_rub_for_usage(usage) — формула:
        cost_rub = (in - cached) * in_r  +  cached * cached_r  +  out * out_r
    где *_r = цена ₽/млн * 1e-6 (₽ за токен). Формула совпадает с beegate-биллингом.
  - ensure_schema() идемпотентен (IF NOT EXISTS / ON CONFLICT DO NOTHING) —
    может выполняться на каждом старте Store (в паре с
    s4_usage_task_migration.apply_s4).

Портативность: stdlib-only (sqlite3), без внешних зависимостей. НЕ печатает секреты.
"""
from __future__ import annotations

import sqlite3
from typing import Optional

SCHEMA_S4 = 3  # версия-маркер расширения S4 (schema_meta.s4_schema_version)

DDL_MODELS_PRICE = """
CREATE TABLE IF NOT EXISTS models_price (
    model          TEXT PRIMARY KEY,
    in_rub_per_1m  REAL NOT NULL,
    out_rub_per_1m REAL NOT NULL,
    cached_rub_per_1m REAL,
    currency       TEXT NOT NULL DEFAULT 'RUB',
    source         TEXT,
    updated_at     TEXT
);
"""

# Прайс aihive (Token Factory, 25.11.2026), ₽/млн токенов: (вход, кэш, выход).
# qwen-тарифы — факт (RAG alfa rest128, карта beegate billing).
# deepseek/glm — ОРИЕНТИР (маркер в source), скорректировать через UI/таблицу.
DEFAULT_PRICES = [
    # (model, in, cached, out, source)
    ("qwen3.8-27b", 45.0, 4.5, 180.0, "Token Factory 25.11.2026 (RAG alfa rest128)"),
    ("qwen3.8-flash", 125.0, 13.5, 385.0, "Token Factory 25.11.2026 (RAG alfa rest128)"),
    ("glm-5.3-flash", 160.0, 32.0, 530.0, "Token Factory 25.11.2026 (RAG alfa rest128)"),
    ("deepseek-v4-flash-df", 2.0, 0.2, 8.0, "ОРИЕНТИР — скорректировать"),
    ("deepseek-v4.1-flash-df", 2.0, 0.2, 8.0, "ОРИЕНТИР — скорректировать"),
    ("deepseek-v4-pro", 4.0, 0.4, 16.0, "ОРИЕНТИР — скорректировать"),
    ("glm-5.3-df", 4.0, 0.4, 16.0, "ОРИЕНТИР — скорректировать"),
]

_UPSERT_PRICE = (
    "INSERT INTO models_price(model, in_rub_per_1m, out_rub_per_1m, cached_rub_per_1m,"
    " currency, source, updated_at) VALUES (?,?,?,?,?,?,?)"
    " ON CONFLICT(model) DO NOTHING"
)


def now_iso() -> str:
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())


def ensure_schema(con: sqlite3.Connection,
                  prices: Optional[list] = None,
                  set_meta: bool = True) -> dict:
    """Идемпотентное применение расширения S4-цены.

    prices=None -> сид DEFAULT_PRICES только для моделей, которых НЕТ в таблице
    (ON CONFLICT DO NOTHING): пользовательские правки цен переживают перезапуски.
    set_meta: записать schema_meta.s4_schema_version.
    """
    con.execute(DDL_MODELS_PRICE)
    seeded = 0
    for m, i, c, o, src in (prices if prices is not None else DEFAULT_PRICES):
        r = con.execute(_UPSERT_PRICE, (m, i, o, c, "RUB", src, now_iso()))
        seeded += int((r.rowcount or 0) > 0)
    if set_meta:
        try:
            con.execute(
                "INSERT INTO schema_meta(key, value) VALUES('s4_schema_version', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_S4),))
        except sqlite3.Error:
            pass  # schema_meta нет (не hive-БД) — цены живут сами по себе
    con.commit()
    return {"ok": True, "seeded": seeded}


def load_prices(con: sqlite3.Connection) -> dict:
    """{model: (in_r, cached_r, out_r)} — ₽/млн (сырьё, без 1e-6)."""
    rows = con.execute(
        "SELECT model, in_rub_per_1m, out_rub_per_1m, cached_rub_per_1m"
        " FROM models_price").fetchall()
    out = {}
    for r in rows:
        model, in_m, out_m, cached_m = r[0], float(r[1]), float(r[2]), r[3]
        cached_m = float(cached_m) if cached_m is not None else in_m
        out[model] = (in_m, cached_m, out_m)
    return out


def price_for(con: sqlite3.Connection, model: str) -> Optional[tuple]:
    """(in_r, cached_r, out_r) — ₽ ЗА ТОКЕН (цена/млн * 1e-6). None если модели нет."""
    prices = load_prices(con)
    p = prices.get(model)
    if p is None:
        # регистронезависимый запасной вариант (имена моделей из API)
        p = prices.get((model or "").lower())
        if p is None:
            for name in prices:
                if name.lower() == (model or "").lower():
                    p = prices[name]
                    break
    if p is None:
        return None
    return (p[0] * 1e-6, p[1] * 1e-6, p[2] * 1e-6)


def cost_rub_for_usage(usage: dict, price: Optional[tuple]) -> float:
    """Стоимость usage-записи в рублях. price=None -> 0.0 (бюджет не считает).

    Округления НЕТ (точные float; округление делает накопитель, не прайс —
    иначе 4-значный round срезал бы малые шаги и ломал точность).
    usage: dict API OpenAI-формата (prompt_tokens, completion_tokens,
    prompt_tokens_details.cached_tokens / completion_tokens_details...).
    """
    if not price:
        return 0.0
    in_r, cached_r, out_r = price
    prompt = int(usage.get("prompt_tokens", 0) or 0)
    completion = int(usage.get("completion_tokens", 0) or 0)
    d = usage.get("completion_tokens_details") or usage.get("details") or {}
    pd = usage.get("prompt_tokens_details") or {}
    cached = int(pd.get("cached_tokens", 0) or d.get("cached_tokens", 0) or 0)
    cached = min(cached, prompt)  # кэш не может превышать вход
    fresh_in = max(prompt - cached, 0)
    return fresh_in * in_r + cached * cached_r + completion * out_r


def record_step_cost(con: sqlite3.Connection, usage_id: int,
                     usage: dict, model: str) -> float:
    """П.1+П.2: посчитать cost_rub шага и дописать его в usage (колонка cost_rub,
    добавляется s4_usage_task_migration.apply_s4). Возвращает cost_rub (0.0 если
    цены нет / колонки ещё нет)."""
    price = price_for(con, model)
    rub = cost_rub_for_usage(usage or {}, price)
    if rub > 0 and usage_id:
        try:
            con.execute("UPDATE usage SET cost_rub=? WHERE id=?", (rub, usage_id))
            con.commit()
        except sqlite3.OperationalError:
            pass  # колонки cost_rub нет (apply_s4 не запускался) — не фатально
    return rub


if __name__ == "__main__":
    # selftest: временная БД, сид, формула.
    import tempfile, os
    db = os.path.join(tempfile.mkdtemp(), "s4test.db")
    con = sqlite3.connect(db)
    res = ensure_schema(con)
    p = price_for(con, "qwen3.8-27b")
    c = cost_rub_for_usage({"prompt_tokens": 1000, "completion_tokens": 100,
                            "prompt_tokens_details": {"cached_tokens": 100}}, p)
    assert res["ok"] and res["seeded"] == 7, res
    assert abs(c - (900 * 45.0 + 100 * 4.5 + 100 * 180.0) / 1e6) < 1e-12, c
    assert cost_rub_for_usage({"prompt_tokens": 5}, None) == 0.0
    con.close()
    os.unlink(db)
    print("s4_pricing selftest OK: cost example =", c, "RUB")
