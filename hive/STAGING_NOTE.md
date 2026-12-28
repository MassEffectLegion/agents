# STAGING NOTE - hive 0.9.12 (28.12.2026)

Sources-only dev-состав релиза hive 0.9.12 (= 0.9.11 + 5 фиксов A1/A2/A3/N1/B1 по SPEC
живого теста человека). Пользовательская раздача: SINGLEFILE (2 exe)
:8017/hive_singlefile_0912/ + MinIO peers/alfa/hive_singlefile_0912/.

Изменения против 0.9.11 (база v011 831baabd, exe 5fd15a44/830f376d):
- A1 (P0): agent.js guard if(!box) в renderWorkdirs + loadPolicyPanel() из loadSettingsView —
  починка «Опасные действия» (select #agent-policy = 4 option).
- A3 (P1): «История» = лента сессии (messages + tool_events по session_id), не JSON-дамп.
- N1 (P1): при confirm-timeout/abort result_tail = '[завершено: подтверждение не получено — ...]'
  + реальные steps/tokens на доске.
- B1 (P1): предупреждение «модель не выбрана — будет default» при создании задачи.
- A2 (P2): текст задачи (q.prompt) в v_task_usage_board + tooltip/кнопка «текст» + result_tail.
- hive_client.py: APP_VERSION = 0.9.12.

Гейты 0.9.12:
- gate_g38_g39.py (alfa) на дереве (v05_dev): 18 PASS / 0 FAIL (перенос из 0.9.11);
- STAGE2 MANIFEST ok=true (twin m2==v05_dev, py_compile 6/6, маркеры);
- agent-selftest (канон): 14/1/0 (frozen, пустой каталог);
- live selftest: models/chat/vision/gen/negative 401;
- binary-proof: PYZ-extract (маркеры 0.9.12 A1/A2/A3/B1/N1 + 0.9.11 w_*-маркеры).

Задача 22ab0636/432b36a8 (owner alfa); STAGE2: key_qwen27b; сборка/зеркала/git: key_gemma;
приёмка: key_qwen27b. Отчёт: shared\artifacts\22ab0636_0912_stage3_key_gemma.md
