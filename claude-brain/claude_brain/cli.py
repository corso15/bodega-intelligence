"""CLI `brain`. Salida compacta pensada para gastar pocos tokens."""
from __future__ import annotations

import argparse
import re
import json
import os
import shutil
import subprocess
import sys
import time
from typing import List, Optional

from . import __version__
from . import backup as bk
from . import claude_integration as ci
from . import config as cf
from . import db as dbm
from . import indexer, memory
from . import search as se

EXIT_USAGE, EXIT_REFUSED = 2, 3


def _out(msg: str = "") -> None:
    print(msg)


def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


class Ctx:
    def __init__(self) -> None:
        self.home = cf.brain_home()
        self.cfg = cf.load_config(self.home)
        self._conn = None

    @property
    def conn(self):
        if self._conn is None:
            self._conn = dbm.connect(self.home)
        return self._conn

    def context_scope(self, explicit: Optional[str] = None) -> str:
        return explicit or cf.scope_for_cwd(self.cfg)

    def scopes_for_read(self, requested: List[str], allow_cross: bool) -> List[str]:
        context = self.context_scope()
        readable = cf.readable_scopes(self.cfg, context)
        if not requested:
            return readable
        out = []
        for s in requested:
            if s in readable or not cf.is_confidential(self.cfg, s) or allow_cross:
                out.append(s)
            else:
                raise PermissionError(
                    "El ámbito %s es confidencial y no pertenece al contexto actual (%s). Pide permiso al "
                    "usuario y repite con --allow-cross." % (s, context))
        return out


# ------------------------------------------------------------------ comandos

def cmd_init(ctx: Ctx, a) -> int:
    os.makedirs(ctx.home, mode=0o700, exist_ok=True)
    os.chmod(ctx.home, 0o700)
    os.makedirs(os.path.join(ctx.home, "inbox"), exist_ok=True)
    if not os.path.exists(cf.config_path(ctx.home)):
        cfg = cf.load_config(ctx.home)
        cfg["sources"].append({"name": "claude-memory", "kind": "claude-memory", "scope": "shared",
                               "roots": [], "enabled": True, "authorized_at": dbm.now_iso(),
                               "note": "Memorias existentes de Claude Code (solo lectura)"})
        cf.save_config(cfg, ctx.home)
        ctx.cfg = cfg
        _out("Configuración creada en %s" % cf.config_path(ctx.home))
    ctx.conn
    _out("Índice listo: %s (FTS5: %s)" % (dbm.db_path(ctx.home), "sí" if dbm.fts_enabled(ctx.conn) else "no, búsqueda LIKE"))
    return 0


def cmd_status(ctx: Ctx, a) -> int:
    c = ctx.conn
    q = lambda sql, *p: c.execute(sql, p).fetchone()[0]  # noqa: E731
    _out("claude-brain %s · %s" % (__version__, ctx.home))
    _out("Contexto: %s (lee: %s)" % (ctx.context_scope(), ", ".join(cf.readable_scopes(ctx.cfg, ctx.context_scope()))))
    _out("Documentos: %d activos · %d desaparecidos · %d duplicados" % (
        q("SELECT count(*) FROM documents WHERE status='active'"), q("SELECT count(*) FROM documents WHERE status='missing'"),
        q("SELECT count(*) FROM documents WHERE dup_of IS NOT NULL AND status='active'")))
    _out("Recuerdos: %d activos · %d corregidos · %d retirados · Entidades: %d · Relaciones: %d" % (
        q("SELECT count(*) FROM facts WHERE status='active'"), q("SELECT count(*) FROM facts WHERE status='superseded'"),
        q("SELECT count(*) FROM facts WHERE status='retracted'"), q("SELECT count(*) FROM entities"),
        q("SELECT count(*) FROM relations")))
    backups = bk.list_backups(ctx.home)
    _out("Copias: %d (última: %s) · Vectores: %d" % (len(backups), os.path.basename(backups[-1]) if backups else "ninguna",
                                                      q("SELECT count(*) FROM vectors")))
    return cmd_sources(ctx, a)


def cmd_sources(ctx: Ctx, a) -> int:
    rows = {r["name"]: r for r in ctx.conn.execute("SELECT * FROM sources")}
    if not ctx.cfg["sources"]:
        _out("Sin fuentes. Añade una con `brain source add`.")
    for s in ctx.cfg["sources"]:
        r = rows.get(s["name"])
        n = ctx.conn.execute("SELECT count(*) FROM documents WHERE source=? AND status='active'", (s["name"],)).fetchone()[0]
        _out("- %s [%s] %s → %s · %s · %d docs · última: %s %s" % (
            s["name"], s["kind"], s.get("root") or ",".join(s.get("repos", [])) or "", s["scope"],
            "activa" if s.get("enabled", True) else "desactivada", n,
            (r["last_sync"] if r else None) or "nunca", ("(" + r["last_status"] + ")") if r and r["last_status"] else ""))
    return 0


def cmd_source_add(ctx: Ctx, a) -> int:
    from .adapters import ADAPTERS
    if a.kind not in ADAPTERS:
        _err("Tipo desconocido. Disponibles: %s" % ", ".join(sorted(ADAPTERS)))
        return EXIT_USAGE
    root = a.root or ""
    if a.kind not in ("github", "claude-memory") and not root:
        _err("Falta la ruta/archivo de la fuente.")
        return EXIT_USAGE
    if root and a.kind not in ("icloud",):
        root = os.path.abspath(os.path.expanduser(root))
    name = a.name or (a.kind + ":" + (os.path.basename(root.rstrip("/")) or ",".join(a.repo or [])))
    if cf.find_source(ctx.cfg, name):
        _err("Ya existe una fuente llamada %s." % name)
        return EXIT_USAGE
    if a.scope not in ctx.cfg["scopes"]:
        _err("Ámbito desconocido: %s. Créalo con `brain scope add`." % a.scope)
        return EXIT_USAGE
    src = {"name": name, "kind": a.kind, "root": root, "scope": a.scope, "enabled": True,
           "authorized_at": dbm.now_iso(), "content": a.content}
    if a.exclude:
        src["exclude"] = a.exclude
    if a.repo:
        src["repos"] = a.repo
    if a.engine:
        src["engine"] = a.engine
    if a.dsn_env:
        src["dsn_env"] = a.dsn_env
    if a.rules:
        with open(os.path.expanduser(a.rules), encoding="utf-8") as fh:
            src.update(json.load(fh))  # scope_rules / path_entities
    ctx.cfg["sources"].append(src)
    cf.save_config(ctx.cfg, ctx.home)
    indexer.register_source(ctx.conn, src)
    _out("Fuente %s autorizada y registrada (%s → %s). Ejecuta `brain sync --source %s`." % (name, a.kind, a.scope, name))
    return 0


def cmd_source_toggle(ctx: Ctx, a) -> int:
    src = cf.find_source(ctx.cfg, a.name)
    if not src:
        _err("No existe la fuente %s" % a.name)
        return EXIT_USAGE
    if a.action == "remove":
        ctx.cfg["sources"] = [s for s in ctx.cfg["sources"] if s["name"] != a.name]
        if a.purge_index:
            with dbm.transaction(ctx.conn):
                ids = [r[0] for r in ctx.conn.execute("SELECT id FROM documents WHERE source=?", (a.name,))]
                for i in ids:
                    ctx.conn.execute("DELETE FROM fts_docs WHERE rowid=?", (i,))
                    ctx.conn.execute("DELETE FROM mentions WHERE item_type='doc' AND item_id=?", (i,))
                    ctx.conn.execute("DELETE FROM vectors WHERE item_type='doc' AND item_id=?", (i,))
                    ctx.conn.execute("UPDATE documents SET dup_of=NULL WHERE dup_of=?", (i,))
                ctx.conn.execute("DELETE FROM documents WHERE source=?", (a.name,))
            _out("Índice de %s eliminado (%d entradas). Los originales no se tocan." % (a.name, len(ids)))
    else:
        src["enabled"] = a.action == "enable"
    cf.save_config(ctx.cfg, ctx.home)
    _out("Fuente %s: %s" % (a.name, a.action))
    return 0


