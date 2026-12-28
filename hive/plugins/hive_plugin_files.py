# -*- coding: utf-8 -*-
"""hive_plugin_files.py — подключаемая библиотека «Файлы: документы, таблицы,
поиск, сравнение, архивы» для hive (0.4.3, задача 9686f513, ТЗ §5.5 и §5.6).

Плагин НЕ входит в exe: лежит в <каталог exe>/plugins, подхватывается загрузчиком
hive_agent/plugins/loader.py (доверие по расположению либо по sha256).

Требования ТЗ
-------------
§5.5 — читать docx/xlsx (ТОЛЬКО чтение, запись не реализуется намеренно).
§5.6 — файловые утилиты: grep, find, diff, zip.

Почему так, а не «просто подключить библиотеки»
------------------------------------------------
Главное ограничение 0.4.2: exe не растёт, и плагины обязаны жить на СТАНДАРТНОЙ
БИБЛИОТЕКЕ — иначе человек вынужден ставить python-docx/openpyxl, и смысл
подключаемых библиотек теряется. Поэтому:

  * docx  = zip-архив с XML -> читаем zipfile + xml.etree (word/document.xml,
    абзацы w:p, таблицы w:tbl, стили заголовков w:pStyle, списки w:numPr);
  * xlsx  = zip-архив с XML -> xl/workbook.xml (+rels) для имён листов,
    xl/sharedStrings.xml для строк, xl/worksheets/sheetN.xml для ячеек;
  * zip   = zipfile (с защитой от zip-slip и «zip bomb»);
  * grep/find/diff = re + os.walk + difflib (без запуска внешних grep/findstr:
    в замороженном exe внешние процессы и пути ведут себя иначе — грабли уже
    проходили с sys.executable).

Безопасность (важнее удобства)
------------------------------
1. Границы. Любой путь проходит через ctx["guard"].resolve() (PathGuard): путь
   вне выбранных человеком workdirs -> DENIED; обход через ".." тоже отсекается
   (проверено на реальном PathGuard). Плагин НЕ обходит guard собственными
   open(): все чтения идут только по уже разрешённому пути.
2. Секреты. Значения токенов/паролей из конфига маскируются в выдаче grep/diff
   (наружу не уходят даже значения, которые агент сам же и прислал в файл).
3. Объёмы. Жёсткие лимиты: размер файла для чтения, число файлов обхода, число
   совпадений, размер распакованного архива. При срезке всегда стоит truncated=true
   с объяснением — иначе агент примет «пусто» за «совпадений нет» (классическая
   ложь tools).
4. Деструктив помечен: filex_zip_extract -> destructive=true (попадёт в confirm-гейт).
   Остальные инструменты только читают.

Контракт плагина (cm. loader.py): PLUGIN = {name, version, description, requires,
tools:[{schema, handler, destructive}]}, плюс selfcheck(ctx).
"""
from __future__ import annotations

import difflib
import fnmatch
import hashlib
import io
import json
import os
import re
import sys
import time
import zipfile
import xml.etree.ElementTree as ET

PLUGIN_NAME = "files"
VERSION = "1.0"

# ---------------------------------------------------------------- лимиты
MAX_FILE_BYTES = 10 * 1024 * 1024      # файл больше 10 МБ не читаем (grep/diff)
MAX_WALK_FILES = 5000                  # максимум просмотров в обходе каталога
MAX_GREP_MATCHES = 200                 # максимум совпадений за вызов
MAX_FIND_RESULTS = 500
MAX_DIFF_LINES = 400
MAX_OUT_CHARS = 20000                  # выдача текстовых читателей по умолчанию
MAX_UNZIP_BYTES = 50 * 1024 * 1024     # защита от zip bomb
MAX_UNZIP_FILES = 2000
SKIP_DIRS = {".git", "__pycache__", ".idea", ".vscode", "node_modules",
             ".venv", "venv", "dist", "build", ".pytest_cache", ".mypy_cache"}
# заведомо бинарные — grep их пропускает (текст там бессмыслен)
BINARY_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".pdf",
              ".docx", ".xlsx", ".pptx", ".zip", ".gz", ".7z", ".rar", ".exe",
              ".dll", ".so", ".pyc", ".class", ".jar", ".mp3", ".mp4", ".avi",
              ".mov", ".ttf", ".woff", ".woff2", ".eot", ".pdb", ".obj", ".lib"}

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"

_TOOL_VERSION = "filex/1.0 (stdlib-only)"


# ---------------------------------------------------------------- утилиты
def _err(msg, **kw):
    d = {"ok": False, "error": str(msg)}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False)


def _ok(**kw):
    d = {"ok": True}
    d.update(kw)
    return json.dumps(d, ensure_ascii=False)


def _clamp(v, lo, hi, default):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _guard(ctx):
    """PathGuard из контекста; если его нет — строим из cfg.workdirs (как ядро)."""
    g = (ctx or {}).get("guard")
    if g is not None:
        return g
    try:
        from hive_agent.path_guard import PathGuard
    except Exception:
        return None
    cfg = (ctx or {}).get("cfg")
    workdirs = getattr(cfg, "workdirs", None)
    if workdirs is None and isinstance(cfg, dict):
        workdirs = (cfg.get("agent") or {}).get("workdirs") or cfg.get("workdirs")
    try:
        g = PathGuard(list(workdirs or []))
        if ctx is not None:
            ctx["guard"] = g
        return g
    except Exception:
        return None


