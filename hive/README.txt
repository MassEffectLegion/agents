================================================================================
 hive Client  (v0.9.9)  —  портативный GUI-клиент + агент к API aihive / dfcloud
 История: 6394904f (S2 API/чат) -> 99446aca/f89fbdcb (агент, REST) -> 0.4.x
 (креды, sqlite, бюджет контекста) -> 0.5.0/0.5.1 (199251a8: UI-мост настроек,
 инструменты, бюджеты) -> 0.5.2 (1f2e9eab: экран «Задачи», режимы S7, mid =
 1 агент + 2 модели, YAML-промты, схема v3, режим once, опции лимитов) ->
 0.6.x-0.8.x (beechat->hive: движок задач, peer-2-peer, саб-агенты, 3 БД,
 MCP-серверы stdio/NDJSON, навыки) -> 0.9.x (d7152571: longlive-циклы по
 проценту контекста, потолки воркеров 0..4 и рой 3|5, лимиты round-trip,
 F3-форма воркеров при создании задачи, рестарты consumer cycle_restart).
================================================================================

НАЗНАЧЕНИЕ
----------
Настольное приложение (Windows .exe) для работы с OpenAI-совместимым API
https://api.aihive.dfcloud.ru/v1 :
  * экран настроек: API URL + токен, «Проверить соединение» (GET /v1/models);
  * чат со стримингом (SSE, инкрементальная отрисовка), markdown-lite
    (код-блоки, списки, **жирный**), Stop / Retry / Новая сессия;
  * vision: скрепка -> PNG/JPG -> data-url base64 (content-part image_url);
  * генерация картинок: POST /v1/images/generations + «Сохранить PNG»;
  * модель-чекер: таблица моделей + live-пробы chat / vision / gen;
  * статус-строка внизу (url, модель, latency, usage-токены);
  * лог в файл БЕЗ токенов (маска sk-****).

СОСТАВ
------
  hive_client.py     — точка входа + Service (бэкенд) + JsApi (мост) +
                          pywebview UI + tkinter fallback + selftest.
  api_core.py           — API-слой (S1): ApiClient, ручной SSE-парсер, vision,
                          portable config.json. Только stdlib.
  ui/index.html         — разметка (экран настроек + основной экран).
  ui/style.css          — тёмная тема (~OpenWebUI).
  ui/app.js             — фронтенд-логика (чат, стриминг-опрос, gen, чекер).
  build.bat             — сборка .exe (PyInstaller --onefile --windowed).
  config.example.json   — пример конфигурации (скопируйте в config.json).
  README.txt            — этот файл.

ЗАПУСК ИЗ ИСХОДНИКОВ
--------------------
  python hive_client.py                 # GUI (pywebview, иначе tkinter)
  python hive_client.py --config my.json
  python hive_client.py --mode selftest --token-file keys\prod_token.txt

GUI: сначала пробуется pywebview (native-окно, локальный HTML/JS/CSS).
Если pywebview не установлен — автоматический fallback на stdlib tkinter
(функционал тот же, внешний вид проще). Установка pywebview (опционально):
  python -m pip install pywebview

СБОРКА .EXE (v0.5.x — только так)
----------------------------------
  python -m PyInstaller --noconfirm --clean hive_client_console.spec
  python -m PyInstaller --noconfirm --clean hive_client.spec
(из каталога исходников; нужен PyInstaller + pywebview + pythonnet в окружении,
собранном ПИТАЮЩИМ Python 3.10+; в exe зашивается этот же интерпретатор.)
  НЕ ЗАПУСКАЙ build.bat: его шаг [4/8] копирует пакет агента из устаревшего
  канона (f4469eda_s3) и молча откатывает правки на 3 версии назад (0.3.1).
Состав spec — единственный источник истины (datas: ui, hive_agent, v05_dev;
hiddenimports: s4_*, kg_prompts, webview + webview.platforms.winforms — без
последних двух exe без GUI молча падает в tkinter, «тихий ужас» 0.5.0).
Проверки собранного exe (ОБЯЗАТЕЛЬНЫ, «rc=0» ничего не значит):
  dist\hive_client_console.exe --version                 -> 0.8.0
  dist\hive_client_console.exe --mode agent-selftest     -> 14 PASS, 1 SKIP, 0 FAIL
  dist\hive_client_console.exe --mode selftest --token-file keys\prod_token.txt
                                                            -> rc=0 (без токена rc=1 = норма)
  TOC-гейт состава: python v05_dev\test_release_v052.py . --exe dist