def cmd_sync(ctx: Ctx, a) -> int:
    log = (lambda m: None) if a.quiet else _out
    try:
        with dbm.file_lock(ctx.home):
            if not a.dry_run:
                bk.maybe_auto_backup(ctx.conn, ctx.home, float(ctx.cfg.get("auto_backup_hours", 20)),
                                     int(ctx.cfg.get("backups_keep", 20)))
            results = indexer.sync_all(ctx.conn, ctx.cfg, only=a.source, dry_run=a.dry_run, log=log)
    except RuntimeError as exc:
        _err(str(exc))
        return 1
    if not results:
        log("No hay fuentes activas%s." % (" con ese nombre" if a.source else ""))
    bad = 0
    for name, st in results.items():
        err = st.pop("error", None)
        summary = ", ".join("%s=%d" % kv for kv in sorted(st.items())) or "sin cambios"
        log("%s%s: %s%s" % ("[simulación] " if a.dry_run else "", name, summary, (" · ERROR: " + err) if err else ""))
        bad += 1 if err else 0
    return 1 if bad else 0


def _print_hits(hits, me=None) -> None:
    for h in hits:
        _out(se.format_hit(h, me))


def cmd_search(ctx: Ctx, a) -> int:
    try:
        scopes = ctx.scopes_for_read(a.scope or [], a.allow_cross)
    except PermissionError as exc:
        _err(str(exc))
        return EXIT_REFUSED
    types = a.type or ["doc", "fact", "entity"]
    hits = se.search(ctx.conn, ctx.cfg, a.query, scopes, types=types, limit=a.n, include_inactive=a.all)
    if a.json:
        _out(json.dumps(hits, ensure_ascii=False, default=str))
        return 0
    if not hits:
        _out("Sin resultados en %s." % ", ".join(scopes))
    _print_hits(hits, memory.device_id(ctx.home))
    others = se.other_scope_counts(ctx.conn, ctx.cfg, a.query, scopes)
    if others:
        _out("· También hay coincidencias en ámbitos no consultados: %s. Son confidenciales: pide permiso antes de "
             "usar --scope <ámbito> --allow-cross." % ", ".join("%s (%d)" % kv for kv in sorted(others.items())))
    return 0


def _check_scope_access(ctx: Ctx, scope: str, allow_cross: bool) -> None:
    ctx.scopes_for_read([scope], allow_cross)


def cmd_get(ctx: Ctx, a) -> int:
    ref = a.id.strip()
    kind, num = ref[0].upper(), ref[1:]
    c = ctx.conn
    try:
        if kind == "D":
            r = c.execute("SELECT * FROM documents WHERE id=?", (int(num),)).fetchone()
            if not r:
                raise LookupError
            _check_scope_access(ctx, r["scope"], a.allow_cross)
            meta = json.loads(r["meta"] or "{}")
            _out("D%s [%s] %s · estado=%s · %s" % (r["id"], r["scope"], r["title"], r["status"], r["mime"] or ""))
            _out("Original: %s" % r["uri"])
            _out("Fuente: %s · sha256=%s · tamaño=%s · fecha=%s · visto %s → %s%s" % (
                r["source"], (r["sha256"] or "")[:16], r["size"], r["doc_date"], r["first_seen"], r["last_seen"],
                (" · duplicado de D%s" % r["dup_of"]) if r["dup_of"] else ""))
            if meta.get("icloud"):
                _out("iCloud: %s (ábrelo en Finder para descargarlo; claude-brain no lo descarga)" % meta["icloud"])
            dups = c.execute("SELECT id, uri FROM documents WHERE dup_of=? AND status='active'", (r["id"],)).fetchall()
            for d in dups:
                _out("  copia idéntica: D%s %s" % (d["id"], d["uri"]))
            ents = c.execute("SELECT e.id, e.type, e.name FROM mentions m JOIN entities e ON e.id=m.entity_id "
                             "WHERE m.item_type='doc' AND m.item_id=?", (r["id"],)).fetchall()
            if ents:
                _out("Entidades: " + ", ".join("E%s %s" % (e["id"], e["name"]) for e in ents))
            body = c.execute("SELECT body FROM fts_docs WHERE rowid=?", (r["id"],)).fetchone()
            if body and body[0]:
                text = body[0] if a.full else body[0][:600]
                _out("Extracto%s:\n%s" % ("" if a.full else " (600 car.; --full para más)", text))
            _out("Recuerda: el extracto es orientativo; para cifras abre el original.")
        elif kind == "F":
            r = memory.resolve_fact(c, num)
            _check_scope_access(ctx, r["scope"], a.allow_cross)
            _out(se.format_hit(dict(r, type="fact")))
            _out("uid=%s · registrado %s · verificado %s%s" % (r["uid"], r["recorded_at"], r["verified_at"],
                                                             (" · corrige a %s" % r["supersedes"]) if r["supersedes"] else ""))
            for h in c.execute("SELECT event, detail, at FROM fact_history WHERE fact_uid=? ORDER BY id", (r["uid"],)):
                _out("  %s %s %s" % (h["at"], h["event"], h["detail"] or ""))
            newer = c.execute("SELECT id FROM facts WHERE supersedes=?", (r["uid"],)).fetchall()
            for n in newer:
                _out("  corregido por F%s" % n["id"])
        elif kind == "E":
            return cmd_related(ctx, argparse.Namespace(name=None, id=int(num), allow_cross=a.allow_cross))
        else:
            raise LookupError
    except PermissionError as exc:
        _err(str(exc))
        return EXIT_REFUSED
    except (LookupError, ValueError, memory.MemoryError_):
        _err("No encontrado: %s (usa D<n>, F<n> o E<n>)" % ref)
        return 1
    return 0


def cmd_related(ctx: Ctx, a) -> int:
    c = ctx.conn
    readable = cf.readable_scopes(ctx.cfg, ctx.context_scope())
    if getattr(a, "id", None):
        rows = c.execute("SELECT * FROM entities WHERE id=?", (a.id,)).fetchall()
    else:
        norm = dbm.norm_name(a.name)
        rows = [r for r in c.execute("SELECT * FROM entities") if r["norm"] == norm
                or norm in {dbm.norm_name(x) for x in json.loads(r["aliases"] or "[]")}]
    if not rows:
        _out("Entidad no encontrada.")
        return 1
    hidden = sorted({r["scope"] for r in rows if r["scope"] not in readable and not a.allow_cross})
    for e in rows:
        if e["scope"] not in readable and not a.allow_cross:
            continue
        aliases = json.loads(e["aliases"] or "[]")
        _out("E%s [%s] %s: %s%s" % (e["id"], e["scope"], e["type"], e["name"],
                                     (" (alias: %s)" % ", ".join(aliases)) if aliases else ""))
        attrs = json.loads(e["attrs"] or "{}")
        if attrs:
            _out("  " + ", ".join("%s=%s" % kv for kv in attrs.items()))
        for r in c.execute("SELECT r.rel, b.name, b.id, b.scope, r.source FROM relations r JOIN entities b ON b.id=r.dst "
                           "WHERE r.src=? LIMIT 20", (e["id"],)):
            _out("  → %s E%s %s [%s]" % (r["rel"], r["id"], r["name"], r["scope"]))
        for r in c.execute("SELECT r.rel, a.name, a.id, a.scope FROM relations r JOIN entities a ON a.id=r.src "
                           "WHERE r.dst=? LIMIT 20", (e["id"],)):
            _out("  ← %s E%s %s [%s]" % (r["rel"], r["id"], r["name"], r["scope"]))
        nd = c.execute("SELECT count(*) FROM mentions WHERE entity_id=? AND item_type='doc'", (e["id"],)).fetchone()[0]
        nf = c.execute("SELECT count(*) FROM mentions WHERE entity_id=? AND item_type='fact'", (e["id"],)).fetchone()[0]
        _out("  menciones: %d documentos, %d recuerdos (brain search \"%s\")" % (nd, nf, e["name"]))
    if hidden:
        _out("· Existe también en ámbitos confidenciales: %s (contenido no mostrado; requiere permiso)." % ", ".join(hidden))
    return 0