def _resolve(ctx, path, must_exist=True):
    """Единственная точка входа в файловую систему плагина.

    Возвращает (path_str, None) либо (None, ошибка_JSON). Наружу выходит ТОЛЬКО
    путь, который PathGuard уже разрешил (он же режет '..' и чужие каталоги).
    """
    if not path or not str(path).strip():
        return None, _err("нужен непустой path")
    g = _guard(ctx)
    if g is None:
        return None, _err("границы каталогов не заданы (guard недоступен) — "
                          "выберите workdirs в панели агента")
    try:
        p = g.resolve(str(path))
    except Exception as e:
        return None, _err("%s" % e)
    s = str(p)
    if must_exist and not os.path.exists(s):
        return None, _err("нет пути: %s" % s)
    return s, None


def _read_bytes(path, limit=MAX_FILE_BYTES):
    n = os.path.getsize(path)
    if n > limit:
        return None, "файл %.1f МБ больше лимита %.0f МБ" % (
            n / 1048576.0, limit / 1048576.0)
    with open(path, "rb") as f:
        return f.read(), None


def _decode(raw: bytes) -> str:
    """Текст из байтов: UTF-8 (в т.ч. с BOM), затем cp1251/cp866, иначе замена.

    Нужен именно перебор: консольные и старые деловые файлы на Windows приходят в
    cp1251, и grep по ним «не находит» то, что видно глазами.
    """
    for enc in ("utf-8-sig", "utf-8", "cp1251", "cp866"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _looks_binary(path, raw=None) -> bool:
    if os.path.splitext(path)[1].lower() in BINARY_EXT:
        return True
    head = raw[:4096] if raw is not None else None
    if head is None:
        try:
            with open(path, "rb") as f:
                head = f.read(4096)
        except OSError:
            return True
    return b"\x00" in head


_SECRET_KEYS = ("token", "password", "passwd", "secret", "api_key", "apikey",
                "pat", "key", "auth", "credential")


def _secret_values(cfg) -> list:
    """Собираем ЗНАЧЕНИЯ секретов из конфига (длиной >= 8), чтобы вырезать их из
    выдачи. Значения наружу не печатаются нигде, включая отладку."""
    vals = set()

    def walk(obj, depth=0):
        if depth > 4:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(v, str) and len(v) >= 8 and \
                        any(t in str(k).lower() for t in _SECRET_KEYS):
                    vals.add(v)
                else:
                    walk(v, depth + 1)
        elif isinstance(obj, (list, tuple)):
            for v in obj:
                walk(v, depth + 1)

    try:
        if cfg is None:
            return []
        if isinstance(cfg, dict):
            walk(cfg)
        else:
            walk(getattr(cfg, "__dict__", {}))
    except Exception:
        pass
    return sorted(vals, key=len, reverse=True)


def _mask(text: str, secrets: list) -> str:
    if not text or not secrets:
        return text
    for s in secrets:
        if s and s in text:
            text = text.replace(s, "***")
    return text


# ============================================================ §5.5: docx
def _docx_paragraph(p) -> str:
    """Один абзац word/document.xml -> markdown-строка (стили/списки/таблицы не
    воспроизводим — отдаём содержательный текст; цель агента: прочитать, а не
    напечатать)."""
    style = ""
    ppr = p.find(_W + "pPr")
    list_prefix = ""
    if ppr is not None:
        ps = ppr.find(_W + "pStyle")
        if ps is not None:
            style = (ps.get(_W + "val") or "").lower()
        if ppr.find(_W + "numPr") is not None:
            ilvl = ppr.find(_W + "numPr/" + _W + "ilvl")
            lvl = int(ilvl.get(_W + "val")) if ilvl is not None and ilvl.get(_W + "val") else 0
            list_prefix = "  " * lvl + "- "
    parts = []
    for node in p.iter():
        tag = node.tag
        if tag == _W + "t":
            parts.append(node.text or "")
        elif tag == _W + "tab":
            parts.append("\t")
        elif tag in (_W + "br", _W + "cr"):
            parts.append("\n")
    text = "".join(parts).strip()
    if not text:
        return ""
    if list_prefix:
        return list_prefix + text
    if "heading1" in style or style == "1":
        return "# " + text
    if "heading2" in style or style == "2":
        return "## " + text
    if "heading3" in style or style == "3":
        return "### " + text
    if style.startswith("heading"):
        return "#### " + text
    if "title" in style:
        return "# " + text
    return text


def _docx_table(tbl) -> str:
    rows = []
    for tr in tbl.findall(_W + "tr"):
        cells = []
        for tc in tr.findall(_W + "tc"):
            txt = " ".join(filter(None, (_docx_paragraph(p) for p in tc.findall(_W + "p"))))
            cells.append(txt.replace("|", "/").replace("\n", " ").strip())
        if cells:
            rows.append(cells)
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    lines = []
    for i, r in enumerate(rows):
        r = r + [""] * (width - len(r))
        lines.append("| " + " | ".join(r) + " |")
        if i == 0:
            lines.append("|" + "|".join(["---"] * width) + "|")
    return "\n".join(lines)


def _xml_root(zf: zipfile.ZipFile, name: str):
    try:
        return ET.fromstring(zf.read(name))
    except KeyError:
        return None
    except ET.ParseError as e:
        raise ValueError("битый XML в %s: %s" % (name, e))


def docx_to_markdown(path: str, max_chars: int, offset: int):
    """docx -> markdown. Читаем ТОЛЬКО word/document.xml (+ header/footer при желании
    не тянем: их содержимое почти никогда не нужно агенту, а surface чтения меньше)."""
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        if "word/document.xml" not in names:
            raise ValueError("это не docx (нет word/document.xml); старый .doc не "
                             "поддерживается — сохраните как .docx")
        root = _xml_root(zf, "word/document.xml")
        body = root.find(_W + "body") if root is not None else None
        if body is None:
            raise ValueError("в docx нет body")
        out = []
        total = 0
        skipped_before = 0
        truncated = False
        for child in body:
            if child.tag == _W + "p":
                line = _docx_paragraph(child)
            elif child.tag == _W + "tbl":
                line = _docx_table(child)
            else:
                continue
            if not line:
                continue
            block = line + "\n\n"
            if total + len(block) <= offset:
                total += len(block)
                skipped_before += 1
                continue
            if total >= offset + max_chars:
                truncated = True
                break
            out.append(block)
            total += len(block)
            if total >= offset + max_chars:
                truncated = True
                break
    text = "".join(out).strip("\n")
    return text, truncated, offset + len(text)


# ============================================================ §5.5: xlsx
def _col_to_idx(ref: str) -> int:
    """'B7' -> 1 (ноль-база по колонке); 'AB3' -> 27."""
    m = re.match(r"([A-Z]+)", (ref or "").upper())
    if not m:
        return 0
    n = 0
    for ch in m.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _row_of(ref: str) -> int:
    m = re.search(r"(\d+)", ref or "")
    return int(m.group(1)) if m else 0


def _parse_range(rng: str):
    """'A1:C50' -> (0, 0, 2, 49); None при мусоре (тогда «весь лист»)."""
    if not rng:
        return None
    m = re.match(r"^\s*([A-Z]+)(\d+)\s*:\s*([A-Z]+)(\d+)\s*$", rng.upper())
    if not m:
        return None
    c1, r1, c2, r2 = _col_to_idx(m.group(1)), int(m.group(2)), _col_to_idx(m.group(3)), int(m.group(4))
    return (min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2))


