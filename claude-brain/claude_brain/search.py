"""Búsqueda híbrida (FTS5/BM25 + sinónimos + vectores opcionales) con salida compacta."""
from __future__ import annotations

import array
import json
import math
import re
import sqlite3
import time
import urllib.request
from typing import Any, Dict, List, Optional, Sequence

from . import db as dbm

STOPWORDS = set("""
a al algo ante como con contra cual cuando de del desde donde e el ella ellas ellos en entre era es esa ese eso esta
este esto fue ha hay la las le les lo los mas me mi mis muy no nos o para pero por que se sin sobre su sus te tu un
una uno unos y ya the of and or to in on for is are was with by at from an be this that it as
""".split())

RRF_K = 60


# ------------------------------------------------------------------ consulta

def terms_of(query: str) -> List[str]:
    out = []
    for t in re.findall(r"[\wñ][\wñ\-\.]*", dbm.fold(query)):
        t = t.strip(".-")
        if t and t not in STOPWORDS and (len(t) > 1 or t.isdigit()):
            out.append(t)
    return out


def _syn_map(cfg: Dict[str, Any]) -> Dict[str, List[str]]:
    m: Dict[str, set] = {}
    for key, values in cfg.get("synonyms", {}).items():
        group = {dbm.fold(key)} | {dbm.fold(v) for v in values}
        for word in group:
            m.setdefault(word, set()).update(group)
    return {k: sorted(v) for k, v in m.items()}


def _fts_term(term: str) -> str:
    parts = [p for p in re.split(r"[^\wñ]+", term) if p]
    if not parts:
        return ""
    phrase = " ".join(parts)
    return '"%s"*' % phrase if len(parts[-1]) >= 3 else '"%s"' % phrase


def fts_query(query: str, cfg: Dict[str, Any], mode: str = "and") -> str:
    syn = _syn_map(cfg)
    groups = []
    for t in terms_of(query):
        alts = [_fts_term(a) for a in ([t] + [s for s in syn.get(t, []) if s != t])]
        alts = [a for a in alts if a]
        if alts:
            groups.append("(" + " OR ".join(alts) + ")" if len(alts) > 1 else alts[0])
    return (" AND " if mode == "and" else " OR ").join(groups)


# ------------------------------------------------------------------ vectores (opcional)

