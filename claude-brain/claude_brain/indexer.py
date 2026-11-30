"""Sincronización incremental: nuevos, modificados, movidos, desaparecidos y duplicados.

Nunca escribe en la fuente. Un fallo en un archivo no aborta la fuente; un fallo en una fuente
no aborta las demás. Cada lote se confirma en una transacción (consistencia ante cortes).
"""
from __future__ import annotations

import json
import sqlite3
import traceback
from typing import Any, Dict, List, Optional

from . import db as dbm
from . import extract, privacy
from .adapters import Item, get_adapter

BATCH = 200


def _entity_id(conn: sqlite3.Connection, etype: str, name: str, scope: str, source: str) -> int:
    norm = dbm.norm_name(name)
    row = conn.execute("SELECT id FROM entities WHERE scope=? AND type=? AND norm=?", (scope, etype, norm)).fetchone()
    if row:
        return int(row["id"])
    ts = dbm.now_iso()
    cur = conn.execute(
        "INSERT INTO entities(type,name,norm,scope,source,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
        (etype, name, norm, scope, source, ts, ts))
    dbm.fts_put(conn, "fts_entities", cur.lastrowid, {"name": name, "aliases": ""})
    return int(cur.lastrowid)


def link_entities(conn: sqlite3.Connection, item_type: str, item_id: int, scope: str, text: str) -> None:
    """Vincula entidades conocidas (del mismo ámbito o 'shared') que aparecen en el texto."""
    folded = " " + dbm.norm_name(text) + " "
    rows = conn.execute("SELECT id, norm, aliases FROM entities WHERE scope IN (?, 'shared')", (scope,)).fetchall()
    for row in rows:
        names = [row["norm"]] + [dbm.norm_name(a) for a in json.loads(row["aliases"] or "[]")]
        if any(n and len(n) >= 3 and (" %s " % n) in folded for n in names):
            conn.execute("INSERT OR IGNORE INTO mentions(entity_id,item_type,item_id) VALUES (?,?,?)",
                         (row["id"], item_type, item_id))


class SyncStats(dict):
    def bump(self, key: str, n: int = 1) -> None:
        self[key] = self.get(key, 0) + n


