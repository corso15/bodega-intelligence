"""CLI `brain`. Salida compacta pensada para gastar pocos tokens."""
from __future__ import annotations

import argparse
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


def _print_hits(hits) -> None:
    for h in hits:
        _out(se.format_hit(h))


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
    _print_hits(hits)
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


def cmd_hook(ctx: Ctx, a) -> int:
    """SessionStart: una sola línea de contexto + sincronización en segundo plano si toca."""
    try:
        if not os.path.exists(dbm.db_path(ctx.home)):
            return 0
        scope = ctx.context_scope()
        scopes = cf.readable_scopes(ctx.cfg, scope)
        m = ",".join("?" * len(scopes))
        nf = ctx.conn.execute("SELECT count(*) FROM facts WHERE status='active' AND scope IN (%s)" % m, scopes).fetchone()[0]
        nd = ctx.conn.execute("SELECT count(*) FROM documents WHERE status='active' AND scope IN (%s)" % m, scopes).fetchone()[0]
        _out("claude-brain: ámbito %s · %d recuerdos · %d documentos. Consulta con `brain search`/`brain brief` cuando sea relevante." % (scope, nf, nd))
        last = ctx.conn.execute("SELECT max(started_at) FROM sync_runs").fetchone()[0]
        hours = float(ctx.cfg.get("hook_sync_hours", 6))
        stale = not last or (time.time() - time.mktime(time.strptime(last, "%Y-%m-%dT%H:%M:%S"))) > hours * 3600
        if stale and ctx.cfg.get("sources"):
            logf = open(os.path.join(ctx.home, "sync.log"), "a")
            subprocess.Popen([sys.executable, "-m", "claude_brain", "sync", "--quiet"], stdout=logf, stderr=logf,
                             stdin=subprocess.DEVNULL, start_new_session=True,
                             cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    except Exception:
        return 0  # un hook nunca debe bloquear la sesión
    return 0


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
    if prof.get("seed"):
        seed = prof["seed"]
        if not os.path.isabs(seed):
            seed = os.path.join(os.path.dirname(os.path.abspath(os.path.expanduser(a.file))), seed)
        if os.path.exists(seed):
            cmd_import(ctx, argparse.Namespace(file=seed))
    _out("Perfil aplicado. Siguiente paso: `brain sync --dry-run` y luego `brain sync`.")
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
    sp.add_argument("event", choices=["session-start"])
    add("suggest-sources", cmd_suggest, "propone fuentes (no añade nada)")
    sp = add("profile", cmd_profile, "aplica un perfil JSON de ámbitos y fuentes")
    sp.add_argument("action", choices=["apply"])
    sp.add_argument("file")
    sp.add_argument("--dry-run", action="store_true")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    a = parser.parse_args(argv)
    if not getattr(a, "fn", None):
        parser.print_help()
        return EXIT_USAGE
    ctx = Ctx()
    if a.cmd not in ("init", "hook", "install-claude") and not os.path.exists(cf.config_path(ctx.home)):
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