def embed_texts(cfg: Dict[str, Any], texts: Sequence[str]) -> Optional[List[List[float]]]:
    emb = cfg.get("embeddings", {})
    if emb.get("backend") != "ollama" or not texts:
        return None
    url = emb.get("url", "http://127.0.0.1:11434").rstrip("/")
    if not re.match(r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$", url):
        raise RuntimeError("Por privacidad, los embeddings solo se calculan en local (127.0.0.1/localhost).")
    body = json.dumps({"model": emb.get("model", "nomic-embed-text"), "input": list(texts)}).encode()
    req = urllib.request.Request(url + "/api/embed", data=body, headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read())
    return data.get("embeddings")


def _pack(vec: Sequence[float]) -> bytes:
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return array.array("f", [x / norm for x in vec]).tobytes()


def _unpack(blob: bytes) -> array.array:
    a = array.array("f")
    a.frombytes(blob)
    return a


def embed_pending(conn: sqlite3.Connection, cfg: Dict[str, Any], batch: int = 32, log=print) -> int:
    """Calcula vectores para documentos y recuerdos que no los tienen (o cambiaron)."""
    model = cfg.get("embeddings", {}).get("model", "nomic-embed-text")
    rows = []
    for r in conn.execute("SELECT d.id, d.title || ' ' || coalesce(f.body,'') AS t FROM documents d "
                          "JOIN fts_docs f ON f.rowid=d.id WHERE d.status='active'"):
        rows.append(("doc", r["id"], r["t"][:2000]))
    for r in conn.execute("SELECT id, text FROM facts WHERE status='active'"):
        rows.append(("fact", r["id"], r["text"]))
    todo = []
    for itype, iid, text in rows:
        h = dbm.fold(text)[:2000]
        import hashlib
        ch = hashlib.sha256(h.encode()).hexdigest()
        cur = conn.execute("SELECT content_hash FROM vectors WHERE item_type=? AND item_id=? AND model=?",
                           (itype, iid, model)).fetchone()
        if not cur or cur["content_hash"] != ch:
            todo.append((itype, iid, text, ch))
    done = 0
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        vecs = embed_texts(cfg, [c[2] for c in chunk]) or []
        with dbm.transaction(conn):
            for (itype, iid, _, ch), vec in zip(chunk, vecs):
                conn.execute("INSERT OR REPLACE INTO vectors(item_type,item_id,model,dim,vec,content_hash) "
                             "VALUES (?,?,?,?,?,?)", (itype, iid, model, len(vec), _pack(vec), ch))
                done += 1
        if log:
            log("  vectores: %d/%d" % (done, len(todo)))
    return done


def _vector_ranks(conn, cfg, query: str, top: int = 50) -> Dict[tuple, int]:
    model = cfg.get("embeddings", {}).get("model", "nomic-embed-text")
    if cfg.get("embeddings", {}).get("backend") != "ollama":
        return {}
    if not conn.execute("SELECT 1 FROM vectors WHERE model=? LIMIT 1", (model,)).fetchone():
        return {}
    try:
        qv = embed_texts(cfg, [query])
    except Exception:
        return {}
    if not qv:
        return {}
    q = _unpack(_pack(qv[0]))
    scored = []
    for r in conn.execute("SELECT item_type, item_id, vec FROM vectors WHERE model=?", (model,)):
        v = _unpack(r["vec"])
        if len(v) == len(q):
            scored.append((sum(a * b for a, b in zip(q, v)), (r["item_type"], r["item_id"])))
    scored.sort(reverse=True)
    return {key: rank for rank, (_, key) in enumerate(scored[:top])}


# ------------------------------------------------------------------ búsqueda

def _recency(date_str: Optional[str]) -> float:
    if not date_str:
        return 0.8
    try:
        ts = time.mktime(time.strptime(date_str[:10], "%Y-%m-%d"))
    except ValueError:
        return 0.8
    age_days = max(0.0, (time.time() - ts) / 86400.0)
    return 0.6 + 0.4 * math.exp(-age_days / 180.0)


def _marks(n: int) -> str:
    return ",".join("?" * n)


def _fts_rows(conn, table: str, join_sql: str, where: str, params: list, expr: str, rank_expr: str,
              cols: str, limit: int) -> List[sqlite3.Row]:
    if dbm.fts_enabled(conn):
        sql = ("SELECT %s, %s AS rank FROM %s JOIN %s WHERE %s MATCH ? AND %s ORDER BY rank LIMIT ?"
               % (cols, rank_expr, table, join_sql, table, where))
        try:
            return conn.execute(sql, [expr] + params + [limit]).fetchall()
        except sqlite3.OperationalError:
            return []
    return []


def _like_rows(conn, table, join_sql, where, params, terms, text_cols, cols, limit):
    if not terms:
        return []
    conds = " AND ".join("(" + " OR ".join("lower(%s) LIKE ?" % c for c in text_cols) + ")" for _ in terms)
    like = [("%" + t + "%") for t in terms for _ in text_cols]
    sql = "SELECT %s, 0 AS rank FROM %s JOIN %s WHERE %s AND %s LIMIT ?" % (cols, table, join_sql, conds, where)
    return conn.execute(sql, like + params + [limit]).fetchall()


def search(conn: sqlite3.Connection, cfg: Dict[str, Any], query: str, scopes: List[str],
           types: Sequence[str] = ("doc", "fact", "entity"), limit: int = 8,
           include_inactive: bool = False, modes: Sequence[str] = ("and", "or")) -> List[Dict[str, Any]]:
    fused: Dict[tuple, Dict[str, Any]] = {}
    smarks = _marks(len(scopes))

    state = {"mode": "and", "offset": 0}

    def add(key, rank, payload, weight):
        if state["mode"] == "or" and key in fused:
            return  # ya puntuado en la pasada estricta (AND)
        entry = fused.setdefault(key, dict(payload, score=0.0, weight=weight))
        entry["score"] += 1.0 / (RRF_K + rank + state["offset"])

    for mode in modes:
        state["mode"] = mode
        state["offset"] = 0 if mode == "and" else 30  # resultados parciales (OR) puntúan menos
        expr = fts_query(query, cfg, mode)
        if not expr:
            break
        terms = terms_of(query)
        if "doc" in types:
            where = "d.scope IN (%s)" % smarks + ("" if include_inactive else " AND d.status='active' AND d.dup_of IS NULL")
            cols = ("d.id, d.title, d.uri, d.scope, d.doc_date, d.status, d.content_mode, d.dup_of, "
                    + ("snippet(fts_docs, 2, '«', '»', '…', 14) AS snip" if dbm.fts_enabled(conn) else "substr(fts_docs.body,1,160) AS snip"))
            rows = _fts_rows(conn, "fts_docs", "documents d ON d.id=fts_docs.rowid", where, list(scopes), expr,
                             "bm25(fts_docs, 6.0, 2.0, 1.0)", cols, 60) or \
                _like_rows(conn, "fts_docs", "documents d ON d.id=fts_docs.rowid", where, list(scopes), terms,
                           ["fts_docs.title", "fts_docs.uri", "fts_docs.body"], cols, 60)
            for rank, r in enumerate(rows):
                add(("doc", r["id"]), rank, {"type": "doc", **dict(r)}, 1.0 * _recency(r["doc_date"]))
        if "fact" in types:
            where = "f.scope IN (%s)" % smarks + ("" if include_inactive else " AND f.status='active'")
            cols = "f.id, f.uid, f.kind, f.text, f.scope, f.source, f.source_date, f.recorded_at, f.confidence, f.provisional, f.status, f.origin"
            rows = _fts_rows(conn, "fts_facts", "facts f ON f.id=fts_facts.rowid", where, list(scopes), expr,
                             "bm25(fts_facts)", cols, 60) or \
                _like_rows(conn, "fts_facts", "facts f ON f.id=fts_facts.rowid", where, list(scopes), terms,
                           ["fts_facts.text", "fts_facts.tags"], cols, 60)
            for rank, r in enumerate(rows):
                w = 0.9 * float(r["confidence"]) * _recency(r["source_date"] or r["recorded_at"])
                add(("fact", r["id"]), rank, {"type": "fact", **dict(r)}, w)
        if "entity" in types:
            where = "e.scope IN (%s)" % smarks
            cols = "e.id, e.type AS etype, e.name, e.scope, e.aliases"
            rows = _fts_rows(conn, "fts_entities", "entities e ON e.id=fts_entities.rowid", where, list(scopes),
                             expr, "bm25(fts_entities)", cols, 30) or \
                _like_rows(conn, "fts_entities", "entities e ON e.id=fts_entities.rowid", where, list(scopes),
                           terms, ["fts_entities.name", "fts_entities.aliases"], cols, 30)
            for rank, r in enumerate(rows):
                add(("entity", r["id"]), rank, {"type": "entity", **dict(r)}, 0.95)
        if len(fused) >= limit:
            break

    # Vectores (si están configurados): se fusionan por rango recíproco, respetando ámbitos.
    state["mode"], state["offset"] = "vec", 0
    for (itype, iid), rank in _vector_ranks(conn, cfg, query).items():
        if itype not in types:
            continue
        if itype == "doc":
            r = conn.execute("SELECT id, title, uri, scope, doc_date, status, content_mode, dup_of, "
                             "'' AS snip FROM documents WHERE id=?", (iid,)).fetchone()
            ok = r and r["scope"] in scopes and (include_inactive or (r["status"] == "active" and r["dup_of"] is None))
            if ok:
                add(("doc", iid), rank, {"type": "doc", **dict(r)}, _recency(r["doc_date"]))
        else:
            r = conn.execute("SELECT id, uid, kind, text, scope, source, source_date, recorded_at, confidence, "
                             "provisional, status FROM facts WHERE id=?", (iid,)).fetchone()
            if r and r["scope"] in scopes and (include_inactive or r["status"] == "active"):
                add(("fact", iid), rank, {"type": "fact", **dict(r)},
                    0.9 * float(r["confidence"]) * _recency(r["source_date"] or r["recorded_at"]))

    results = sorted(fused.values(), key=lambda e: e["score"] * e["weight"], reverse=True)
    return results[:limit]


def other_scope_counts(conn, cfg, query: str, exclude: List[str]) -> Dict[str, int]:
    """Cuántas coincidencias hay en ámbitos NO consultados (sin mostrar contenido)."""
    expr = fts_query(query, cfg, "and")
    if not expr or not dbm.fts_enabled(conn):
        return {}
    marks = _marks(len(exclude) + 1)
    params = list(exclude) + ["private"]
    out: Dict[str, int] = {}
    q1 = ("SELECT d.scope, count(*) n FROM fts_docs JOIN documents d ON d.id=fts_docs.rowid WHERE fts_docs MATCH ? "
          "AND d.status='active' AND d.scope NOT IN (%s) GROUP BY d.scope" % marks)
    q2 = ("SELECT f.scope, count(*) n FROM fts_facts JOIN facts f ON f.id=fts_facts.rowid WHERE fts_facts MATCH ? "
          "AND f.status='active' AND f.scope NOT IN (%s) GROUP BY f.scope" % marks)
    for q in (q1, q2):
        try:
            for r in conn.execute(q, [expr] + params):
                out[r["scope"]] = out.get(r["scope"], 0) + r["n"]
        except sqlite3.OperationalError:
            pass
    return out


# ------------------------------------------------------------------ formato

def _short(text: str, n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def format_hit(h: Dict[str, Any], me: Optional[str] = None) -> str:
    if h["type"] == "doc":
        flags = []
        if h.get("status") != "active":
            flags.append(h.get("status"))
        if h.get("dup_of"):
            flags.append("dup de D%s" % h["dup_of"])
        if h.get("content_mode") == "metadata":
            flags.append("solo metadatos")
        extra = (" (%s)" % ", ".join(flags)) if flags else ""
        snip = _short(h.get("snip") or "", 150)
        return "D%s [%s] %s %s%s%s\n    → %s" % (h["id"], h["scope"], h.get("doc_date") or "", _short(h["title"], 80),
                                             extra, (" — " + snip) if snip else "", h["uri"])
    if h["type"] == "fact":
        prov = " PROVISIONAL" if h.get("provisional") else ""
        if h.get("origin") and me and h["origin"] != me:
            prov += " ·desde %s" % str(h["origin"]).split(":")[0]  # procedencia: otro equipo/entorno
        st = "" if h.get("status") == "active" else " (%s)" % h["status"]
        date = h.get("source_date") or (h.get("recorded_at") or "")[:10]
        return "F%s [%s] %s %s c=%.2f%s%s — %s (fuente: %s)" % (
            h["id"], h["scope"], h["kind"], date, h["confidence"], prov, st, _short(h["text"], 220),
            _short(h["source"], 90))
    aliases = json.loads(h.get("aliases") or "[]")
    return "E%s [%s] %s: %s%s" % (h["id"], h["scope"], h["etype"], h["name"],
                                   (" (alias: %s)" % ", ".join(aliases[:4])) if aliases else "")