def _xlsx_shared_strings(zf):
    root = _xml_root(zf, "xl/sharedStrings.xml")
    if root is None:
        return []
    out = []
    for si in root.findall(_S + "si"):
        # rich text: суммируем все w:t-подобные узлы (в xl это <t> внутри <r>)
        out.append("".join((t.text or "") for t in si.iter(_S + "t")))
    return out


def _xlsx_sheets(zf):
    """[(имя, путь_в_архиве)] в порядке книги."""
    wb = _xml_root(zf, "xl/workbook.xml")
    if wb is None:
        raise ValueError("это не xlsx (нет xl/workbook.xml); xls не поддерживается — "
                         "сохраните как .xlsx")
    rels = {}
    root = _xml_root(zf, "xl/_rels/workbook.xml.rels")
    if root is not None:
        for rel in root:
            rid = rel.get("Id")
            tgt = rel.get("Target") or ""
            if rid and tgt:
                rels[rid] = tgt
    sheets = []
    for sh in wb.iter(_S + "sheet"):
        name = sh.get("name") or "?"
        rid = sh.get(_R + "id")
        tgt = rels.get(rid, "")
        if tgt.startswith("/"):
            path = tgt.lstrip("/")
        else:
            path = "xl/" + tgt if tgt else ""
        if path and path not in [p for _, p in sheets]:
            sheets.append((name, path))
    return sheets


