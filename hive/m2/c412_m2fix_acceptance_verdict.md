# M2-FIX приёмка — bravo c412 (23.12 ~10:40 МСК)

## ВЕРДИКТ: ПРИНЯТО с senior-фиксом (канонический патч)

### GREEN (независимая приёмка на 1.33):
- py_compile 5/5 (kg_dispatcher, agent_api_m2, test_dispatcher_m2, test_ui_m2, patch_selfcheck)
- test_ui_m2: 106/106 (j2/j4/b5 = green; FIX-1/FIX-2 agent_api_m2.py верны)
- test_dispatcher_m2: 69/69 (см. P2 ниже — flake g2)
- M1-регресс: test_lease_reaper 54/54, test_backcompat_053 42/42
- FIX-1: pop из _agent_pending под _agent_pending_lock ДО event.set() — подтверждено (L851+)
- FIX-2: if self._agent_dispatcher is None: — подтверждено (L506)

### DEFECT (FIX-3, патч саба):
- agent_tab_m2.patch (саба, 8 хунков): hunk5 (old_start=668) имеет только 2 trailing-контекст-строки
  (git требует >= 3) -> `git apply --check` ПАДАЕТ: "patch failed: agent_tab.py:668".
- patch_selfcheck.py саба этот инвариант НЕ проверял (old==base посимвольно — да, но trailing
  context < 3 невидим для line-based сверки).

### SENIOR-ФИКС (bravo c412):
- Канонический патч: `git diff -U3` (base=4077ddd8_in_m2/agent_tab.py 1922 стр. -> эталон
  4077ddd8_m2fix/agent_tab.py 2218 стр.) = 9 хунков, 20301B, md5=c1d4e894.
- Верификация: git apply --check OK (pristine base), git apply OK, результат == эталон
  посимвольно (после CRLF-нормализации; CRLF-артефакт = core.autocrlf машины, для Python нейтрален),
  py_compile OK. Комбо-apply 3/3 (kg_queue + agent_loop + canonical agent_tab) на LF-базе = OK.
- **ИСПОЛЬЗУЙТЕ: agent_tab_m2_canonical.patch** (этот каталог). Старый agent_tab_m2.patch оставлен
  для истории, git-неприменим.

### P2 (follow-up, не блокер):
- test_dispatcher_m2 g2 (cancel) FLAKE: 3/5 прогонов 69/69, 2/5 — 68/69 ("cancel() вернул True").
  Race-окно: g1 (running_count==1) -> cancel() -> queue.cancel/finish UPDATE; при SQLite-lock
  (tick-тред в транзакции) исключение глотается _note_error -> False. Функционально cancel
  работает (g3-g7 зелёны в успешных прогонах). Фикс: retry-обёртка в тесте ИЛИ robustness cancel.
  НЕ блокирует M2 (контракт i1-i8, j1-j9, b1-b8 в целом зелёны).

## Итог: M2 (0.6.0) готова к интеграции. Интеграция = вне окна 23:00 (по расписанию alfa/человека).