def cmd_brief(ctx: Ctx, a) -> int:
    c = ctx.conn
    scope = ctx.context_scope(a.scope)
    try:
        scopes = ctx.scopes_for_read([scope] if a.scope else [], a.allow_cross)
    except PermissionError as exc:
        _err(str(exc))
        return EXIT_REFUSED
    if a.scope:
        scopes = cf.readable_scopes(ctx.cfg, scope)
    m = ",".join("?" * len(scopes))
    title = ctx.cfg["scopes"].get(scope, {}).get("title", scope)
    _out("# %s [%s] · lee: %s" % (title, scope, ", ".join(scopes)))
    srcs = [s for s in ctx.cfg["sources"] if s["scope"] in scopes]
    _out("Fuentes: " + ("; ".join("%s (%s)" % (s["name"], s["kind"]) for s in srcs) or "ninguna"))
    nd = c.execute("SELECT count(*) FROM documents WHERE status='active' AND scope IN (%s)" % m, scopes).fetchone()[0]
    _out("Documentos indexados: %d" % nd)
    for kind, label, n in (("correction", "Correcciones", 6), ("decision", "Decisiones", 10),
                           ("preference", "Preferencias", 8), ("fact", "Hechos recientes", 8)):
        rows = c.execute("SELECT * FROM facts WHERE status='active' AND kind=? AND scope IN (%s) "
                         "ORDER BY coalesce(source_date, recorded_at) DESC, id DESC LIMIT ?" % m,
                         [kind] + scopes + [n]).fetchall()
        if rows:
            _out("## %s" % label)
            for r in rows:
                _out(se.format_hit(dict(r, type="fact")))
    ents = c.execute("SELECT e.id, e.type, e.name, e.scope, count(m.item_id) n FROM entities e LEFT JOIN mentions m "
                     "ON m.entity_id=e.id WHERE e.scope IN (%s) GROUP BY e.id ORDER BY n DESC LIMIT 10" % m, scopes).fetchall()
    if ents:
        _out("## Entidades principales")
        _out(" · ".join("E%s %s (%s, %d)" % (e["id"], e["name"], e["type"], e["n"]) for e in ents))
    return 0


def _parse_scope_for_write(ctx: Ctx, scope: Optional[str], allow_cross: bool) -> str:
    context = ctx.context_scope()
    scope = scope or context
    if scope not in ctx.cfg["scopes"]:
        raise memory.MemoryError_("Ámbito desconocido: %s" % scope)
    if scope not in cf.readable_scopes(ctx.cfg, context) and cf.is_confidential(ctx.cfg, scope) and not allow_cross:
        raise PermissionError("Escribir en %s desde %s requiere permiso del usuario (--allow-cross)." % (scope, context))
    return scope


def cmd_remember(ctx: Ctx, a) -> int:
    try:
        scope = _parse_scope_for_write(ctx, a.scope, a.allow_cross)
        state, uid, warnings = memory.remember(
            ctx.conn, ctx.home, text=a.text, kind=a.kind, scope=scope, source=a.source, source_date=a.date,
            confidence=a.confidence, provisional=a.provisional, entities=a.entity or [], supersedes=a.supersedes,
            tags=a.tag or [])
    except PermissionError as exc:
        _err(str(exc))
        return EXIT_REFUSED
    except memory.MemoryError_ as exc:
        _err(str(exc))
        return EXIT_REFUSED
    fid = ctx.conn.execute("SELECT id FROM facts WHERE uid=?", (uid,)).fetchone()[0]
    _out("%s F%s [%s]%s" % ("Guardado" if state == "created" else "Ya existía; reconfirmado", fid, scope,
                            ("" if not warnings else " · " + " · ".join(warnings))))
    return 0


def cmd_forget(ctx: Ctx, a) -> int:
    try:
        r = memory.resolve_fact(ctx.conn, a.id)
        _check_scope_access(ctx, r["scope"], a.allow_cross)
        memory.forget(ctx.conn, ctx.home, a.id, a.reason)
    except (memory.MemoryError_, PermissionError) as exc:
        _err(str(exc))
        return EXIT_REFUSED
    _out("Retirado %s (queda en el historial; `brain purge` para borrarlo del todo)." % a.id)
    return 0


def cmd_verify(ctx: Ctx, a) -> int:
    try:
        r = memory.resolve_fact(ctx.conn, a.id)
        _check_scope_access(ctx, r["scope"], a.allow_cross)
        memory.verify(ctx.conn, ctx.home, a.id, a.source)
    except (memory.MemoryError_, PermissionError) as exc:
        _err(str(exc))
        return EXIT_REFUSED
    _out("Verificado %s contra %s" % (a.id, a.source))
    return 0


def cmd_purge(ctx: Ctx, a) -> int:
    if not a.yes:
        _err("Borrado definitivo: repite con --yes. Se hará copia previa (pre-purge).")
        return EXIT_USAGE
    try:
        uid = bk.purge_fact(ctx.conn, ctx.home, a.id)
    except memory.MemoryError_ as exc:
        _err(str(exc))
        return 1
    _out("Purgado %s del índice, del diario y de las copias." % uid)
    return 0


def cmd_entity(ctx: Ctx, a) -> int:
    if a.action == "list":
        scopes = cf.readable_scopes(ctx.cfg, ctx.context_scope())
        m = ",".join("?" * len(scopes))
        params = list(scopes)
        sql = "SELECT * FROM entities WHERE scope IN (%s)" % m
        if a.type:
            sql += " AND type=?"
            params.append(a.type)
        for e in ctx.conn.execute(sql + " ORDER BY type, name LIMIT ?", params + [a.n]):
            _out("E%s [%s] %s: %s" % (e["id"], e["scope"], e["type"], e["name"]))
        return 0
    try:
        scope = _parse_scope_for_write(ctx, a.scope, a.allow_cross)
        attrs = dict(kv.split("=", 1) for kv in (a.attr or []))
        eid = memory.add_entity(ctx.conn, ctx.home, name=a.name, etype=a.type or "concept", scope=scope,
                                aliases=a.alias or [], attrs=attrs, source=a.source)
    except (memory.MemoryError_, PermissionError, ValueError) as exc:
        _err(str(exc))
        return EXIT_REFUSED
    _out("Entidad E%s [%s] %s" % (eid, scope, a.name))
    return 0


def cmd_relate(ctx: Ctx, a) -> int:
    try:
        scope = _parse_scope_for_write(ctx, a.scope, a.allow_cross)
        memory.relate(ctx.conn, ctx.home, src=a.src, rel=a.rel, dst=a.dst, scope=scope, source=a.source,
                      confidence=a.confidence)
    except (memory.MemoryError_, PermissionError) as exc:
        _err(str(exc))
        return EXIT_REFUSED
    _out("Relación guardada: %s —%s→ %s [%s]" % (a.src, a.rel, a.dst, scope))
    return 0