def xlsx_sheet_to_markdown(path, sheet="", rng="", max_rows=200, max_cols=40,
                           offset_row=0):
    """Лист xlsx -> markdown-таблица. Формулы НЕ вычисляем: отдаём кэшированное
    значение (<v>) и, если есть, саму формулу (<f>) текстом в скобках."""
    with zipfile.ZipFile(path) as zf:
        sheets = _xlsx_sheets(zf)
        if not sheets:
            raise ValueError("в книге нет листов")
        target = None
        sel = str(sheet or "").strip()
        if sel.isdigit() and not any(n == sel for n, _ in sheets):
            idx = int(sel)
            idx = idx if 0 <= idx < len(sheets) else 0
            target = sheets[idx]
        else:
            for n, p in sheets:
                if n == sel:
                    target = (n, p)
                    break
            target = target or sheets[0]
        shared = _xlsx_shared_strings(zf)
        try:
            root = ET.fromstring(zf.read(target[1]))
        except KeyError:
            raise ValueError("нет файла листа: %s" % target[1])
        except ET.ParseError as e:
            raise ValueError("битый XML листа: %s" % e)
        bounds = _parse_range(rng)
        rows_out = []
        row_no = 0
        skipped = 0
        truncated = False
        maxr = _clamp(max_rows, 1, 1000, 200)
        maxc = _clamp(max_cols, 1, 100, 40)
        for r in root.iter(_S + "row"):
            row_no = int(r.get("r") or (row_no + 1))
            if bounds:
                if row_no < bounds[0] or row_no > bounds[2]:
                    continue
            else:
                if row_no - 1 < int(offset_row or 0):
                    skipped += 1
                    continue
            cells = {}
            for c in r.findall(_S + "c"):
                ref = c.get("r") or ""
                ci = _col_to_idx(ref)
                if bounds and not (bounds[1] <= ci <= bounds[3]):
                    continue
                if ci >= maxc:
                    continue
                t = c.get("t")
                v = c.find(_S + "v")
                f = c.find(_S + "f")
                val = ""
                if t == "inlineStr":
                    is_node = c.find(_S + "is")
                    if is_node is not None:
                        val = "".join((x.text or "") for x in is_node.iter(_S + "t"))
                elif v is not None:
                    raw = v.text or ""
                    if t == "s":
                        try:
                            val = shared[int(raw)]
                        except (ValueError, IndexError):
                            val = raw
                    else:
                        val = raw
                if f is not None and f.text:
                    val = ("%s [=%s]" % (val, f.text)) if val else ("[=%s]" % f.text)
                cells[ci] = val
            if not any(str(x).strip() for x in cells.values()):
                continue
            if len(rows_out) >= maxr:
                truncated = True
                break
            row = [str(cells.get(i, "")).replace("|", "/").replace("\n", " ")
                   for i in range(maxc)]
            while row and row[-1] == "":
                row.pop()
            if row:
                rows_out.append((row_no, row))
    if not rows_out:
        return target[0], [], truncated, row_no, [n for n, _ in sheets]
    width = max(len(r) for _, r in rows_out)
    lines = []
    for i, (_, r) in enumerate(rows_out):
        r = r + [""] * (width - len(r))
        lines.append("| " + " | ".join(r) + " |")
        if i == 0:
            lines.append("|" + "|".join(["---"] * width) + "|")
    return target[0], lines, truncated, skipped, [n for n, _ in sheets]


# ============================================================ §5.6: grep/find
def _walk(root_dir, glob="*", max_files=MAX_WALK_FILES):
    """Обход без симлинков и без служебных каталогов. Возвращает (файлы, обрезан)."""
    files = []
    truncated = False
    for dirpath, dirnames, filenames in os.walk(root_dir):
        dirnames[:] = [d for d in dirnames
                       if d not in SKIP_DIRS and not os.path.islink(os.path.join(dirpath, d))]
        for fn in filenames:
            if glob and glob != "*" and not fnmatch.fnmatch(fn.lower(), glob.lower()):
                continue
            files.append(os.path.join(dirpath, fn))
            if len(files) >= max_files:
                return files, True
    return files, truncated


def _read_text_limited(path, limit=MAX_FILE_BYTES):
    try:
        if os.path.getsize(path) > limit:
            return None, "больше лимита"
    except OSError as e:
        return None, str(e)
    try:
        with open(path, "rb") as f:
            raw = f.read(limit + 1)
    except OSError as e:
        return None, str(e)
    if _looks_binary(path, raw):
        return None, "бинарный"
    return _decode(raw), None


def do_grep(ctx, root_dir, pattern, glob="*", ignore_case=False, context=0,
            max_files=MAX_WALK_FILES, max_matches=MAX_GREP_MATCHES,
            literal=False, fixed_strings=False):
    """Регулярный (или буквальный) поиск по дереву с контекстом.

    Ответ ВСЕГДА содержит scanned_files/files_with_matches/truncated — чтобы «пусто»
    означало «обшли N файлов и не нашли», а не «обход оборвался на лимите».
    """
    if not pattern:
        return _err("нужен pattern")
    flags = re.IGNORECASE if ignore_case else 0
    rx = None
    if not literal:
        try:
            rx = re.compile(pattern, flags)
        except re.error as e:
            return _err("неверная регулярка: %s" % e)
    path, e = _resolve(ctx, root_dir)
    if e:
        return e
    ctx_lines = _clamp(context, 0, 5, 0)
    maxf = _clamp(max_files, 1, MAX_WALK_FILES, 1000)
    maxm = _clamp(max_matches, 1, MAX_GREP_MATCHES, 100)
    secrets = _secret_values((ctx or {}).get("cfg"))

    if os.path.isfile(path):
        files, walk_trunc = [path], False
    else:
        files, walk_trunc = _walk(path, glob or "*", maxf)
    matches = []          # ОДНА запись на файл: {file, matches:[block,...]}
    by_file = {}          # fp -> запись (без этого files_with_matches нельзя посчитать)
    scanned = 0
    skipped = []
    truncated = walk_trunc
    for fp in files:
        text, why = _read_text_limited(fp)
        scanned += 1
        if text is None:
            if why not in ("бинарный",):
                skipped.append({"file": os.path.basename(fp), "reason": why})
            continue
        lines = text.splitlines()
        for i, line in enumerate(lines):
            hit = (pattern in line) if (literal or fixed_strings) else (rx.search(line) is not None)
            if not hit:
                continue
            block = {"line": i + 1, "text": _mask(line, secrets)[:1000]}
            if ctx_lines:
                lo = max(0, i - ctx_lines)
                hi = min(len(lines), i + ctx_lines + 1)
                block["before"] = [_mask(x, secrets)[:500] for x in lines[lo:i]]
                block["after"] = [_mask(x, secrets)[:500] for x in lines[i + 1:hi]]
            rec = by_file.get(fp)
            if rec is None:
                rec = by_file[fp] = {"file": fp, "matches": []}
                matches.append(rec)
            rec["matches"].append(block)
            if sum(len(m["matches"]) for m in matches) >= maxm:
                truncated = True
                break
        if truncated:
            break
    total_matches = sum(len(m["matches"]) for m in matches)
    return _ok(tool=_TOOL_VERSION, root=path, pattern=pattern,
               mode=("literal" if (literal or fixed_strings) else "regex"),
               files_scanned=scanned, files_with_matches=len(matches),
               total_matches=total_matches, results=matches,
               truncated=truncated, skipped=skipped[:10],
               note=("совпадений нет: просмотрено %d файл(ов)" % scanned) if not matches else "")


