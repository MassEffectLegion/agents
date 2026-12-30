# -*- coding: utf-8 -*-
"""apply_p5_v0917.py — P5 (БАГ, КРИТИЧНО): лимиты работают при limits_enabled=false.

Файл: hive_agent/agent_loop.py
Якоря (проверены file_read_chunked по 5ed01204_0916_1006_work, 1017 стр.):
  1) `_LIVE_LOOPS = weakref.WeakSet()`  (стр. ~84) — место для константы
     _UNLIMITED_STEPS = 500 с комментарием-ссылкой на валидатор config.py.
  2) `        for step in range(1, self.cfg.max_steps + 1):`  (стр. 864)
     + следующая строка `self._emit("thinking", text=f"шаг {step}/{self.cfg.max_steps}: ...")`
  3) `        self.store.set_session_status(session_id, "done", stop_reason="max_steps",`
     `                                      steps_used=self.cfg.max_steps,`  (стр. 1015-1017)

ROOT-CAUSE: range(1, self.cfg.max_steps + 1) — всегда 20 (дефолт
AgentConfig.max_steps=20, hive_agent/config.py:46) даже при limits_enabled=false.
LIVE-доказательство: сессия f2623bb1, steps_used=20, stop_reason='max_steps'.

FIX: при выключенных лимитах действует только предохранитель _UNLIMITED_STEPS
(не «лимит из настроек»). s4-бюджет и usage-таблица НЕ трогаются.

РАСХОЖДЕНИЕ С ТЗ: ТЗ ссылается на «верх валидатора config.py:797 = 500», но
локальный hive_agent/config.py = 305 стр. и валидатора с потолком НЕ содержит
(from_dict: c.max_steps = int(agent.get("max_steps", 20))). Поэтому константа
определена в agent_loop.py; alfa подтвердит якорь по 1.88-версии.

Семантика fail-closed: каждый anchor должен встречаться РОВНО 1 раз, иначе
sys.exit(2) БЕЗ записи. Запись .tmp -> os.replace.

Запуск: python v05_dev/apply_p5_v0917.py [path\\to\\repo_root]
"""
import io
import os
import sys

REPO = os.path.abspath(sys.argv[1] if len(sys.argv) > 1
                       else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TARGET = os.path.join(REPO, "hive_agent", "agent_loop.py")

# --- якорь 1: константа предохранителя -------------------------------------
A1 = "_LIVE_LOOPS = weakref.WeakSet()\n"
R1 = (
    "_LIVE_LOOPS = weakref.WeakSet()\n"
    "\n"
    "# 0.9.17 P5: предохранитель цикла при limits_enabled=false.\n"
    "# ТЗ ссылается на «верх валидатора config.py:797 = 500», но в локальном\n"
    "# hive_agent/config.py (305 стр.) валидатора с потолком нет\n"
    "# (from_dict: c.max_steps = int(agent.get(\"max_steps\", 20))).\n"
    "# Поэтому константа живёт здесь; при появлении валидатора в config.py —\n"
    "# брать значение оттуда. Это НЕ «лимит из настроек», а предохранитель.\n"
    "_UNLIMITED_STEPS = 500\n"
)

# --- якорь 2: цикл шагов ---------------------------------------------------
A2 = (
    "        for step in range(1, self.cfg.max_steps + 1):\n"
    "            self._check_stop()\n"
    "            self._emit(\"thinking\", text=f\"шаг {step}/{self.cfg.max_steps}: запрос к модели\")\n"
)
R2 = (
    "        # 0.9.17 P5 (БАГ, критично): лимиты работали при limits_enabled=false.\n"
    "        # ROOT-CAUSE: range(1, self.cfg.max_steps + 1) — всегда 20 (дефолт\n"
    "        # AgentConfig.max_steps=20, config.py:46) даже когда лимиты выключены\n"
    "        # (LIVE: сессия f2623bb1, steps_used=20, stop_reason='max_steps').\n"
    "        # FIX: при выключенных лимитах действует только предохранитель\n"
    "        # _UNLIMITED_STEPS (не «лимит из настроек»). s4-бюджет и usage не тронуты.\n"
    "        eff_max_steps = (self.cfg.max_steps\n"
    "                         if getattr(self.cfg, \"limits_enabled\", False)\n"
    "                         else _UNLIMITED_STEPS)\n"
    "        for step in range(1, eff_max_steps + 1):\n"
    "            self._check_stop()\n"
    "            self._emit(\"thinking\", text=f\"шаг {step}/{eff_max_steps}: запрос к модели\")\n"
)

# --- якорь 3: stop_reason='max_steps' + sessions.max_steps -----------------
A3 = (
    "        self.store.set_session_status(session_id, \"done\", stop_reason=\"max_steps\",\n"
    "                                      steps_used=self.cfg.max_steps,\n"
    "                                      duration_ms=int((time.monotonic() - self._t_start) * 1000))\n"
    "        self._emit(\"done\", final_text=\"[лимит шагов исчерпан]\",\n"
    "                   steps=self.cfg.max_steps, usage_total=self.usage_total.as_dict())\n"
)
R3 = (
    "        self.store.set_session_status(session_id, \"done\", stop_reason=\"max_steps\",\n"
    "                                      steps_used=eff_max_steps,\n"
    "                                      duration_ms=int((time.monotonic() - self._t_start) * 1000))\n"
    "        self._emit(\"done\", final_text=\"[лимит шагов исчерпан]\",\n"
    "                   steps=eff_max_steps, usage_total=self.usage_total.as_dict())\n"
)

HUNKS = [
    ("agent_loop.py: _LIVE_LOOPS -> +_UNLIMITED_STEPS", A1, R1),
    ("agent_loop.py:864 range(max_steps) -> eff_max_steps", A2, R2),
    ("agent_loop.py:1015 stop_reason=max_steps -> eff_max_steps", A3, R3),
]


def main():
    if not os.path.isfile(TARGET):
        print("FAIL: target not found: %s" % TARGET)
        sys.exit(2)
    with io.open(TARGET, "r", encoding="utf-8") as f:
        src = f.read()

    # fail-closed: сначала проверяем ВСЕ якоря, потом пишем
    for label, anchor, _rep in HUNKS:
        n = src.count(anchor)
        if n != 1:
            print("FAIL: anchor count=%d (need 1) for %s" % (n, label))
            print("      anchor head: %r" % anchor[:90])
            sys.exit(2)

    out = src
    for label, anchor, rep in HUNKS:
        out = out.replace(anchor, rep, 1)
        print("  hunk applied: %s" % label)

    tmp = TARGET + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        f.write(out)
    os.replace(tmp, TARGET)
    print("OK %s %d hunk(s) applied" % (os.path.basename(TARGET), len(HUNKS)))


if __name__ == "__main__":
    main()
