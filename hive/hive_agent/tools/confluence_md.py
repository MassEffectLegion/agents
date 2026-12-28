# -*- coding: utf-8 -*-
"""confluence_md.py — конвертер Markdown -> Confluence storage (XHTML) и обратно.

ЗАДАЧА 9686f513, P0-3 (req_dorabotka.txt §4.1): без конвертера каждая правка
страницы = «полуручная» сборка XHTML-JSON на каждый шаг.

Ограничения (осознанные, документируем в выводе инструмента):
  * только stdlib (GO 098082b1: новые pip-пакеты на рабочих машинах запрещены);
  * поддержка частого подмножества Markdown: заголовки, абзацы, списки
    (маркированные/нумерованные, один уровень вложенности), код/блок кода,
    цитата, разделитель, жирный/курсив/зачёркнутый, ссылки, картинки,
    таблицы GitHub-стиля, задачи {tip}/{note}/{warning}/{info};
  * ОБРАТНЫЙ ход (storage -> text) — «читаемый текст», а НЕ побайтовый Markdown:
    его задача — дать агенту понять содержимое страницы. Полный original storage
    всегда доступен в поле storage (confluence_get).

Выход всегда валидный XML (экранируем &, <, >), иначе Confluence вернёт
«Invalid data storage format» и правка не применится.
"""
from __future__ import annotations

import html
import re

__all__ = ["md_to_storage", "storage_to_text", "looks_like_storage"]

_BLOCK_LEVEL_OK = ("tip", "note", "warning", "info")

# маркированный маркер: -, *, +
_UL_RE = re.compile(r"^(\s*)([-*+])\s+(.*)$")
_OL_RE = re.compile(r"^(\s*)(\d+)[.)]\s+(.*)$")
_HEAD_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_HR_RE = re.compile(r"^\s*([-*_])\s*(\1\s*){2,}$")
_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_ITAL_RE = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
_STRIKE_RE = re.compile(r"~~([^~]+)~~")

# Единый сканер инлайн-конструкций (порядок веток важен: ** раньше, чем *).
_INLINE_RE = re.compile(
    r"!\[(?P<imgalt>[^\]]*)\]\((?P<imgurl>[^)\s]+)(?:\s+\"[^\"]*\")?\)"
    r"|\[(?P<text>[^\]]+)\]\((?P<url>[^)\s]+)(?:\s+\"[^\"]*\")?\)"
    r"|`(?P<code>[^`\n]+)`"
    r"|\*\*(?P<bold>[^*]+)\*\*"
    r"|(?<!\*)\*(?!\*)(?P<em>[^*\n]+)\*(?!\*)"
    r"|~~(?P<strike>[^~]+)~~"
)


def esc(text: str) -> str:
    """XML-экранирование текста для storage-формата."""
    return html.escape(str(text), quote=False)


def _inline(s: str) -> str:
    """Инлайн-разметка Markdown -> XHTML.

    Экранирование ОДНОКРАТНОЕ: идём по исходному тексту, обычный текст пишем
    esc(...), каждую конструкцию собираем из esc(её частей). (Раньше строка
    экранировалась целиком, а URL — повторно, и «&» в ссылке уезжал как &amp;amp;.)
    """
    out = []
    pos = 0
    for m in _INLINE_RE.finditer(s):
        out.append(esc(s[pos:m.start()]))
        out.append(_render_inline(m))
        pos = m.end()
    out.append(esc(s[pos:]))
    return "".join(out)


def _render_inline(m) -> str:
    g = m.groupdict()
    if g.get("imgurl") is not None:
        # Картинка в Confluence storage — макрос attach (нужна загрузка файла),
        # поэтому честно оставляем заглушку: потерю видно сразу, а не после публикации.
        return "<em>[изображение: %s — загрузите через confluence_attach]</em>" % esc(
            g["imgalt"] or g["imgurl"])
    if g.get("url") is not None:
        return '<a href="%s">%s</a>' % (esc(g["url"]), esc(g["text"]))
    if g.get("code") is not None:
        return "<code>%s</code>" % esc(g["code"])
    if g.get("bold") is not None:
        return "<strong>%s</strong>" % esc(g["bold"])
    if g.get("em") is not None:
        return "<em>%s</em>" % esc(g["em"])
    if g.get("strike") is not None:
        return "<s>%s</s>" % esc(g["strike"])
    return esc(m.group(0))


def _macro(kind: str, body: str) -> str:
    kind = kind if kind in _BLOCK_LEVEL_OK else "info"
    return ('<ac:structured-macro ac:name="%s" ac:schema-version="1">'
            "<ac:parameter ac:name=\"title\"></ac:parameter>"
            "<ac:rich-text-body>%s</ac:rich-text-body></ac:structured-macro>"
            % (kind, body))