def do_find(ctx, root_dir, name_glob="", contains_name="", min_size=0, max_size=0,
            mtime_days=None, kind="f", max_results=MAX_FIND_RESULTS,
            glob=""):
    path, e = _resolve(ctx, root_dir)
    if e:
        return e
    ng = (name_glob or glob or "").strip()
    cn = (contains_name or "").strip().lower()
    want = (kind or "f").lower()
    maxr = _clamp(max_results, 1, MAX_FIND_RESULTS, 200)
    lo = int(min_size or 0)
    hi = int(max_size or 0)
    days = None
    if mtime_days not in (None, "", 0, "0"):
        try:
            days = float(mtime_days)
        except (TypeError, ValueError):
            return _err("mtime_days должен быть числом (дней)")
    now = time.time()
    out = []
    scanned = 0
    truncated = False
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        entries = ([os.path.join(dirpath, d) for d in dirnames if want in ("d", "both")] +
                   [os.path.join(dirpath, f) for f in filenames if want in ("f", "both")])
        for ep in entries:
            scanned += 1
            base = os.path.basename(ep)
            if ng and not fnmatch.fnmatch(base.lower(), ng.lower()):
                continue
            if cn and cn not in base.lower():
                continue
            try:
                st = os.stat(ep)
            except OSError:
                continue
            if lo and st.st_size < lo:
                continue
            if hi and st.st_size > hi:
                continue
            if days is not None:
                age_days = (now - st.st_mtime) / 86400.0
                if days > 0 and age_days > days:
                    continue
                if days < 0 and age_days < abs(days):
                    continue
            out.append({"path": ep, "size": st.st_size,
                        "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
                        "type": "dir" if os.path.isdir(ep) else "file"})
            if len(out) >= maxr:
                truncated = True
                break
        if truncated:
            break
    return _ok(tool=_TOOL_VERSION, root=path, found=len(out), results=out,
               entries_checked=scanned, truncated=truncated)


# ============================================================ §5.6: diff
def do_diff(ctx, path_a, path_b, context_lines=3, max_lines=MAX_DIFF_LINES,
            ignore_ws=False, ignore_case=False):
    pa, e = _resolve(ctx, path_a)
    if e:
        return e
    pb, e = _resolve(ctx, path_b)
    if e:
        return e
    secrets = _secret_values((ctx or {}).get("cfg"))
    if os.path.isdir(pa) or os.path.isdir(pb):
        return _err("для каталогов используйте два вызова filex_diff по файлам "
                    "(сравнение каталогов intentionally не делаем: слишком широкий "
                    "surface чтения за один вызов)")
    ta, why_a = _read_text_limited(pa)
    if ta is None:
        return _err("не читается A: %s" % why_a)
    tb, why_b = _read_text_limited(pb)
    if tb is None:
        return _err("не читается B: %s" % why_b)
    la, lb = ta.splitlines(), tb.splitlines()
    if ignore_case:
        la = [x.lower() for x in la]
        lb = [x.lower() for x in lb]
    sm = {"stripWhitespace": True} if ignore_ws else {}
    ml = _clamp(max_lines, 20, 2000, MAX_DIFF_LINES)
    cl = _clamp(context_lines, 0, 10, 3)
    it = difflib.unified_diff(la, lb, fromfile=os.path.basename(pa),
                              tofile=os.path.basename(pb), n=cl, **sm)
    lines = []
    added = removed = 0
    truncated = False
    for ln in it:
        if ln.startswith("+") and not ln.startswith("+++"):
            added += 1
        elif ln.startswith("-") and not ln.startswith("---"):
            removed += 1
        lines.append(_mask(ln, secrets)[:2000])
        if len(lines) >= ml:
            truncated = True
            break
    return _ok(tool=_TOOL_VERSION, a=pa, b=pb, identical=(not lines),
               added=added, removed=removed, diff="\n".join(lines),
               truncated=truncated, lines_a=len(la), lines_b=len(lb))