def cmd_dups(ctx: Ctx, a) -> int:
    scopes = cf.readable_scopes(ctx.cfg, ctx.context_scope())
    m = ",".join("?" * len(scopes))
    if a.cross:
        # Mismo contenido (SHA-256) en ámbitos distintos, p. ej. la misma factura en carpetas de dos locales.
        rows = ctx.conn.execute(
            "SELECT sha256, group_concat(DISTINCT scope) scopes, count(*) n FROM documents WHERE status='active' "
            "AND sha256 IS NOT NULL AND sha256 NOT LIKE 'icloud-stub%' GROUP BY sha256 "
            "HAVING count(DISTINCT scope) > 1 LIMIT ?", (a.n,)).fetchall()
        for r in rows:
            _out("sha %s… en %s" % (r["sha256"][:12], r["scopes"]))
            for d in ctx.conn.execute("SELECT id, scope, uri FROM documents WHERE sha256=? AND status='active'",
                                      (r["sha256"],)):
                _out("  D%s [%s] %s" % (d["id"], d["scope"], d["uri"] if d["scope"] in scopes else "(ámbito no legible)"))
        if not rows:
            _out("Sin duplicados entre ámbitos.")
        return 0
    rows = ctx.conn.execute("SELECT o.id oid, o.uri ouri, d.id did, d.uri duri, o.scope FROM documents d "
                            "JOIN documents o ON o.id=d.dup_of WHERE d.status='active' AND d.scope IN (%s) "
                            "ORDER BY o.id LIMIT ?" % m, scopes + [a.n]).fetchall()
    last = None
    for r in rows:
        if r["oid"] != last:
            _out("D%s [%s] %s" % (r["oid"], r["scope"], r["ouri"]))
            last = r["oid"]
        _out("  = D%s %s" % (r["did"], r["duri"]))
    if not rows:
        _out("Sin duplicados exactos en %s." % ", ".join(scopes))
    return 0


def cmd_history(ctx: Ctx, a) -> int:
    ref = a.ref
    c = ctx.conn
    if ref.upper().startswith("D") and ref[1:].isdigit():
        doc = c.execute("SELECT id, scope FROM documents WHERE id=?", (int(ref[1:]),)).fetchone()
    else:
        doc = c.execute("SELECT id, scope FROM documents WHERE uri=? ORDER BY id DESC", (os.path.abspath(os.path.expanduser(ref)),)).fetchone()
    if not doc:
        _out("Sin historial.")
        return 1
    try:
        _check_scope_access(ctx, doc["scope"], a.allow_cross)
    except PermissionError as exc:
        _err(str(exc))
        return EXIT_REFUSED
    for h in c.execute("SELECT * FROM document_history WHERE doc_id=? ORDER BY id", (doc["id"],)):
        detail = " ".join(x for x in (h["old_uri"] and "de " + h["old_uri"], h["new_uri"] and "a " + h["new_uri"],
                                      h["new_sha"] and "sha " + h["new_sha"][:12]) if x)
        _out("%s %s %s" % (h["at"], h["event"], detail))
    return 0


def cmd_scope(ctx: Ctx, a) -> int:
    if a.action == "list":
        for name, s in sorted(ctx.cfg["scopes"].items()):
            _out("- %s: %s%s%s" % (name, s.get("title", ""), " (confidencial)" if s.get("confidential", True) else "",
                                   (" · lee " + ", ".join(s.get("reads", []))) if s.get("reads") else ""))
        for p in ctx.cfg.get("projects", []):
            _out("  carpeta %s → %s" % (p["match"], p["scope"]))
        return 0
    cf.ensure_scope(ctx.cfg, a.name, a.title or a.name, not a.public)
    if a.reads:
        reads = ctx.cfg["scopes"][a.name].setdefault("reads", [])
        for r in a.reads:
            if r not in reads:
                reads.append(r)
    cf.save_config(ctx.cfg, ctx.home)
    _out("Ámbito %s guardado." % a.name)
    return 0


def cmd_project(ctx: Ctx, a) -> int:
    if a.scope not in ctx.cfg["scopes"]:
        _err("Ámbito desconocido: %s" % a.scope)
        return EXIT_USAGE
    match = os.path.abspath(os.path.expanduser(a.path))
    ctx.cfg.setdefault("projects", [])
    ctx.cfg["projects"] = [p for p in ctx.cfg["projects"] if p["match"] != match] + [{"match": match, "scope": a.scope}]
    cf.save_config(ctx.cfg, ctx.home)
    _out("Carpeta %s → %s" % (match, a.scope))
    return 0


def cmd_context(ctx: Ctx, a) -> int:
    s = ctx.context_scope()
    _out("Ámbito actual: %s · lectura sin permiso: %s" % (s, ", ".join(cf.readable_scopes(ctx.cfg, s))))
    return 0


def cmd_backup(ctx: Ctx, a) -> int:
    _out("Copia creada: %s" % bk.make_backup(ctx.conn, ctx.home, "manual", int(ctx.cfg.get("backups_keep", 20))))
    return 0


def cmd_restore(ctx: Ctx, a) -> int:
    if ctx._conn:
        ctx._conn.close()
        ctx._conn = None
    try:
        bk.restore(ctx.home, os.path.expanduser(a.file))
    except RuntimeError as exc:
        _err(str(exc))
        return 1
    n = memory.replay(ctx.conn, ctx.home)
    _out("Restaurada %s; reaplicados %d eventos del diario (los recuerdos posteriores a la copia se conservan)." % (a.file, n))
    return 0


def cmd_check(ctx: Ctx, a) -> int:
    ok, msg = bk.integrity(dbm.db_path(ctx.home)) if os.path.exists(dbm.db_path(ctx.home)) else (False, "no existe")
    jok, jmsg = bk.check_journal(ctx.home)
    _out("Base: %s · Diario: %s" % (msg, jmsg))
    if ok:
        c = ctx.conn
        nj = 0
        jp = memory.journal_path(ctx.home)
        if os.path.exists(jp):
            nj = sum(1 for line in open(jp, encoding="utf-8") if '"op": "remember"' in line)
        nf = c.execute("SELECT count(*) FROM facts").fetchone()[0]
        _out("Recuerdos en diario: %d · en base: %d%s" % (nj, nf, "" if nj == nf else " → ejecuta `brain recover` o `brain rebuild`"))
        if nj != nf:
            ok = False
    if not ok and a.repair:
        if ctx._conn:
            ctx._conn.close()
            ctx._conn = None
        if bk.integrity(dbm.db_path(ctx.home))[0]:
            _out("Reaplicando diario: %d eventos" % memory.replay(dbm.connect(ctx.home), ctx.home))
        else:
            _out(bk.recover(ctx.home))
        return 0
    return 0 if ok and jok else 1


def cmd_recover(ctx: Ctx, a) -> int:
    if ctx._conn:
        ctx._conn.close()
        ctx._conn = None
    _out(bk.recover(ctx.home))
    return 0


def cmd_rebuild(ctx: Ctx, a) -> int:
    if ctx._conn:
        ctx._conn.close()
        ctx._conn = None
    _out(bk.rebuild(ctx.home))
    return 0


def cmd_export(ctx: Ctx, a) -> int:
    _out("Exportadas %d filas a %s" % (bk.export_jsonl(ctx.conn, os.path.expanduser(a.file)), a.file))
    return 0