def looks_like_storage(text: str) -> bool:
    """Похож ли текст уже на Confluence storage/XHTML (тогда не конвертируем)."""
    if not text:
        return False
    t = text.lstrip()[:400].lower()
    return ("<ac:" in text or "<ri:" in text or t.startswith("<p>") or t.startswith("<h1>")
            or t.startswith("<h2>") or t.startswith("<table") or t.startswith("<ul")
            or t.startswith("<div") or "<html" in t)


def _split_table_row(line: str):
    cells = line.strip().strip("|").split("|")
    return [c.strip() for c in cells]


def _is_table_sep(line: str) -> bool:
    s = line.strip()
    return bool(s) and set(s.replace(" ", "").replace("|", "")) <= set("-:") and "-" in s


def md_to_storage(md: str) -> dict:
    """Markdown -> {'storage': xhtml, 'notes': [...], 'stats': {...}}.

    notes честно перечисляют конструкции, которые конвертированы упрощённо
    (чтобы агент не считал результат побайтово точным).
    """
    notes = []
    text = (md or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    out = []
    i = 0
    n_head = n_list = n_code = n_table = 0
    stats_macro = 0

    def flush_para(buf):
        if buf:
            out.append("<p>%s</p>" % "<br/>".join(buf))
            buf.clear()

    para: list = []
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        # ``` code fence
        if stripped.startswith("```"):
            flush_para(para)
            lang = stripped[3:].strip()
            buf = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            i += 1
            n_code += 1
            out.append('<ac:structured-macro ac:name="code" ac:schema-version="1">'
                       + ('<ac:parameter ac:name="language">%s</ac:parameter>' % esc(lang) if lang else "")
                       + "<ac:plain-text-body><![CDATA[" + "\n".join(buf) + "]]></ac:plain-text-body>"
                       + "</ac:structured-macro>")
            continue

        if not stripped:
            flush_para(para)
            i += 1
            continue

        # заголовок
        m = _HEAD_RE.match(line)
        if m:
            flush_para(para)
            lvl = min(len(m.group(1)), 6)
            out.append("<h%d>%s</h%d>" % (lvl, _inline(m.group(2)), lvl))
            n_head += 1
            i += 1
            continue

        # разделитель
        if _HR_RE.match(line):
            flush_para(para)
            out.append("<hr/>")
            i += 1
            continue

        # таблица GitHub: | a | b | + строка |---|---|
        if stripped.startswith("|") and i + 1 < len(lines) and _is_table_sep(lines[i + 1]):
            flush_para(para)
            header = _split_table_row(lines[i])
            i += 2
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(_split_table_row(lines[i]))
                i += 1
            n_table += 1
            t = ["<table>"]
            t.append("<thead><tr>" + "".join("<th>%s</th>" % _inline(c) for c in header) + "</tr></thead>")
            if rows:
                t.append("<tbody>")
                for r in rows:
                    r = (r + [""] * len(header))[:len(header)]
                    t.append("<tr>" + "".join("<td>%s</td>" % _inline(c) for c in r) + "</tr>")
                t.append("</tbody>")
            t.append("</table>")
            out.append("".join(t))
            continue

        # блоки {tip|note|warning|info} ... }
        low = stripped.lower()
        if low.startswith("{tip") or low.startswith("{note") or low.startswith("{warning") or low.startswith("{info"):
            flush_para(para)
            kind = low.strip("{ ").rstrip(" }").split()[0].split(":")[0]
            one_line = stripped
            if one_line.rstrip().endswith("}"):
                # {note: текст} / {note текст} -> текст
                inner = one_line[one_line.index("{") + 1:]
                inner = re.sub(r"^" + re.escape(kind), "", inner, count=1)
                inner = inner.lstrip(":").rstrip()
                if inner.endswith("}"):
                    inner = inner[:-1]
                out.append(_macro(kind, _inline(inner.strip())))
                stats_macro += 1
                i += 1
                continue
            buf = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("}"):
                buf.append(lines[i])
                i += 1
            i += 1
            out.append(_macro(kind, md_to_storage("\n".join(buf))["storage"]))
            stats_macro += 1
            continue

        # цитата
        if stripped.startswith(">"):
            flush_para(para)
            buf = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                buf.append(lines[i].strip().lstrip(">").strip())
                i += 1
            out.append("<blockquote><p>%s</p></blockquote>" % "<br/>".join(_inline(x) for x in buf))
            continue

        # списки
        if _UL_RE.match(line) or _OL_RE.match(line):
            flush_para(para)
            ordered = bool(_OL_RE.match(line))
            items = []
            while i < len(lines):
                mu = _UL_RE.match(lines[i])
                mo = _OL_RE.match(lines[i])
                if not (mu or mo):
                    break
                if bool(mo) != ordered:
                    break
                indent, content = (mu.group(1), mu.group(3)) if mu else (mo.group(1), mo.group(3))
                if len(indent) >= 2:      # один уровень вложенности
                    if items:
                        items[-1][1].append(content)
                    else:
                        items.append(["", [content]])
                else:
                    items.append([content, []])
                i += 1
            tag = "ol" if ordered else "ul"
            parts = ["<%s>" % tag]
            for text_item, subs in items:
                parts.append("<li>%s" % _inline(text_item))
                if subs:
                    parts.append("<ul>" + "".join("<li>%s</li>" % _inline(s) for s in subs) + "</ul>")
                parts.append("</li>")
            parts.append("</%s>" % tag)
            out.append("".join(parts))
            n_list += 1
            continue

        para.append(_inline(stripped))
        i += 1

    flush_para(para)
    if not out:
        out = ["<p></p>"]
    storage = "".join(out)
    if len(storage.encode("utf-8")) > 900_000:
        notes.append("тело страницы > 900 КБ — Confluence может отклонить запрос (лимит формы)")
    if _IMG_RE.search(md or ""):
        notes.append("изображения конвертированы текстовой заглушкой: в Confluence картинка "
                     "добавляется макросом attach (сначала загрузите файл confluence_attach)")
    return {"storage": storage,
            "notes": notes,
            "stats": {"headings": n_head, "lists": n_list, "code_blocks": n_code,
                      "tables": n_table, "macros": stats_macro, "bytes": len(storage.encode("utf-8"))}}


# ------------------------------------------------------- storage -> текст ---

_SUBST = [
    (re.compile(r"<ac:structured-macro[^>]*ac:name=\"code\"[^>]*>.*?<ac:plain-text-body>"
                r"\s*(?:<!\[CDATA\[)(.*?)(?:\]\]>)?\s*</ac:plain-text-body>.*?</ac:structured-macro>",
                re.S), lambda m: "\n```\n" + m.group(1) + "\n```\n"),
    (re.compile(r"<ac:structured-macro[^>]*ac:name=\"(noformat|code)\"[^>]*>(.*?)</ac:structured-macro>",
                re.S), lambda m: "\n```\n" + re.sub(r"<[^>]+>", "", m.group(2)) + "\n```\n"),
    (re.compile(r"<ac:structured-macro[^>]*ac:name=\"(tip|note|warning|info)\"[^>]*>"
                r".*?<ac:rich-text-body>(.*?)</ac:rich-text-body>.*?</ac:structured-macro>",
                re.S), lambda m: "\n> [%s] %s\n" % (m.group(1).upper(), m.group(2).strip())),
    (re.compile(r"<ac:link>.*?<ri:page[^>]*ri:title=\"([^\"]*)\".*?</ac:link>", re.S),
     lambda m: "[[страница: %s]]" % m.group(1)),
    (re.compile(r"<ac:link>.*?<ri:url[^>]*ri:value=\"([^\"]*)\".*?>(.*?)</ac:link>", re.S),
     lambda m: "[%s](%s)" % (re.sub(r"<[^>]+>", "", m.group(2)) or m.group(1), m.group(1))),
    (re.compile(r"<ac:link>.*?</ac:link>", re.S), lambda m: re.sub(r"<[^>]+>", "", m.group(0))),
    (re.compile(r"<ac:[^>]*></ac:[^>]*>"), lambda m: ""),
    (re.compile(r"<ac:[^>]*/>"), lambda m: ""),
]

_BLOCK_NEWLINE = [
    (re.compile(r"</(p|div|ac:rich-text-body)>"), "\n"),
    (re.compile(r"<br\s*/?>"), "\n"),
    (re.compile(r"<li[^>]*>"), "\n- "),
    (re.compile(r"</(ul|ol)>"), "\n"),
    (re.compile(r"<tr[^>]*>"), "\n"),
    (re.compile(r"</(td|th)>"), " | "),
    (re.compile(r"<h1[^>]*>"), "\n# "),
    (re.compile(r"<h2[^>]*>"), "\n## "),
    (re.compile(r"<h3[^>]*>"), "\n### "),
    (re.compile(r"<h([4-6])[^>]*>"), "\n#### "),
    (re.compile(r"<hr\s*/?>"), "\n---\n"),
    (re.compile(r"<blockquote[^>]*>"), "\n"),
    (re.compile(r"</blockquote>"), "\n"),
]


def storage_to_text(storage: str, max_chars: int = 6000) -> dict:
    """Confluence storage (XHTML) -> читаемый текст для контекста LLM.

    Возвращает {'text': ..., 'truncated': bool} — полный storage всегда лежит
    в исходном ответе confluence_get, это только превью для чтения.
    """
    s = storage or ""
    for rx, rep in _SUBST:
        s = rx.sub(rep, s)
    for rx, rep in _BLOCK_NEWLINE:
        s = rx.sub(rep, s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    trunc = len(s) > max_chars
    return {"text": s[:max_chars], "truncated": trunc, "chars": len(s)}
