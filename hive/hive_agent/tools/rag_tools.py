# -*- coding: utf-8 -*-
"""hive_agent/tools/rag_tools.py — rag_search / embed_and_store.

Канон: f4469eda_s2v2_rag.md. Эмбеддинги — dfcloud /v1/embeddings (батчи 32,
retry 429), поиск — brute-force косинус, rerank — /v1/rerank с fallback на косинус.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import struct
import time

from .helpers import ok, err, clamp, http_post


# ---------- float32 BLOB ----------
def to_float32_blob(vec):
    return struct.pack(f"<{len(vec)}f", *vec)


def from_float32_blob(blob, dim):
    return struct.unpack(f"<{dim}f", blob)


def _norm(v):
    return math.sqrt(sum(x * x for x in v)) or 1e-9


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


# ---------- чанки ----------
def chunk_text(text: str, source_file: str, chunk_size=2000, overlap=200):
    """Режем по markdown-заголовкам/абзацам, склеиваем до chunk_size с overlap."""
    heading = None
    buf = []
    chunks = []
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

    for block_text, is_heading in blocks:
        if is_heading:
            heading = block_text.strip("# ").strip()
        if buf and len("\n\n".join(buf + [block_text])) > chunk_size:
            chunks.append({"source_file": source_file, "heading": heading,
                           "text": "\n\n".join(buf).strip(),
                           "sha256": hashlib.sha256(
                               "\n\n".join(buf).strip().encode("utf-8")).hexdigest()})
            tail = "\n\n".join(buf)[-overlap:]
            buf = [tail, block_text] if tail else [block_text]
        else:
            buf.append(block_text)
    if buf:
        t = "\n\n".join(buf).strip()
        if t:
            chunks.append({"source_file": source_file, "heading": heading, "text": t,
                           "sha256": hashlib.sha256(t.encode("utf-8")).hexdigest()})
    return chunks


def collect_files(workdirs, exts=(".md", ".txt")):
    for wd in workdirs:
        for root, dirs, files in os.walk(wd):
            dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "__pycache__")]
            for f in files:
                if f.lower().endswith(exts):
                    yield os.path.realpath(os.path.join(root, f))


# ---------- инструменты ----------
def rag_search(ctx, args: dict) -> str:
    try:
        query = args.get("query") or ""
        if not query:
            return err("не задан query")
        store = ctx["store"]
        if store.rag_count() == 0:
            return ok(results=[], message="RAG пуст, нажмите [Обновить RAG]")
        settings = store.rag_settings()
        top_k = clamp(args.get("top_k", settings.get("top_k", 5)), 1, 5, 5)
        min_score = float(args.get("min_score", settings.get("min_score", 0.20)))
        source_like = args.get("source_like")
        cfg = ctx["cfg"]
        #0.7.1(HR85a31beb N6): приоритет — выбор клиента (cfg) -> БД (store) -> дефолт
        api_base = (getattr(cfg, "rag_api_base", "") or settings.get("api_base")
                    or cfg.api_base)
        model = (getattr(cfg, "rag_model", "") or settings.get("model")
                 or "qwen3-embedding-8b-df")
        dim = int(settings.get("dim", 4096))
        try:
            data = http_post(api_base, cfg.api_key, "/embeddings",
                             {"model": model, "input": [query]}, timeout=60)
            qvec = data["data"][0]["embedding"]
        except Exception as ex:
            return err(f"RAG: эмбеддинг запроса не выполнен: {ex}")
        scored = []
        for row in store.rag_all(dim):
            if source_like and source_like not in row["source_file"]:
                continue
            try:
                v = from_float32_blob(row["embedding"], dim)
            except Exception:
                continue
            score = _dot(qvec, v) / (_norm(qvec) * _norm(v))
            if score >= min_score:
                scored.append((score, row))
        scored.sort(key=lambda x: -x[0])
        top = scored[:top_k]
        # rerank (опционально) с fallback на косинус
        if settings.get("rerank_enabled") and top:
            try:
                rr = http_post(api_base, cfg.api_key, "/rerank",
                               {"model": (getattr(cfg, "rerank_model", "")
                                          or settings.get("rerank_model")
                                          or "bge-reranker-df"),
                                "query": query,
                                "documents": [r["text"] for _, r in top]}, timeout=60)
                order = sorted(rr.get("results", []), key=lambda x: -x.get("relevance_score", 0))
                top = [(top[i][0], top[i][1]) for i in
                       [o.get("index", i) for i, o in enumerate(order)]]
            except Exception:
                pass  # fallback: косинусный порядок уже есть
        results = [{"source_file": r["source_file"], "heading": r["heading"],
                    "score": round(s, 4), "text": r["text"][:2000]}
                   for s, r in top]
        return ok(query=query, count=len(results), results=results)
    except Exception as ex:
        return err(f"rag_search: {type(ex).__name__}: {ex}")


def embed_and_store(ctx, args: dict) -> str:
    try:
        store = ctx["store"]
        cfg = ctx["cfg"]
        settings = store.rag_settings()
        #0.7.1: приоритет — выбор клиента (cfg) -> БД (store) -> дефолт
        model = (getattr(cfg, "rag_model", "") or settings.get("model")
                 or "qwen3-embedding-8b-df")
        dim = int(settings.get("dim", 4096))
        chunk_size = int(settings.get("chunk_size", 2000))
        overlap = int(settings.get("chunk_overlap", 200))
        batch = int(settings.get("embed_batch", 32))
        #0.7.1: приоритет — выбор клиента (cfg) -> БД (store) -> дефолт
        api_base = (getattr(cfg, "rag_api_base", "") or settings.get("api_base")
                    or cfg.api_base)

        chunks = []
        path = args.get("path")
        if path:
            from ..path_guard import PathGuard
            g = PathGuard(cfg.workdirs)
            p = g.resolve(path)
            if not p.is_file():
                return err(f"файл не найден: {p}")
            text = p.read_text(encoding="utf-8", errors="replace")
            if bool(args.get("reingest", False)):
                store.rag_delete_source(str(p))
            chunks = chunk_text(text, str(p), chunk_size, overlap)
        else:
            title = args.get("title") or ""
            content = args.get("content") or ""
            if not title or not content:
                return err("нужен path ИЛИ title+content")
            text = f"# {title}\n\n{content}"
            chunks = chunk_text(text, f"card://{title}", chunk_size, overlap)
            meta_tags = args.get("tags") or []
            for c in chunks:
                c["meta"] = {"tags": meta_tags}
        if not chunks:
            return err("нет чанков для инжеста (пустой текст?)")

        pending = [c for c in chunks if not store.rag_exists(c["sha256"])]
        inserted = 0
        for i in range(0, len(pending), batch):
            group = pending[i:i + batch]
            data = http_post(api_base, cfg.api_key, "/embeddings",
                             {"model": model, "input": [c["text"] for c in group]},
                             timeout=120)
            vecs = [d["embedding"] for d in data["data"]]
            for idx, (c, v) in enumerate(zip(group, vecs)):
                if len(v) != dim:
                    return err(f"dim mismatch: модель вернула {len(v)}, ожидалось {dim}")
                store.rag_insert(c, to_float32_blob(v), dim, model,
                                 chunk_index=i + idx, meta=c.get("meta"))
                inserted += 1
        return ok(inserted=inserted, skipped=len(chunks) - len(pending),
                  total_chunks=len(chunks))
    except Exception as ex:
        return err(f"embed_and_store: {type(ex).__name__}: {ex}")