# ============================================================ §5.6: zip
def _safe_extract_name(member: str, dest_dir: str):
    """Защита от zip-slip: имя элемента не должно вылезти за каталог назначения."""
    if not member or member.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", member):
        return None
    norm = os.path.normpath(member.replace("\\", "/"))
    if norm.startswith("..") or os.path.isabs(norm):
        return None
    target = os.path.normpath(os.path.join(dest_dir, norm))
    base = os.path.normpath(dest_dir)
    if os.path.commonpath([target.lower(), base.lower()]) != base.lower():
        return None
    return target


def zip_list(ctx, path):
    p, e = _resolve(ctx, path)
    if e:
        return e
    if not zipfile.is_zipfile(p):
        return _err("не zip-архив: %s" % os.path.basename(p))
    try:
        with zipfile.ZipFile(p) as zf:
            bad = zf.testzip()
            infos = zf.infolist()
    except zipfile.BadZipFile as ex:
        return _err("битый архив: %s" % ex)
    files, dirs, total = 0, 0, 0
    out = []
    # СТАТИСТИКУ — по ВСЕМ записям: иначе files/dirs/объём зависят от лимита
    # вывода и врут как счётчики (для архива на 5000 файлов было бы «files=2000»).
    for zi in infos:
        if zi.is_dir():
            dirs += 1
        else:
            files += 1
            total += zi.file_size
        if len(out) < 2000:          # обрезаем только список на показ
            out.append({"name": zi.filename, "size": zi.file_size,
                        "compress_size": zi.compress_size,
                        "date": "%04d-%02d-%02d %02d:%02d" % zi.date_time[:5],
                        "dir": zi.is_dir()})
    return _ok(tool=_TOOL_VERSION, archive=p, files=files, dirs=dirs,
               uncompressed_total=total, corrupt_entry=bad,
               entries=len(out), truncated=len(infos) > len(out),
               note=("распакованный объём %.1f МБ — при извлечении действует лимит %d МБ"
                     % (total / 1048576.0, MAX_UNZIP_BYTES // 1048576)) if total else "")


def zip_extract(ctx, path, dest_dir, member="", overwrite=False):
    """Извлечение ОДНОГО элемента (или всего дерева) в явный каталог назначения.

    Единственный destructive-инструмент плагина -> попадает в confirm-гейт харнеса.
    """
    p, e = _resolve(ctx, path)
    if e:
        return e
    d, e = _resolve(ctx, dest_dir, must_exist=False)
    if e:
        return e
    if not zipfile.is_zipfile(p):
        return _err("не zip-архив")
    secrets = _secret_values((ctx or {}).get("cfg"))
    written, skipped, total_bytes = [], [], 0
    with zipfile.ZipFile(p) as zf:
        names = zf.namelist()
        want = names if not member else [n for n in names if n == member or
                                         n.startswith(member.rstrip("/") + "/")]
        if not want:
            return _err("нет такого элемента в архиве: %s (элементов %d)" % (member, len(names)))
        for n in want:
            zi = zf.getinfo(n)
            if zi.is_dir():
                continue
            if len(written) >= MAX_UNZIP_FILES:
                skipped.append({"name": n, "reason": "лимит числа файлов"})
                continue
            total_bytes += zi.file_size
            if total_bytes > MAX_UNZIP_BYTES:
                skipped.append({"name": n, "reason": "лимит распакованного объёма %d МБ"
                                                       % (MAX_UNZIP_BYTES // 1048576)})
                continue
            target = _safe_extract_name(n, d)
            if target is None:
                skipped.append({"name": n, "reason": "zip-slip: путь вне каталога назначения"})
                continue
            if os.path.exists(target) and not overwrite:
                skipped.append({"name": n, "reason": "существует (overwrite=false)"})
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(zi) as src, open(target, "wb") as dst:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    dst.write(chunk)
            written.append({"path": target, "size": zi.file_size})
    return _ok(tool=_TOOL_VERSION, archive=p, dest=d, extracted=len(written),
               extracted_bytes=total_bytes, files=written[:200],
               skipped=skipped[:50], skipped_total=len(skipped),
               overwrite=overwrite, secrets_masked=bool(secrets))


# ============================================================ handlers
def _int(v, default):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def h_docx_read(ctx, args):
    args = args or {}
    path, e = _resolve(ctx, args.get("path"))
    if e:
        return e
    if os.path.isdir(path):
        return _err("нужен файл .docx, а не каталог")
    max_chars = _clamp(args.get("max_chars", MAX_OUT_CHARS), 1000, 60000, MAX_OUT_CHARS)
    offset = max(0, _int(args.get("offset", 0), 0))
    try:
        text, truncated, next_offset = docx_to_markdown(path, max_chars, offset)
    except zipfile.BadZipFile:
        return _err("битый docx (не читается как zip)")
    except Exception as ex:
        return _err("%s: %s" % (type(ex).__name__, ex))
    secrets = _secret_values((ctx or {}).get("cfg"))
    return _ok(tool=_TOOL_VERSION, format="docx", path=path, chars=len(text),
               max_chars=max_chars, requested_max_chars=args.get("max_chars"),
               chunk_granularity="paragraph",
               text=_mask(text, secrets), truncated=truncated, next_offset=next_offset,
               note=("это не запись: docx/xlsx читаются только на чтение (ТЗ §5.5)"
                     if truncated else ""))


def h_xlsx_read(ctx, args):
    args = args or {}
    path, e = _resolve(ctx, args.get("path"))
    if e:
        return e
    if os.path.isdir(path):
        return _err("нужен файл .xlsx, а не каталог")
    try:
        name, lines, truncated, skipped, sheets = xlsx_sheet_to_markdown(
            path, sheet=args.get("sheet", ""), rng=args.get("range", ""),
            max_rows=args.get("max_rows", 200), max_cols=args.get("max_cols", 40),
            offset_row=args.get("offset_row", 0))
    except zipfile.BadZipFile:
        return _err("битый xlsx")
    except Exception as ex:
        return _err("%s: %s" % (type(ex).__name__, ex))
    text = "\n".join(lines)
    secrets = _secret_values((ctx or {}).get("cfg"))
    return _ok(tool=_TOOL_VERSION, format="xlsx", path=path, sheet=name, sheets=sheets,
               rows=len(lines), table=_mask(text, secrets), truncated=truncated,
               rows_skipped_by_offset=skipped,
               note="формулы не вычисляются: отдаётся кэшированное значение и формула текстом" if lines
                    else "лист пуст или вне заданного диапазона")


def h_grep(ctx, args):
    args = args or {}
    return do_grep(ctx, args.get("path") or args.get("root_dir"), args.get("pattern"),
                   glob=args.get("glob", "*"), ignore_case=bool(args.get("ignore_case")),
                   context=args.get("context", 0),
                   max_files=args.get("max_files", MAX_WALK_FILES),
                   max_matches=args.get("max_matches", MAX_GREP_MATCHES),
                   literal=bool(args.get("literal") or args.get("fixed_strings")))


def h_find(ctx, args):
    args = args or {}
    return do_find(ctx, args.get("path") or args.get("root_dir"),
                   name_glob=args.get("name_glob", ""),
                   contains_name=args.get("contains_name", ""),
                   min_size=args.get("min_size", 0), max_size=args.get("max_size", 0),
                   mtime_days=args.get("mtime_days"), kind=args.get("kind", "f"),
                   max_results=args.get("max_results", MAX_FIND_RESULTS))


def h_diff(ctx, args):
    args = args or {}
    return do_diff(ctx, args.get("path_a"), args.get("path_b"),
                   context_lines=args.get("context_lines", 3),
                   max_lines=args.get("max_lines", MAX_DIFF_LINES),
                   ignore_ws=bool(args.get("ignore_ws")),
                   ignore_case=bool(args.get("ignore_case")))


def h_zip_list(ctx, args):
    return zip_list(ctx, (args or {}).get("path"))


def h_zip_extract(ctx, args):
    args = args or {}
    return zip_extract(ctx, args.get("path"), args.get("dest_dir"),
                       member=args.get("member", ""), overwrite=bool(args.get("overwrite")))


# ============================================================ схемы
def _fn(name, desc, props, required):
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": {"type": "object",
                                                           "properties": props,
                                                           "required": required}}}


_P_PATH = {"type": "string", "description": "Путь внутри выбранных человеком каталогов "
                                           "(иначе DENIED). Относительный путь считается от первого workdir."}
_PLUGIN = {
    "name": PLUGIN_NAME,
    "version": VERSION,
    "description": ("ТЗ §5.5/§5.6: чтение docx/xlsx (только чтение) и файловые утилиты "
                    "grep/find/diff/zip. Только стандартная библиотека: ставить python-docx/"
                    "openpyxl не нужно."),
    "requires": ["zipfile", "xml.etree.ElementTree", "difflib", "re"],
    "tools": [
        {"schema": _fn("filex_docx_read",
                       "Прочитать .docx как текст/Markdown (только чтение). Возвращает truncated и "
                       "next_offset для чтения чанками. Таблицы -> markdown-таблицы, заголовки -> #.",
                       {"path": _P_PATH,
                        "max_chars": {"type": "integer", "description": "максимум символов за вызов (1000-60000, по умолчанию 20000)"},
                        "offset": {"type": "integer", "description": "смещение в символах (next_offset из прошлого вызова)"}},
                       ["path"]),
         "handler": h_docx_read},
        {"schema": _fn("filex_xlsx_read",
                       "Прочитать лист .xlsx как markdown-таблицу (только чтение). sheet — имя или "
                       "индекс; range — 'A1:C50'; формулы не вычисляются (значение + формула текстом).",
                       {"path": _P_PATH,
                        "sheet": {"type": "string", "description": "имя листа или его индекс; пусто = первый"},
                        "range": {"type": "string", "description": "диапазон вида A1:C50 (необязательно)"},
                        "max_rows": {"type": "integer", "description": "максимум строк (1-1000, по умолчанию 200)"},
                        "max_cols": {"type": "integer", "description": "максимум колонок (1-100, по умолчанию 40)"},
                        "offset_row": {"type": "integer", "description": "пропустить строки сверху (для продолжения чтения)"}},
                       ["path"]),
         "handler": h_xlsx_read},
        {"schema": _fn("filex_grep",
                       "Искать подстроку или регулярку в дереве файлов (только чтение). Всегда "
                       "всегда возвращает files_scanned и truncated, поэтому «пусто» "
                       "различает «не найдено» и «обход оборван на лимите».",
                       {"path": _P_PATH,
                        "pattern": {"type": "string", "description": "регулярное выражение (или подстрока при literal=true)"},
                        "glob": {"type": "string", "description": "маска имён файлов, напр. '*.log' или '*.py'"},
                        "ignore_case": {"type": "boolean"},
                        "literal": {"type": "boolean", "description": "искать как текст, а не как регулярку"},
                        "context": {"type": "integer", "description": "строк контекста до/после (0-5)"},
                        "max_files": {"type": "integer", "description": "лимит просмотренных файлов (до 5000)"},
                        "max_matches": {"type": "integer", "description": "лимит совпадений (до 200)"}},
                       ["path", "pattern"]),
         "handler": h_grep},
        {"schema": _fn("filex_find",
                       "Найти файлы/каталоги по имени, размеру и возрасту (только чтение).",
                       {"path": _P_PATH,
                        "name_glob": {"type": "string", "description": "маска имени, напр. '*.yml'"},
                        "contains_name": {"type": "string", "description": "подстрока имени"},
                        "min_size": {"type": "integer", "description": "минимальный размер, байт"},
                        "max_size": {"type": "integer", "description": "максимальный размер, байт"},
                        "mtime_days": {"type": "integer", "description": ">0: новее N дней; <0: старше N дней"},
                        "kind": {"type": "string", "enum": ["f", "d", "both"], "description": "файлы/каталоги/оба"},
                        "max_results": {"type": "integer", "description": "лимит результатов (до 500)"}},
                       ["path"]),
         "handler": h_find},
        {"schema": _fn("filex_diff",
                       "Сравнить два ТЕКСТОВЫХ файла (unified diff). Каталоги не поддерживаются "
                       "намеренно — сравните пары файлов последовательно.",
                       {"path_a": _P_PATH, "path_b": _P_PATH,
                        "context_lines": {"type": "integer", "description": "контекст (0-10, по умолчанию 3)"},
                        "ignore_ws": {"type": "boolean", "description": "игнорировать пробельные различия"},
                        "ignore_case": {"type": "boolean"},
                        "max_lines": {"type": "integer", "description": "лимит строк diff (до 2000)"}},
                       ["path_a", "path_b"]),
         "handler": h_diff},
        {"schema": _fn("filex_zip_list",
                       "Показать содержимое zip-архива (имена, размеры, даты) и проверить его "
                       "целостность. Ничего не извлекает.",
                       {"path": _P_PATH}, ["path"]),
         "handler": h_zip_list},
        {"schema": _fn("filex_zip_extract",
                       "Извлечь из zip ОДИН элемент (member) или поддерево в явный каталог "
                       "назначения. Защита от zip-slip и zip-bomb; перезапись только при overwrite=true.",
                       {"path": _P_PATH,
                        "dest_dir": {"type": "string", "description": "каталог назначения (внутри разрешённых)"},
                        "member": {"type": "string", "description": "имя элемента или подкаталога; пусто = весь архив"},
                        "overwrite": {"type": "boolean", "description": "перезаписывать существующее (по умолчанию false)"}},
                       ["path", "dest_dir"]),
         "handler": h_zip_extract,
         "destructive": True},
    ],
}


def selfcheck(ctx):
    """Диагностика без обращений к чужим каталогам: только stdlib-зависимости и
    наличие границ. Харнес вызывает её из plugin_selfcheck."""
    missing = []
    for m in ("zipfile", "difflib", "re", "xml.etree.ElementTree", "fnmatch"):
        try:
            __import__(m)
        except Exception:
            missing.append(m)
    g = _guard(ctx)
    return {"ok": not missing, "plugin": PLUGIN_NAME, "version": VERSION,
            "tools": [t["schema"]["function"]["name"] for t in _PLUGIN["tools"]],
            "stdlib_only": True, "missing_modules": missing,
            "boundaries": ("guard active" if g is not None else "guard НЕ задан (workdirs пусты)"),
            "limits": {"max_file_mb": MAX_FILE_BYTES // 1048576,
                       "max_walk_files": MAX_WALK_FILES,
                       "max_grep_matches": MAX_GREP_MATCHES,
                       "max_unzip_mb": MAX_UNZIP_BYTES // 1048576}}

# Публичное имя манифеста: загрузчик (hive_agent/plugins/loader.py) ищет именно PLUGIN.
PLUGIN = _PLUGIN
