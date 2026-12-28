# -*- coding: utf-8 -*-
"""hive_agent/rag.py — RAG-модуль (инжест + поиск через API dfcloud).

Канон: f4469eda_s2v2_rag.md.
- Эмбеддинги: /v1/embeddings (батчи 32, retry 429/5xx backoff 1/2/4)
- Хранение: sqlite rag_chunks (float32 BLOB, dim=4096)
- Поиск: brute-force косинус (N<1000), опционально rerank /v1/rerank с fallback
- Чанкинг: <=2000 символов, overlap 200, по заголовкам/абзацам
- Дедуп: sha256 чанка
"""
from __future__ import annotations

import hashlib
import math
import os
import struct
import time

__all__ = [
    "to_float32_blob", "from_float32_blob",
    "chunk_text", "collect_files", "embed_batch", "ingest", "search",
]

MAX_CHUNK = 2000
OVERLAP = 200
DEFAULT_MODEL = "qwen3-embedding-8b-df"
DEFAULT_DIM = 4096
DEFAULT_BATCH = 32


# ---------- float32 BLOB ----------
def to_float32_blob(vec):
    """list[float] -> bytes (little-endian float32)."""
    return struct.pack(f"<{len(vec)}f", *vec)


def from_float32_blob(blob, dim):
    """bytes -> tuple[float] (dim элементов)."""
    return struct.unpack(f"<{dim}f", blob)


# ---------- нормализация / косинус ----------
def _norm(v):
    return math.sqrt(sum(x * x for x in v)) or 1e-9


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def cosine(a, b):
    return _dot(a, b) / (_norm(a) * _norm(b))


# ---------- чанки ----------
def _split_blocks(text):
    """Разбить текст на блоки: заголовки (#) и абзацы."""
    blocks = []
    cur = []
    for line in text.splitlines():
        if line.startswith("#"):
            if cur:
                blocks.append(("\n".join(cur), False))
                cur = []
            blocks.append((line, True))
        else:
            cur.append(line)
    if cur:
        blocks.append(("\n".join(cur), False))
    return blocks


def chunk_text(text: str, source_file: str, chunk_size: int = MAX_CHUNK,
               overlap: int = OVERLAP) -> list:
    """Режем по markdown-заголовкам/абзацам, склеиваем до chunk_size с overlap."""
    heading = None
    buf = []
    chunks = []
    for block_text, is_heading in _split_blocks(text):
        if is_heading:
            heading = block_text.strip("# ").strip()
        if buf and len("\n\n".join(buf + [block_text])) > chunk_size:
            t = "\n\n".join(buf).strip()
            if t:
                chunks.append({
                    "source_file": source_file,
                    "heading": heading,
                    "text": t,
                    "sha256": hashlib.sha256(t.encode("utf-8")).hexdigest(),
                })
            tail = "\n\n".join(buf)[-overlap:]
            buf = [tail, block_text] if tail else [block_text]
        else:
            buf.append(block_text)
    if buf:
        t = "\n\n".join(buf).strip()
        if t:
            chunks.append({
                "source_file": source_file,
                "heading": heading,
                "text": t,
                "sha256": hashlib.sha256(t.encode("utf-8")).hexdigest(),
            })
    return chunks


# ---------- сбор файлов ----------
def collect_files(workdirs, exts=(".md", ".txt")):
    """Собрать .md/.txt из workdirs (пропуская .git, node_modules, __pycache__)."""
    for wd in workdirs:
        if not os.path.isdir(wd):
            continue
        for root, dirs, files in os.walk(wd):
            dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "__pycache__")]
            for f in files:
                if f.lower().endswith(exts):
                    yield os.path.realpath(os.path.join(root, f))