def sync_source(conn: sqlite3.Connection, cfg: Dict[str, Any], source: Dict[str, Any],
                dry_run: bool = False, log=None) -> SyncStats:
    stats = SyncStats()
    name, scope = source["name"], source["scope"]
    adapter = get_adapter(source, cfg)
    problem = adapter.check()
    started = dbm.now_iso()
    run_id = None
    if not dry_run:
        run_id = conn.execute("INSERT INTO sync_runs(source,started_at,status) VALUES (?,?, 'running')",
                              (name, started)).lastrowid
    if problem:
        stats["error"] = problem
        if run_id:
            conn.execute("UPDATE sync_runs SET finished_at=?, status='error', error=? WHERE id=?",
                         (dbm.now_iso(), problem, run_id))
            conn.execute("UPDATE sources SET last_status=? WHERE name=?", ("error: " + problem, name))
        return stats

    existing = {r["uri"]: r for r in conn.execute("SELECT * FROM documents WHERE source=?", (name,))}
    seen: set = set()
    pending_new: List[Item] = []
    hashes: Dict[str, Optional[str]] = {}
    default_mode = source.get("content", "excerpt")
    max_hash = int(cfg.get("max_hash_mb", 200))
    ts = dbm.now_iso()

    def content_hash(item: Item) -> Optional[str]:
        if item.sha256:
            return item.sha256
        if item.local_path:
            try:
                return extract.sha256_file(item.local_path, max_hash)[0]
            except OSError:
                return None
        return None

    def write_doc(item: Item, doc_id: Optional[int], sha: Optional[str]) -> int:
        mode = item.content_mode or default_mode
        iscope = item.scope or scope
        body = ""
        if mode == "excerpt" and item.text is not None:
            try:
                body = item.text() or ""
            except Exception:  # extractor roto en un archivo concreto: se indexan solo metadatos
                stats.bump("extract_errors")
                body = ""
            body, _ = privacy.redact(body)
        if privacy.find_secrets(item.title):
            item.title = "[título con posible secreto omitido]"
        fields = dict(source=name, uri=item.uri, title=item.title, scope=iscope, sha256=sha, size=item.size,
                      mtime=item.mtime, mime=item.mime, doc_date=item.doc_date, status="active",
                      content_mode=mode, meta=dbm.dumps(dict(item.meta, version=item.version)),
                      last_seen=ts, updated_at=ts)
        if doc_id is None:
            fields["first_seen"] = ts
            cols = ", ".join(fields)
            doc_id = conn.execute("INSERT INTO documents(%s) VALUES (%s)" % (cols, ", ".join("?" * len(fields))),
                                  list(fields.values())).lastrowid
        else:
            sets = ", ".join("%s=?" % k for k in fields)
            conn.execute("UPDATE documents SET %s WHERE id=?" % sets, list(fields.values()) + [doc_id])
        dbm.fts_put(conn, "fts_docs", doc_id, {"title": item.title, "uri": item.uri, "body": body})
        for ent in item.entities:
            eid = _entity_id(conn, ent["type"], ent["name"], iscope, name)
            conn.execute("INSERT OR IGNORE INTO mentions(entity_id,item_type,item_id) VALUES (?,?,?)",
                         (eid, "doc", doc_id))
            if ent.get("rel") and ent.get("to"):
                to_id = _entity_id(conn, "business", ent["to"], iscope, name)
                conn.execute("INSERT OR IGNORE INTO relations(src,rel,dst,scope,source,confidence,created_at) "
                             "VALUES (?,?,?,?,?,?,?)", (eid, ent["rel"], to_id, iscope, item.uri, 0.9, ts))
        link_entities(conn, "doc", doc_id, iscope, item.title + " " + body[:1500])
        return int(doc_id)

    def history(doc_id: int, event: str, **kw: Any) -> None:
        conn.execute("INSERT INTO document_history(doc_id,event,old_uri,new_uri,old_sha,new_sha,at) "
                     "VALUES (?,?,?,?,?,?,?)", (doc_id, event, kw.get("old_uri"), kw.get("new_uri"),
                                                kw.get("old_sha"), kw.get("new_sha"), ts))

    def mark_dup(doc_id: int, sha: Optional[str]) -> None:
        if not sha or sha.startswith("icloud-stub"):
            return
        # Solo dentro del mismo ámbito: un duplicado entre ámbitos no debe ocultar el documento
        # a quien no puede leer el otro ámbito (se listan con `brain dups --cross`).
        row = conn.execute("SELECT id FROM documents WHERE sha256=? AND status='active' AND id<>? AND scope="
                           "(SELECT scope FROM documents WHERE id=?) ORDER BY first_seen, id LIMIT 1",
                           (sha, doc_id, doc_id)).fetchone()
        dup = int(row["id"]) if row else None
        cur = conn.execute("SELECT dup_of FROM documents WHERE id=?", (doc_id,)).fetchone()
        if cur and cur["dup_of"] != dup:
            conn.execute("UPDATE documents SET dup_of=? WHERE id=?", (dup, doc_id))
            if dup:
                stats.bump("duplicates")
                history(doc_id, "duplicate", new_sha=sha)

    pending = 0
    if not dry_run:
        conn.execute("BEGIN IMMEDIATE")
    try:
        for item in adapter.items():
            try:
                seen.add(item.uri)
                old = existing.get(item.uri)
                if old is not None:
                    old_meta = json.loads(old["meta"] or "{}")
                    same = (old["size"] == item.size and old["mtime"] == item.mtime
                            and (item.version is None or old_meta.get("version") == item.version))
                    if same and old["status"] == "active" and (item.scope or scope) != old["scope"]:
                        same = False  # cambió la regla de ámbito: se reescribe para no dejarlo en el ámbito viejo
                        stats.bump("rescoped")
                    if same and old["status"] == "active":
                        stats.bump("unchanged")
                        if not dry_run:
                            conn.execute("UPDATE documents SET last_seen=? WHERE id=?", (ts, old["id"]))
                        continue
                    sha = content_hash(item)
                    if old["status"] == "missing":
                        stats.bump("restored")
                    elif sha == old["sha256"] and old["sha256"]:
                        stats.bump("touched")
                    else:
                        stats.bump("modified")
                    if not dry_run:
                        write_doc(item, int(old["id"]), sha)
                        if old["status"] == "missing":
                            history(int(old["id"]), "restored", new_uri=item.uri, new_sha=sha)
                        elif sha != old["sha256"]:
                            history(int(old["id"]), "modified", old_sha=old["sha256"], new_sha=sha)
                        mark_dup(int(old["id"]), sha)
                else:
                    hashes[item.uri] = content_hash(item)
                    pending_new.append(item)
                pending += 1
                if not dry_run and pending >= BATCH:
                    conn.execute("COMMIT")
                    conn.execute("BEGIN IMMEDIATE")
                    pending = 0
            except Exception as exc:  # un archivo problemático no detiene la fuente
                stats.bump("item_errors")
                if log:
                    log("  ! %s: %s" % (item.uri, exc))

        missing = {uri: row for uri, row in existing.items() if uri not in seen and row["status"] == "active"}
        by_sha: Dict[str, List[sqlite3.Row]] = {}
        for row in missing.values():
            if row["sha256"]:
                by_sha.setdefault(row["sha256"], []).append(row)
        for item in pending_new:
            sha = hashes.get(item.uri)
            moved_from = by_sha.get(sha or "", [])
            if moved_from:
                row = moved_from.pop(0)
                missing.pop(row["uri"], None)
                stats.bump("moved")
                if not dry_run:
                    write_doc(item, int(row["id"]), sha)
                    history(int(row["id"]), "moved", old_uri=row["uri"], new_uri=item.uri, new_sha=sha)
                continue
            stats.bump("new")
            if not dry_run:
                doc_id = write_doc(item, None, sha)
                history(doc_id, "new", new_uri=item.uri, new_sha=sha)
                mark_dup(doc_id, sha)
        for row in missing.values():
            stats.bump("missing")
            if not dry_run:
                conn.execute("UPDATE documents SET status='missing', updated_at=? WHERE id=?", (ts, row["id"]))
                history(int(row["id"]), "missing", old_uri=row["uri"])
                # Los duplicados que apuntaban a este pasan a apuntar al siguiente original vivo.
                for dep in conn.execute("SELECT id, sha256 FROM documents WHERE dup_of=?", (row["id"],)).fetchall():
                    conn.execute("UPDATE documents SET dup_of=NULL WHERE id=?", (dep["id"],))
                    mark_dup(int(dep["id"]), dep["sha256"])
        if not dry_run:
            # Coherencia: un duplicado solo puede apuntar a un original vivo del mismo ámbito.
            for dep in conn.execute(
                    "SELECT d.id, d.sha256 FROM documents d LEFT JOIN documents o ON o.id=d.dup_of "
                    "WHERE d.source=? AND d.dup_of IS NOT NULL AND (o.id IS NULL OR o.scope<>d.scope "
                    "OR o.status<>'active')", (name,)).fetchall():
                conn.execute("UPDATE documents SET dup_of=NULL WHERE id=?", (dep["id"],))
                mark_dup(int(dep["id"]), dep["sha256"])
            conn.execute("UPDATE sources SET last_sync=?, last_status='ok' WHERE name=?", (ts, name))
            conn.execute("UPDATE sync_runs SET finished_at=?, status='ok', stats=? WHERE id=?",
                         (dbm.now_iso(), dbm.dumps(stats), run_id))
            conn.execute("COMMIT")
    except Exception as exc:
        if not dry_run:
            conn.execute("ROLLBACK")
            conn.execute("UPDATE sync_runs SET finished_at=?, status='error', error=? WHERE id=?",
                         (dbm.now_iso(), "%s\n%s" % (exc, traceback.format_exc()[-1500:]), run_id))
            conn.execute("UPDATE sources SET last_status=? WHERE name=?", ("error: %s" % exc, name))
        stats["error"] = str(exc)
    return stats


def register_source(conn: sqlite3.Connection, source: Dict[str, Any]) -> None:
    conn.execute("INSERT INTO sources(name,kind,root,scope,authorized_at) VALUES (?,?,?,?,?) "
                 "ON CONFLICT(name) DO UPDATE SET kind=excluded.kind, root=excluded.root, scope=excluded.scope",
                 (source["name"], source["kind"], source.get("root", ""), source["scope"],
                  source.get("authorized_at") or dbm.now_iso()))


def sync_all(conn, cfg, only: Optional[str] = None, dry_run: bool = False, log=print) -> Dict[str, SyncStats]:
    results = {}
    for source in cfg.get("sources", []):
        if only and source["name"] != only:
            continue
        if not source.get("enabled", True):
            continue
        register_source(conn, source)
        results[source["name"]] = sync_source(conn, cfg, source, dry_run=dry_run, log=log)
    return results