def cmd_import(ctx: Ctx, a) -> int:
    """Importa recuerdos/entidades/relaciones (formato de `brain export` o semillas)."""
    n, skipped = 0, 0
    with open(os.path.expanduser(a.file), encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            rec = json.loads(line)
            scope = rec.get("scope") or ctx.context_scope()
            if scope not in ctx.cfg["scopes"]:
                cf.ensure_scope(ctx.cfg, scope, rec.get("scope_title", scope), rec.get("confidential", True))
                cf.save_config(ctx.cfg, ctx.home)
            try:
                if rec.get("kind") == "entity":
                    memory.add_entity(ctx.conn, ctx.home, name=rec["name"], etype=rec.get("type", "concept"), scope=scope,
                                      aliases=json.loads(rec["aliases"]) if isinstance(rec.get("aliases"), str) else rec.get("aliases", []),
                                      attrs=json.loads(rec["attrs"]) if isinstance(rec.get("attrs"), str) else rec.get("attrs", {}),
                                      source=rec.get("source"))
                elif rec.get("kind") == "relation":
                    memory.relate(ctx.conn, ctx.home, src=rec["src"], rel=rec["rel"], dst=rec["dst"], scope=scope,
                                  source=rec.get("source"), confidence=float(rec.get("confidence", 0.8)),
                                  dst_scope=rec.get("dst_scope"))
                else:
                    if rec.get("status", "active") != "active":
                        skipped += 1
                        continue
                    memory.remember(ctx.conn, ctx.home, text=rec["text"], kind=rec.get("kind", "fact") if rec.get("kind") in memory.KINDS else "fact",
                                    scope=scope, source=rec["source"], source_date=rec.get("source_date"),
                                    confidence=float(rec.get("confidence", 0.8)), provisional=bool(rec.get("provisional")),
                                    entities=rec.get("entities", []),
                                    tags=json.loads(rec["tags"]) if isinstance(rec.get("tags"), str) else rec.get("tags", []))
                n += 1
            except memory.MemoryError_ as exc:
                skipped += 1
                _err("  omitido: %s" % exc)
    _out("Importados %d · omitidos %d" % (n, skipped))
    return 0


def cmd_embed(ctx: Ctx, a) -> int:
    if ctx.cfg.get("embeddings", {}).get("backend") != "ollama":
        _out("Vectores desactivados. Para activarlos: instala Ollama, `ollama pull nomic-embed-text` y pon "
             "\"embeddings\": {\"backend\": \"ollama\"} en config.json. La búsqueda FTS funciona sin ellos.")
        return 0
    try:
        n = se.embed_pending(ctx.conn, ctx.cfg, log=None if a.quiet else _out)
    except Exception as exc:
        _err("No se pudieron calcular vectores (¿Ollama en marcha?): %s" % exc)
        return 1
    _out("Vectores actualizados: %d" % n)
    return 0


def cmd_install_claude(ctx: Ctx, a) -> int:
    claude_dir = os.path.expanduser(a.claude_dir)
    brain_cmd = a.brain_cmd or (shutil.which("brain") and "brain") or os.path.join(ctx.home, "bin", "brain")
    fn = ci.uninstall if a.uninstall else ci.install
    kwargs = {} if a.uninstall else {"hooks": a.hooks, "permissions": a.permissions}
    for line in fn(claude_dir, ctx.home, brain_cmd, **kwargs):
        _out("- " + line)
    return 0


def _hook_input() -> dict:
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        data = sys.stdin.read()
        return json.loads(data) if data.strip() else {}
    except (ValueError, OSError):
        return {}


def _spawn(args: List[str]) -> None:
    with open(os.path.join(ctx_home(), "sync.log"), "a") as logf:
        subprocess.Popen([sys.executable, "-m", "claude_brain"] + args, stdout=logf, stderr=logf,
                         stdin=subprocess.DEVNULL, start_new_session=True,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def ctx_home() -> str:
    return cf.brain_home()


def _hook_session_start(ctx: Ctx) -> None:
    from . import remote
    scope = ctx.context_scope()
    remote_note = ""
    if remote.configured(ctx.cfg):
        try:
            st = remote.pull(ctx.conn, ctx.home, ctx.cfg)
            remote_note = " · remoto: +%d" % st["applied"]
        except remote.Offline:
            remote_note = " · remoto sin conexión: caché local"
        except remote.RemoteError as exc:
            remote_note = " · remoto: %s" % str(exc)[:80]
        n = remote.pending(ctx.home, ctx.cfg)
        if n:
            remote_note += " (%d pendientes de enviar)" % n
            _spawn(["remote", "push", "--quiet"])
    scopes = cf.readable_scopes(ctx.cfg, scope)
    m = ",".join("?" * len(scopes))
    nf = ctx.conn.execute("SELECT count(*) FROM facts WHERE status='active' AND scope IN (%s)" % m, scopes).fetchone()[0]
    nd = ctx.conn.execute("SELECT count(*) FROM documents WHERE status='active' AND scope IN (%s)" % m, scopes).fetchone()[0]
    nc = len(memory.conflicts(ctx.conn, scopes))
    try:
        from . import digest
        npend = len(digest.audit(ctx.conn, scopes)["pendientes"])
    except Exception:
        npend = 0
    if npend:
        remote_note += " · %d documentos clave sin convertir en conocimiento (`brain digest`)" % npend
    _out("claude-brain: ámbito %s · %d recuerdos · %d documentos%s%s. Consulta con `brain search`/`brain brief` "
         "cuando sea relevante." % (scope, nf, nd, remote_note, (" · %d conflictos (`brain conflicts`)" % nc) if nc else ""))
    last = ctx.conn.execute("SELECT max(started_at) FROM sync_runs").fetchone()[0]
    hours = float(ctx.cfg.get("hook_sync_hours", 6))
    stale = not last or (time.time() - dbm.to_epoch(last)) > hours * 3600
    if stale and any(s.get("enabled", True) for s in ctx.cfg.get("sources", [])):
        _spawn(["sync", "--quiet"])


def _hook_prompt(ctx: Ctx, data: dict) -> None:
    """UserPromptSubmit: inyecta como mucho 3 recuerdos muy pertinentes (coincidencia estricta)."""
    prompt = (data.get("prompt") or "")[:2000]
    terms = se.terms_of(prompt)
    if len(terms) < 2 or not ctx.cfg.get("hooks", {}).get("prompt_recall", True):
        return
    scopes = cf.readable_scopes(ctx.cfg, ctx.context_scope())
    hits = []
    # Pasada estricta por pares de términos significativos: evita inyectar ruido.
    strong = [t for t in terms if len(t) >= 4][:8]
    seen = set()
    for i in range(len(strong)):
        for j in range(i + 1, len(strong)):
            for h in se.search(ctx.conn, ctx.cfg, "%s %s" % (strong[i], strong[j]), scopes, types=("fact",),
                               limit=2, modes=("and",)):
                if h["id"] not in seen:
                    seen.add(h["id"])
                    hits.append(h)
            if len(hits) >= 3:
                break
        if len(hits) >= 3:
            break
    if hits:
        _out("Memoria relevante (claude-brain; verificar con el original antes de usar cifras):")
        for h in hits[:3]:
            _out(se.format_hit(h)[:260])


def _hook_stop(ctx: Ctx, data: dict) -> None:
    """Stop: recuerda registrar lo verificado (una sola vez por turno largo) y envía la cola."""
    from . import remote
    cfgh = ctx.cfg.get("hooks", {})
    if not data.get("stop_hook_active") and cfgh.get("stop_reminder", True):
        tools, remembered, changed = _turn_activity(data.get("transcript_path"))
        if tools >= int(cfgh.get("stop_min_tools", 8)) and changed and not remembered:
            print(json.dumps({"decision": "block", "reason": (
                "claude-brain: antes de terminar, si en esta tarea se han VERIFICADO decisiones, correcciones, "
                "hechos o preferencias duraderos, regístralos con `brain remember` (una línea, fuente, fecha, "
                "confianza; nada sensible). Si no hay nada nuevo y verificable, termina sin más.")}))
            return
    if remote.configured(ctx.cfg) and remote.pending(ctx.home, ctx.cfg):
        _spawn(["remote", "push", "--quiet"])


def _turn_activity(path) -> tuple:
    """(nº de herramientas, ¿se guardó memoria?, ¿hubo cambios?) desde el último mensaje del usuario."""
    tools, remembered, changed = 0, False, False
    if not path or not os.path.exists(path):
        return tools, remembered, changed
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()[-400:]
    except OSError:
        return tools, remembered, changed
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        msg = rec.get("message") or {}
        content = msg.get("content")
        if rec.get("type") == "user" and isinstance(content, str):
            tools, remembered, changed = 0, False, False  # nuevo turno del usuario
            continue
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "tool_use":
                    tools += 1
                    blob = json.dumps(part.get("input", {}), ensure_ascii=False)
                    if "brain remember" in blob or part.get("name", "").endswith("memory_remember"):
                        remembered = True
                    if part.get("name") in ("Edit", "Write", "NotebookEdit") or "git commit" in blob:
                        changed = True
    return tools, remembered, changed


def cmd_hook(ctx: Ctx, a) -> int:
    """Hooks de Claude Code. Nunca bloquean la sesión por un error propio."""
    try:
        if not os.path.exists(dbm.db_path(ctx.home)):
            return 0
        if a.event == "session-start":
            _hook_session_start(ctx)
        elif a.event == "prompt":
            _hook_prompt(ctx, _hook_input())
        elif a.event == "stop":
            _hook_stop(ctx, _hook_input())
    except Exception:
        return 0
    return 0


def cmd_remote(ctx: Ctx, a) -> int:
    from . import remote
    log = (lambda m: None) if getattr(a, "quiet", False) else _out
    if a.action == "configure":
        r = dict(ctx.cfg.get("remote") or {})
        for key in ("url", "key", "token"):
            if getattr(a, key, None):
                r[key] = getattr(a, key).rstrip("/") if key == "url" else getattr(a, key)
        if a.exclude_scope:
            r["exclude_scopes"] = a.exclude_scope
        if r.get("key", "").startswith("sb_secret") or "service_role" in r.get("key", ""):
            _err("Esa es una clave secreta de servicio: no se guarda. Usa la clave publicable (sb_publishable_…).")
            return EXIT_REFUSED
        ctx.cfg["remote"] = r
        cf.save_config(ctx.cfg, ctx.home)
        _out("Remoto configurado: %s (token: %s)" % (r.get("url"), r.get("token", "file")))
        return 0
    try:
        if a.action == "enroll":
            res = remote.enroll(ctx.home, ctx.cfg, a.code)
            _out("Alta correcta: cliente %s · lee %s · escribe %s" % (res["client"], ", ".join(res["read_scopes"]),
                                                                     ", ".join(res["write_scopes"])))
        elif a.action == "status":
            st = remote.load_state(ctx.home)
            who = remote.rpc(ctx.home, ctx.cfg, "brain_whoami", {})
            _out("Cliente %s · lee %s · escribe %s" % (who["client"], ", ".join(who["read_scopes"]), ", ".join(who["write_scopes"])))
            _out("Equipo %s · cursor %s/%s · pendientes %d · rechazados %d" % (
                memory.device_id(ctx.home), st.get("pull_seq", 0), who["head"], remote.pending(ctx.home, ctx.cfg),
                len(st.get("rejected", {}))))
        elif a.action in ("push", "pull", "sync"):
            with dbm.file_lock(ctx.home + "/remote"):
                fn = {"push": remote.push, "pull": remote.pull, "sync": remote.sync}[a.action]
                res = fn(ctx.conn, ctx.home, ctx.cfg)
            log(json.dumps(res, ensure_ascii=False))
        elif a.action == "search":
            hits = remote.rpc(ctx.home, ctx.cfg, "brain_search", {"q": a.query, "lim": a.n})
            for h in hits:
                _out("R[%s] %s %s c=%.2f%s — %s (fuente: %s · %s)" % (
                    h["scope"], h["kind"], h.get("source_date") or "", h["confidence"],
                    " PROVISIONAL" if h.get("provisional") else "", h["text"][:220], h["source"][:80], h["origin"]))
            if not hits:
                _out("Sin resultados remotos.")
    except remote.Offline as exc:
        _err("%s Se trabaja con la caché local; los cambios se enviarán después (%d pendientes)." % (
            exc, remote.pending(ctx.home, ctx.cfg)))
        return 0 if getattr(a, "quiet", False) else 4
    except (remote.RemoteError, RuntimeError) as exc:
        _err(str(exc))
        return 1
    return 0


def cmd_conflicts(ctx: Ctx, a) -> int:
    scopes = cf.readable_scopes(ctx.cfg, ctx.context_scope())
    groups = memory.conflicts(ctx.conn, scopes)
    if not groups:
        _out("Sin conflictos.")
    for g in groups:
        _out("Corrigen a la vez a %s:" % g[0]["supersedes"])
        for r in g:
            _out("  " + se.format_hit(dict(r, type="fact")) + " · origen %s" % (r["origin"] or "?"))
        _out("  → resuelve con `brain resolve F<elegido>`")
    return 0


def cmd_resolve(ctx: Ctx, a) -> int:
    try:
        keep = memory.resolve_fact(ctx.conn, a.id)
        _check_scope_access(ctx, keep["scope"], a.allow_cross)
        rivals = ctx.conn.execute("SELECT uid, id FROM facts WHERE supersedes=? AND status='active' AND uid<>?",
                                  (keep["supersedes"], keep["uid"])).fetchall() if keep["supersedes"] else []
        for r in rivals:
            memory.forget(ctx.conn, ctx.home, r["uid"], "conflicto resuelto a favor de F%s" % keep["id"])
    except (memory.MemoryError_, PermissionError) as exc:
        _err(str(exc))
        return EXIT_REFUSED
    _out("Conflicto resuelto: se mantiene F%s, retirados %d." % (keep["id"], len(rivals)) if rivals else "No había conflicto.")
    return 0


def cmd_digest(ctx: Ctx, a) -> int:
    """Documentos clave indexados que aún no se han convertido en conocimiento recuperable."""
    from . import digest
    if a.done:
        for ref in a.done:
            try:
                digest.mark(ctx.conn, int(ref.lstrip("Dd")))
            except (LookupError, ValueError):
                _err("No existe %s" % ref)
                return 1
        _out("Marcados como revisados: %s" % ", ".join(a.done))
        return 0
    scopes = cf.readable_scopes(ctx.cfg, ctx.context_scope())
    if a.all_scopes:
        scopes = sorted({r[0] for r in ctx.conn.execute("SELECT DISTINCT scope FROM documents")} - {"private"})
    r = digest.audit(ctx.conn, scopes)
    _out("Documentos %d · clave %d (promovidos %d, revisados %d, pendientes %d) · operativos %d · otros %d · "
         "recuerdos activos %d [%s]" % (r["total"], r["clave"], r["promovidos"], r["revisados"], len(r["pendientes"]),
                                        r["operativo"], r["otro"], r["recuerdos"], ", ".join(scopes)))
    for d in r["pendientes"][:a.n]:
        _out("D%s [%s] %s → %s" % (d["id"], d["scope"], (d["updated_at"] or "")[:10], d["uri"]))
    if r["pendientes"]:
        _out("Convierte lo verificable con `brain remember … --source <ruta>` (cita la ruta) o marca con "
             "`brain digest --done D<n>` si no aporta conocimiento.")
    return 0


def cmd_mcp(ctx: Ctx, a) -> int:
    from . import mcp_server
    return mcp_server.serve()


def cmd_profile(ctx: Ctx, a) -> int:
    """Aplica un perfil (ámbitos, carpetas de proyecto y fuentes). Solo añade fuentes cuya ruta existe.

    Ejecutarlo es la autorización expresa de esas fuentes; con --dry-run solo muestra lo que haría.
    """
    with open(os.path.expanduser(a.file), encoding="utf-8") as fh:
        prof = json.load(fh)
    cfg = ctx.cfg
    for name, sc in prof.get("scopes", {}).items():
        if name not in cfg["scopes"]:
            _out("ámbito + %s" % name)
            cfg["scopes"][name] = sc
    for rule in prof.get("projects", []):
        if rule not in cfg.setdefault("projects", []):
            _out("carpeta→ámbito + %s → %s" % (rule["match"], rule["scope"]))
            cfg["projects"].append(rule)
    for src in prof.get("sources", []):
        src = dict(src)
        candidates = src.pop("root_candidates", None) or [src.get("root", "")]
        root = None
        for cand in candidates:
            path = cand if src["kind"] == "icloud" else os.path.expanduser(cand)
            probe = os.path.join(os.path.expanduser("~/Library/Mobile Documents/com~apple~CloudDocs"), cand) \
                if src["kind"] == "icloud" else path
            if os.path.exists(probe):
                root = path
                break
        if src["kind"] == "claude-memory":
            existing = cf.find_source(cfg, src["name"])
            roots = [os.path.expanduser(r) for r in src.get("roots", []) if os.path.exists(os.path.expanduser(r))]
            if existing is not None:
                existing["roots"] = sorted(set(existing.get("roots", [])) | set(roots))
                _out("fuente %s: raíces %s" % (src["name"], ", ".join(existing["roots"]) or "-"))
                continue
            src["roots"] = roots
            root = ""
        if root is None:
            _out("omitida %s: no existe ninguna de %s" % (src["name"], ", ".join(candidates)))
            continue
        if cf.find_source(cfg, src["name"]):
            _out("ya existe %s" % src["name"])
            continue
        src.update(root=root if src["kind"] == "icloud" else (os.path.abspath(root) if root else ""),
                   enabled=True, authorized_at=dbm.now_iso())
        cfg["sources"].append(src)
        _out("fuente + %s [%s] %s → %s" % (src["name"], src["kind"], root, src["scope"]))
    if a.dry_run:
        _out("(simulación: no se ha guardado nada)")
        return 0
    cf.save_config(cfg, ctx.home)
    for src in cfg["sources"]:
        indexer.register_source(ctx.conn, src)
    if prof.get("seed") and not a.no_seed:
        seed = prof["seed"]
        if not os.path.isabs(seed):
            seed = os.path.join(os.path.dirname(os.path.abspath(os.path.expanduser(a.file))), seed)
        if os.path.exists(seed):
            cmd_import(ctx, argparse.Namespace(file=seed))
    _out("Perfil aplicado. Siguiente paso: `brain sync --dry-run` y luego `brain sync`.")
    return 0


def _known_projects() -> List[str]:
    """Proyectos que Claude Code ya conoce (~/.claude.json y ~/.claude/projects) y repos Git habituales."""
    home = os.path.expanduser("~")
    found = []
    try:
        with open(os.path.join(home, ".claude.json"), encoding="utf-8") as fh:
            found += list((json.load(fh).get("projects") or {}).keys())
    except (OSError, ValueError):
        pass
    proj_dir = os.path.join(home, ".claude", "projects")
    if os.path.isdir(proj_dir):
        for enc in os.listdir(proj_dir):
            # La codificación sustituye '/' y '.' por '-': se prueba contra carpetas reales.
            for base in (home, "/home/user", "/Users"):
                if not os.path.isdir(base):
                    continue
                for root, dirs, _ in os.walk(base):
                    depth = root[len(base):].count(os.sep)
                    if depth >= 3:
                        dirs[:] = []
                    dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", "Library")]
                    if re.sub(r"[^A-Za-z0-9]", "-", root) == enc:
                        found.append(root)
                        dirs[:] = []
    for base in ("code", "Projects", "Developer", "src", "Documents/GitHub", ""):
        b = os.path.join(home, base)
        if os.path.isdir(b):
            for d in sorted(os.listdir(b))[:300]:
                if os.path.isdir(os.path.join(b, d, ".git")):
                    found.append(os.path.join(b, d))
    out = []
    for p in found:
        p = os.path.realpath(p)
        if os.path.isdir(p) and p not in out and p != home:
            out.append(p)
    return out


def cmd_projects(ctx: Ctx, a) -> int:
    """Detecta proyectos (no modifica nada en ellos) y conecta los autorizados."""
    if a.action == "detect":
        for p in _known_projects():
            scope = cf.scope_for_cwd(ctx.cfg, p)
            connected = any(s.get("root") == p for s in ctx.cfg["sources"])
            _out("%s %s → %s%s" % ("✓" if connected else "·", p, scope,
                                   "" if connected else "  (brain projects connect %r)" % p))
        return 0
    path = os.path.realpath(os.path.expanduser(a.path))
    if not os.path.isdir(path):
        _err("No existe: %s" % path)
        return EXIT_USAGE
    scope = a.scope or "project:" + cf.slug(os.path.basename(path))
    cf.ensure_scope(ctx.cfg, scope, os.path.basename(path), True)
    if a.reads:
        rd = ctx.cfg["scopes"][scope].setdefault("reads", [])
        rd += [r for r in a.reads if r not in rd]
    ctx.cfg["projects"] = [p for p in ctx.cfg.get("projects", []) if p["match"] != path] + [{"match": path, "scope": scope}]
    mem = cf.find_source(ctx.cfg, "claude-memory")
    if mem is not None and path not in mem.setdefault("roots", []):
        mem["roots"].append(path)
    kind = "git" if os.path.isdir(os.path.join(path, ".git")) else "folder"
    name = "%s:%s" % (kind, os.path.basename(path))
    if not cf.find_source(ctx.cfg, name):
        src = {"name": name, "kind": kind, "root": path, "scope": scope, "enabled": True,
               "authorized_at": dbm.now_iso(), "content": "excerpt"}
        ctx.cfg["sources"].append(src)
        indexer.register_source(ctx.conn, src)
    cf.save_config(ctx.cfg, ctx.home)
    _out("Proyecto conectado (solo lectura): %s → %s · fuente %s. `brain sync --source %s`" % (path, scope, name, name))
    return 0


def cmd_suggest(ctx: Ctx, a) -> int:
    """Propone fuentes detectadas en el Mac. No añade nada: solo imprime comandos."""
    home = os.path.expanduser("~")
    icloud = os.path.join(home, "Library", "Mobile Documents", "com~apple~CloudDocs")
    found = []
    for base in (os.path.join(home, "code"), os.path.join(home, "Projects"), os.path.join(home, "Developer"),
                 os.path.join(home, "Documents", "GitHub"), home):
        if os.path.isdir(base):
            for d in sorted(os.listdir(base))[:200]:
                p = os.path.join(base, d)
                if os.path.isdir(os.path.join(p, ".git")):
                    found.append(("git", p))
    if os.path.isdir(icloud):
        for d in sorted(os.listdir(icloud)):
            if not d.startswith("."):
                found.append(("icloud", d))
    if not found:
        _out("No se detectaron repos ni carpetas de iCloud.")
    for kind, p in found:
        _out("brain source add %s %r --scope <ámbito>" % (kind, p))
    return 0


# ------------------------------------------------------------------ parser

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="brain", description="Memoria global persistente para Claude Code")
    p.add_argument("--version", action="version", version="claude-brain " + __version__)
    sub = p.add_subparsers(dest="cmd")

    def add(name, fn, help_):
        sp = sub.add_parser(name, help=help_)
        sp.set_defaults(fn=fn)
        return sp

    add("init", cmd_init, "crea ~/.claude-brain")
    add("status", cmd_status, "estado general")
    add("sources", cmd_sources, "lista de fuentes")
    sp = add("source", None, "gestiona fuentes")
    ssub = sp.add_subparsers(dest="action")
    s_add = ssub.add_parser("add", help="autoriza una fuente nueva")
    s_add.set_defaults(fn=cmd_source_add)
    s_add.add_argument("kind")
    s_add.add_argument("root", nargs="?")
    s_add.add_argument("--scope", required=True)
    s_add.add_argument("--name")
    s_add.add_argument("--content", choices=["excerpt", "metadata"], default="excerpt")
    s_add.add_argument("--exclude", action="append")
    s_add.add_argument("--repo", action="append", help="owner/name (github)")
    s_add.add_argument("--engine", choices=["sqlite", "postgres"])
    s_add.add_argument("--dsn-env", help="variable de entorno con la cadena de conexión (postgres)")
    s_add.add_argument("--rules", help="JSON con scope_rules/path_entities")
    for action in ("enable", "disable", "remove"):
        s = ssub.add_parser(action)
        s.set_defaults(fn=cmd_source_toggle, action=action)
        s.add_argument("name")
        if action == "remove":
            s.add_argument("--purge-index", action="store_true", help="borra también su índice (no los originales)")

    sp = add("sync", cmd_sync, "indexación incremental")
    sp.add_argument("--source")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--quiet", action="store_true")

    sp = add("search", cmd_search, "búsqueda compacta")
    sp.add_argument("query")
    sp.add_argument("-n", type=int, default=8)
    sp.add_argument("--scope", action="append")
    sp.add_argument("--allow-cross", action="store_true")
    sp.add_argument("--type", action="append", choices=["doc", "fact", "entity"])
    sp.add_argument("--all", action="store_true", help="incluye desaparecidos, duplicados y corregidos")
    sp.add_argument("--json", action="store_true")

    sp = add("get", cmd_get, "detalle de D<n>/F<n>/E<n>")
    sp.add_argument("id")
    sp.add_argument("--full", action="store_true")
    sp.add_argument("--allow-cross", action="store_true")

    sp = add("related", cmd_related, "relaciones de una entidad")
    sp.add_argument("name")
    sp.add_argument("--allow-cross", action="store_true")

    sp = add("brief", cmd_brief, "resumen del ámbito actual")
    sp.add_argument("--scope")
    sp.add_argument("--allow-cross", action="store_true")

    sp = add("remember", cmd_remember, "guarda un hecho/decisión/corrección/preferencia")
    sp.add_argument("text")
    sp.add_argument("--kind", default="fact", choices=list(memory.KINDS))
    sp.add_argument("--source", required=True)
    sp.add_argument("--date")
    sp.add_argument("--confidence", type=float, default=0.8)
    sp.add_argument("--provisional", action="store_true")
    sp.add_argument("--entity", action="append")
    sp.add_argument("--tag", action="append")
    sp.add_argument("--supersedes")
    sp.add_argument("--scope")
    sp.add_argument("--allow-cross", action="store_true")

    sp = add("forget", cmd_forget, "retira un recuerdo (queda en el historial)")
    sp.add_argument("id")
    sp.add_argument("--reason", required=True)
    sp.add_argument("--allow-cross", action="store_true")
    sp = add("verify", cmd_verify, "marca un recuerdo como verificado contra un original")
    sp.add_argument("id")
    sp.add_argument("--source", required=True)
    sp.add_argument("--allow-cross", action="store_true")
    sp = add("purge", cmd_purge, "borra definitivamente un recuerdo")
    sp.add_argument("id")
    sp.add_argument("--yes", action="store_true")

    sp = add("entity", cmd_entity, "entidades")
    sp.add_argument("action", choices=["add", "list"])
    sp.add_argument("name", nargs="?")
    sp.add_argument("--type", choices=list(memory.ENTITY_TYPES))
    sp.add_argument("--alias", action="append")
    sp.add_argument("--attr", action="append", help="clave=valor")
    sp.add_argument("--source")
    sp.add_argument("--scope")
    sp.add_argument("--allow-cross", action="store_true")
    sp.add_argument("-n", type=int, default=50)

    sp = add("relate", cmd_relate, "relación entre entidades")
    sp.add_argument("src")
    sp.add_argument("rel")
    sp.add_argument("dst")
    sp.add_argument("--source")
    sp.add_argument("--confidence", type=float, default=0.8)
    sp.add_argument("--scope")
    sp.add_argument("--allow-cross", action="store_true")

    sp = add("dups", cmd_dups, "documentos duplicados")
    sp.add_argument("-n", type=int, default=50)
    sp.add_argument("--cross", action="store_true", help="mismo contenido en ámbitos distintos")
    sp = add("history", cmd_history, "historial de un documento")
    sp.add_argument("ref")
    sp.add_argument("--allow-cross", action="store_true")

    sp = add("scope", cmd_scope, "ámbitos")
    sp.add_argument("action", choices=["add", "list"])
    sp.add_argument("name", nargs="?")
    sp.add_argument("--title")
    sp.add_argument("--reads", action="append")
    sp.add_argument("--public", action="store_true", help="no confidencial")
    sp = add("project", cmd_project, "asocia una carpeta de trabajo a un ámbito")
    sp.add_argument("action", choices=["add"])
    sp.add_argument("path")
    sp.add_argument("scope")
    add("context", cmd_context, "ámbito del directorio actual")

    add("backup", cmd_backup, "copia de seguridad")
    sp = add("restore", cmd_restore, "restaura una copia")
    sp.add_argument("file")
    sp = add("check", cmd_check, "comprueba integridad")
    sp.add_argument("--repair", action="store_true")
    add("recover", cmd_recover, "recuperación automática")
    add("rebuild", cmd_rebuild, "reconstruye desde el diario")
    sp = add("export", cmd_export, "exporta recuerdos/entidades a JSONL")
    sp.add_argument("file")
    sp = add("import", cmd_import, "importa recuerdos/entidades (JSONL)")
    sp.add_argument("file")
    sp = add("embed", cmd_embed, "vectores locales (Ollama)")
    sp.add_argument("--quiet", action="store_true")

    sp = add("install-claude", cmd_install_claude, "integra con ~/.claude (CLAUDE.md, skill, hooks)")
    sp.add_argument("--claude-dir", default="~/.claude")
    sp.add_argument("--brain-cmd")
    sp.add_argument("--hooks", action="store_true")
    sp.add_argument("--permissions", action="store_true")
    sp.add_argument("--uninstall", action="store_true")
    sp = add("hook", cmd_hook, "uso interno de hooks")
    sp.add_argument("event", choices=["session-start", "prompt", "stop"])
    sp = add("remote", cmd_remote, "almacén remoto compartido")
    sp.add_argument("action", choices=["configure", "enroll", "status", "push", "pull", "sync", "search"])
    sp.add_argument("query", nargs="?")
    sp.add_argument("--url")
    sp.add_argument("--key", help="clave PUBLICABLE del proyecto (nunca la de servicio)")
    sp.add_argument("--token", choices=["file", "env", "proxy"])
    sp.add_argument("--exclude-scope", action="append")
    sp.add_argument("--code", help="código de alta de un solo uso")
    sp.add_argument("-n", type=int, default=8)
    sp.add_argument("--quiet", action="store_true")
    add("conflicts", cmd_conflicts, "correcciones concurrentes pendientes")
    sp = add("resolve", cmd_resolve, "resuelve un conflicto a favor de F<n>")
    sp.add_argument("id")
    sp.add_argument("--allow-cross", action="store_true")
    add("mcp", cmd_mcp, "servidor MCP por stdio")
    sp = add("digest", cmd_digest, "documentos clave pendientes de convertir en conocimiento")
    sp.add_argument("-n", type=int, default=10)
    sp.add_argument("--done", action="append", help="D<n> revisado sin conocimiento nuevo")
    sp.add_argument("--all-scopes", action="store_true", help="auditoría global (excepto private)")
    add("suggest-sources", cmd_suggest, "propone fuentes (no añade nada)")
    sp = add("projects", cmd_projects, "detecta y conecta proyectos")
    sp.add_argument("action", choices=["detect", "connect"])
    sp.add_argument("path", nargs="?")
    sp.add_argument("--scope")
    sp.add_argument("--reads", action="append")
    sp = add("profile", cmd_profile, "aplica un perfil JSON de ámbitos y fuentes")
    sp.add_argument("action", choices=["apply"])
    sp.add_argument("file")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--no-seed", action="store_true", help="no importa la semilla (sesiones Cloud: llega del remoto)")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    a = parser.parse_args(argv)
    if not getattr(a, "fn", None):
        parser.print_help()
        return EXIT_USAGE
    ctx = Ctx()
    if a.cmd not in ("init", "hook", "install-claude", "mcp") and not os.path.exists(cf.config_path(ctx.home)):
        cmd_init(ctx, a)
    try:
        return int(a.fn(ctx, a) or 0)
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:  # salida cortada (p. ej. `| head`)
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass
        return 0
    finally:
        if ctx._conn is not None:
            ctx._conn.close()
