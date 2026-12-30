# -*- coding: utf-8 -*-
r"""apply_ui_c3_p9b_v0917.py — HIVE 0.9.17, ЦИКЛ-3, P9b-полировка: показ ответа человека.

Проблема: renderTaskQuestions() (ui/agent.js, ~стр. 1462) рисует ЛЮБОЙ элемент
списка вопросов как «открытый»: поле ввода + кнопка «Ответить». Если человек уже
ответил (status='answered', answered_at, human_response), карточка всё равно
предлагает ответить заново — ответ человека не виден.

Что делает (только ui/agent.js):
  - если у элемента есть status='answered' ИЛИ answered_at ИЛИ human_response —
    вместо поля ввода рисуется блок «ответ человека · <answered_at>» с текстом ответа;
  - кнопка «Ответить» вешается только если она реально есть (guard);
  - kind показывается человеческим ярлыком: question→вопрос, info→отчёт,
    confirm_close→подтверждение закрытия, permission→разрешение.

ВАЖНО (сверено с v05_dev/schema_v2.sql:64-75, RISK-1 координатора):
  status CHECK IN ('wait','new','answered','done','canceled') — значения 'replied' НЕТ;
  kind   CHECK IN ('question','confirm_close','permission','info') — значения 'report' НЕТ.
  Поэтому UI ориентируется на 'answered' + answered_at, а отчёт агента приходит
  как kind='info' (маппинг 'report'->'info' делает бэкенд, report_tools.py).

EOL: файл читается в bytes, EOL определяется по первым 4096 байтам (b'\r\n'),
текст нормализуется в LF для сверки якоря и возвращается к исходному EOL при записи
(эталон — v05_dev/apply_crlf_batch_v0917.py). Корректно и для CRLF, и для LF.

Формат: fail-closed anchor-patch — якорь проверяется ДО записи; count!=1 -> sys.exit(2)
и НИЧЕГО не пишется; запись .tmp -> os.replace; печать «OK <file> <n> hunk(s) applied».

Запуск: python apply_ui_c3_p9b_v0917.py [ROOT]   (ROOT по умолчанию = родитель v05_dev)
"""
from __future__ import annotations

import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = os.path.dirname(HERE)

# --------------------------------------------------------------------------- #
# agent.js — renderTaskQuestions: показ answered/answered_at/human_response
# --------------------------------------------------------------------------- #
JS_ANCHOR = r"""      row.innerHTML = "<strong>задача #" + esc(it.task_id == null ? "-" : it.task_id) +
        "</strong><span class=\"pending-meta\">" + esc(it.kind || "question") +
        " · " + esc(it.created_at || "") + "</span>" +
        '<div class="tk-q-text">' + esc(it.quest || "") + "</div>" +
        '<input type="text" class="tk-ans" placeholder="Ваш ответ">' +
        ' <button class="btn-primary tk-answer" type="button">Ответить</button>';
      row.querySelector(".tk-answer").addEventListener("click", async () => {
"""

JS_REPL = r"""      // 0.9.17 P9b: показываем ответ человека. Схема (schema_v2.sql:64-75):
      // status='answered' + answered_at (значения 'replied' НЕТ), kind='info' —
      // отчёт агента (маппинг 'report'->'info' делает бэкенд, report_tools.py).
      const _kindLbl = { question: "вопрос", info: "отчёт",
        confirm_close: "подтверждение закрытия", permission: "разрешение" };
      const _ans = it.human_response || it.answer || "";
      const _at = it.answered_at || "";
      const _done = (it.status === "answered") || !!_at || !!_ans;
      row.innerHTML = "<strong>задача #" + esc(it.task_id == null ? "-" : it.task_id) +
        "</strong><span class=\"pending-meta\">" + esc(_kindLbl[it.kind] || it.kind || "question") +
        " · " + esc(it.created_at || "") + "</span>" +
        '<div class="tk-q-text">' + esc(it.quest || "") + "</div>" +
        (_done
          ? '<div class="tk-q-answered"><span class="pending-meta">ответ человека' +
            (_at ? " · " + esc(_at) : "") + "</span>" +
            '<div class="tk-q-text">' + esc(_ans || "(пусто)") + "</div></div>"
          : '<input type="text" class="tk-ans" placeholder="Ваш ответ">' +
            ' <button class="btn-primary tk-answer" type="button">Ответить</button>');
      const _ansBtn = row.querySelector(".tk-answer");
      if (_ansBtn) _ansBtn.addEventListener("click", async () => {
"""

HUNKS = [
    (os.path.join("ui", "agent.js"), JS_ANCHOR, JS_REPL),
]


def _die(code, msg):
    sys.stderr.write("FAIL: %s\n" % msg)
    sys.exit(code)


def _read_text(path):
    """(text_lf, eol) — читаем bytes, определяем EOL, нормализуем в LF."""
    with open(path, "rb") as f:
        raw = f.read()
    eol = "\r\n" if b"\r\n" in raw[:4096] else "\n"
    text = raw.decode("utf-8")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text, eol


def _write_text(path, text, eol):
    if eol != "\n":
        text = text.replace("\n", eol)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(text.encode("utf-8"))
    os.replace(tmp, path)


def main():
    root = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_ROOT
    if not os.path.isdir(root):
        _die(2, "ROOT не найден: %s" % root)

    # --- 1. ПРОВЕРКА ЯКОРЕЙ ДО ЗАПИСИ (fail-closed) ------------------------ #
    texts = {}
    eols = {}
    counts = {}
    for rel, anchor, repl in HUNKS:
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            _die(2, "файл не найден: %s" % path)
        if rel not in texts:
            texts[rel], eols[rel] = _read_text(path)
            counts[rel] = 0
        n = texts[rel].count(anchor)
        if n != 1:
            _die(2, "anchor в %s встречается %d раз (нужно ровно 1): %r"
                 % (rel, n, anchor[:140]))
        texts[rel] = texts[rel].replace(anchor, repl, 1)
        counts[rel] += 1

    # --- 2. ЗАПИСЬ (tmp -> os.replace, EOL возвращается) ------------------- #
    for rel, new in texts.items():
        path = os.path.join(root, rel)
        _write_text(path, new, eols[rel])
        print("OK %s %d hunk(s) applied (EOL=%s)"
              % (rel, counts[rel], "CRLF" if eols[rel] == "\r\n" else "LF"))

    # --- 3. КОНТРОЛЬ ------------------------------------------------------- #
    js = texts.get(os.path.join("ui", "agent.js"), "")
    for needle in ("answered_at", "human_response", "tk-q-answered", "_ansBtn"):
        if needle not in js:
            _die(3, "в ui/agent.js нет %s" % needle)
    # rest#20 senior-fix: ищем ИСПОЛЬЗОВАНИЕ 'replied' как значения status (regex),
    # а не подстроку — подстрока ложно срабатывала на собственный комментарий
    # «значения 'replied' НЕТ» (патч применился корректно, это ложный FAIL).
    if re.search(r"""status\s*[!=]==?\s*["\']replied["\']""", js):
        _die(3, "в ui/agent.js status сравнивается с 'replied' — такого значения в схеме НЕТ")
    if "НАТО" in js:
        _die(3, "в ui/agent.js вернулось слово «НАТО» (P4 запрещает)")
    print("OK P9b applied: %d hunk(s)" % len(HUNKS))


if __name__ == "__main__":
    main()