# ---------- эмбеддинг ----------
def embed_batch(texts, model, api_base, api_key, timeout=60, retry_max=3):
    """POST /v1/embeddings {model, input:[...]} -> list[list[float]].
    Retry 429/5xx с backoff 1/2/4. Секреты не логируются."""
    import requests
    url = api_base.rstrip("/") + "/embeddings"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    last_exc = None
    for attempt in range(retry_max + 1):
        try:
            r = requests.post(url, json={"model": model, "input": texts},
                              headers=headers, timeout=timeout)
            if r.status_code in (429, 500, 502, 503, 504) and attempt < retry_max:
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 401:
                raise RuntimeError("Неверный API-токен (проверьте config.json)")
            r.raise_for_status()
            data = r.json()["data"]
            return [d["embedding"] for d in data]
        except requests.exceptions.RequestException as e:
            last_exc = e
            if attempt < retry_max:
                time.sleep(2 ** attempt)
                continue
    raise RuntimeError(f"embeddings: запрос не выполнен: {last_exc}")


# ---------- инжест ----------
def ingest(files, api_base, api_key, store, model=DEFAULT_MODEL, dim=DEFAULT_DIM,
           batch=DEFAULT_BATCH, progress_cb=None):
    """Инжест файлов в RAG: чанки -> дедуп -> эмбеддинги батчами -> sqlite.
    Возвращает (inserted, skipped)."""
    settings = store.rag_settings()
    model = model or settings.get("model", DEFAULT_MODEL)
    dim = int(dim or settings.get("dim", DEFAULT_DIM))
    batch = int(batch or settings.get("embed_batch", DEFAULT_BATCH))

    pending = []
    skipped = 0
    for f in files:
        try:
            with open(f, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            skipped += 1
            continue
        for ch in chunk_text(text, f):
            if store.rag_exists(ch["sha256"]):
                skipped += 1
                continue
            pending.append(ch)

    inserted = 0
    for i in range(0, len(pending), batch):
        group = pending[i:i + batch]
        vecs = embed_batch([c["text"] for c in group], model, api_base, api_key)
        for c, v in zip(group, vecs):
            if len(v) != dim:
                # dim mismatch — пропускаем чанк
                continue
            store.rag_insert(c, to_float32_blob(v), dim, model)
            inserted += 1
        if progress_cb:
            progress_cb(done=min(i + batch, len(pending)), total=len(pending))
    return inserted, skipped


# ---------- поиск ----------
def search(query, api_base, api_key, store, top_k=5, min_score=0.20,
           source_like="", tags=None, rerank_enabled=False,
           rerank_model="bge-reranker-df"):
    """Поиск: эмбеддинг запроса -> brute-force косинус -> top_k.
    Опционально rerank /v1/rerank с fallback на косинусный порядок.
    Возвращает list[dict] с ключами source_file, heading, score, text."""
    settings = store.rag_settings()
    model = settings.get("model", DEFAULT_MODEL)
    dim = int(settings.get("dim", DEFAULT_DIM))
    top_k = min(top_k or settings.get("top_k", 5), 5)
    min_score = float(min_score if min_score is not None else settings.get("min_score", 0.20))

    if store.rag_count() == 0:
        return []

    # эмбеддинг запроса
    qvec = embed_batch([query], model, api_base, api_key)[0]
    qn = _norm(qvec)

    scored = []
    for row in store.rag_all(dim, source_like=source_like, tags=tags):
        try:
            v = from_float32_blob(row["embedding"], dim)
        except Exception:
            continue
        score = _dot(qvec, v) / (qn * _norm(v) + 1e-9)
        if score >= min_score:
            scored.append((score, row))

    scored.sort(key=lambda x: -x[0])
    top = scored[:top_k]

    # rerank (опционально) с fallback на косинус
    if rerank_enabled and top:
        try:
            import requests
            url = api_base.rstrip("/") + "/rerank"
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            rr = requests.post(url, json={
                "model": rerank_model,
                "query": query,
                "documents": [r["text"] for _, r in top],
            }, headers=headers, timeout=60)
            rr.raise_for_status()
            order = sorted(rr.json().get("results", []),
                           key=lambda x: -x.get("relevance_score", 0))
            top = [(top[i][0], top[i][1]) for i in
                   [o.get("index", i) for i, o in enumerate(order)]]
        except Exception:
            pass  # fallback: косинусный порядок уже есть

    return [{"source_file": r["source_file"], "heading": r["heading"],
             "score": round(s, 4), "text": r["text"][:2000]}
            for s, r in top]