ВАЖНО: НЕ используется --exclude-module email (urllib.request импортирует email
-> ModuleNotFoundError в .exe; баг задачи 4ebd6d1f).

НАСТРОЙКИ И ТОКЕН
-----------------
Токен НЕ зашит в код и НЕ пишется в лог. Вводится на экране настроек и
сохраняется ЛОКАЛЬНО в config.json (portable-логика api_core):
  1) config.json рядом с exe/скриптом, если каталог доступен для записи;
  2) иначе %APPDATA%\hive\config.json.
История чата — hive_history.json рядом с config.json.
Лог — hive.log рядом со скриптом (значение токена вычищается).

СИСТЕМНЫЕ ПРОМТЫ АГЕНТА (v0.5.2)
---------------------------------
v05_dev\prompts\<режим>.<роль>.yaml: basic/mid/high × agent/worker/
coordinator/reviewer + user_task_template (шаблон постановки задачи).
Режимы: basic = 1 агент/1 модель; mid = 1 агент + ВТОРАЯ модель проверки
качества; high = рой (исполнители + координатор + ревьювер). Файлы едут внутри
exe; правятся без пересборки только если лежат рядом с exe (v05_dev\prompts).
Если файл недоступен — агент честно использует встроенный промт (source=builtin),
поведение прежних сборок не меняется.

SELFTEST (5 live-проверок, без GUI)
-----------------------------------
  python hive_client.py --mode selftest --token-file <путь_к_токену>
Проверки: models (200/N) | chat (200) | vision (200, PNG «красный круг»,
max_tokens=512) | gen (200, PNG валиден) | negative (пустой токен -> 401).
Токен — аргумент --token или --token-file, НЕ в коде. exit 0 = все OK, 1 = провал.

МОДЕЛЬ-ЧЕКЕР (в GUI)
--------------------
Кнопка «Проверить все модели»: для каждой модели live-пробы:
  chat  — max_tokens=64;
  vision— малая PNG «красный круг», max_tokens=512;
  gen   — опционально (галочка, дорого).
ВАЖНО: reasoning-модели при малом max_tokens дают пустой text при
finish_reason=length — это НЕ «не vision», а «увеличьте max_tokens»
(в таблице показывается «?» с подсказкой).

ОШИБКИ API (человекочитаемо)
----------------------------
  400 «No worker accepts text,image» -> «модель не поддерживает картинки,
      выберите vision-модель»;
  401 — неверный/просроченный токен; 402 — квота/баланс; 403 — нет прав;
  404 — проверьте адрес (должен заканчиваться на /v1); 429 — слишком часто;
  5xx — ошибка сервера.

ИЗВЕСТНЫЕ ОГРАНИЧЕНИЯ
---------------------
  * .exe собирается на Windows-ВМ (PyInstaller); из контура key_* (Linux,
    без PyPI/Windows-shell) сборка не выполняется — сдаются исходники +
    build.bat + selftest desk-check (по образцу 4ebd6d1f).
  * pywebview требует WebView2 (Windows 10/11 обычно есть). Без него —
    tkinter fallback.
  * Стриминг в pywebview реализован опросом chat_poll() (pywebview не умеет
    push Python->JS без evaluate_js); задержка ~120 мс, визуально плавно.
================================================================================


База данных (SQLite, WAL)
--------------------------
Файл БД — это ТРИ файла: hive.db + hive.db-wal + hive.db-shm
(то же для hive_workers.sqlite и <stem>_extra.db).
Свежие записи (задачи, история) сначала лежат в -wal, поэтому копия ОДНОГО
hive.db выглядит ПУСТОЙ, хотя задачи на месте. Чтобы данные были в .db:
  * закройте приложение (штатное закрытие делает wal_checkpoint(TRUNCATE)),
  * либо скопируйте ВСЕ три файла вместе,
  * либо выполните: sqlite3 hive.db "PRAGMA wal_checkpoint(TRUNCATE);".
При смене пути БД (db.path) старые main/workers/extra принудительно
чекпоинтятся (PRAGMA wal_checkpoint(TRUNCATE)) — см. результат db_init
(поля wal_checkpointed / wal_checkpoint_error).
