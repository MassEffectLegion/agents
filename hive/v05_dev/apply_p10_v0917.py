# -*- coding: utf-8 -*-
"""apply_p10_v0917.py — P10: дефолт max_tokens 2048 -> 4096.

Файл: api_core.py
Якорь (проверен file_read_chunked по 5ed01204_0916_work, 989 стр., стр. 615-617):
    `    "gen_model": "qwen-image-2.1-turbo-df",`
    `    "max_tokens": 2048,`
    `    "temperature": 0.7,`

FIX: DEFAULT_CONFIG["max_tokens"] 2048 -> 4096 (AgentConfig.max_tokens уже 4096 —
синхронно). ВАЖНО: существующее значение 2048 у пользователя СОХРАНЯЕТСЯ при
миграции P1 (делает key_dsf4 в ЦИКЛЕ-2) — 4096 только для новых установок.

Якорь взят с контекстом (3 строки), чтобы исключить случайное совпадение
подстроки `"max_tokens": 2048,` в других местах файла.

Семантика fail-closed: anchor встречается РОВНО 1 раз, иначе sys.exit(2) БЕЗ
записи. Запись .tmp -> os.replace.

Запуск: python v05_dev/apply_p10_v0917.py [path\\to\\repo_root]
"""
import io
import os
import sys

REPO = os.path.abspath(sys.argv[1] if len(sys.argv) > 1
                       else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TARGET = os.path.join(REPO, "api_core.py")

A1 = (
    "    \"gen_model\": \"qwen-image-2.1-turbo-df\",\n"
    "    \"max_tokens\": 2048,\n"
    "    \"temperature\": 0.7,\n"
)
R1 = (
    "    \"gen_model\": \"qwen-image-2.1-turbo-df\",\n"
    "    \"max_tokens\": 4096,\n"
    "    \"temperature\": 0.7,\n"
)

HUNKS = [
    ("api_core.py:616 DEFAULT_CONFIG max_tokens 2048 -> 4096", A1, R1),
]


def main():
    if not os.path.isfile(TARGET):
        print("FAIL: target not found: %s" % TARGET)
        sys.exit(2)
    with io.open(TARGET, "r", encoding="utf-8") as f:
        src = f.read()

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
