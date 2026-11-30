"""Recuerdos (hechos, decisiones, correcciones, preferencias), entidades y relaciones.

Fuente de verdad: ``journal.jsonl`` (append-only, con fsync). La base SQLite es una vista
reconstruible: ``brain rebuild`` reproduce el diario. Así un fallo de la base no pierde memoria.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import db as dbm
from . import privacy

KINDS = ("fact", "decision", "correction", "preference", "note")
ENTITY_TYPES = ("business", "project", "supplier", "person", "company", "product", "account", "place",
                "document", "concept", "tool", "service")


class MemoryError_(ValueError):
    pass


def journal_path(home: str) -> str:
    return os.path.join(home, "journal.jsonl")


def _append_journal(home: str, event: Dict[str, Any]) -> None:
    path = journal_path(home)
    new = not os.path.exists(path)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    if new:
        os.chmod(path, 0o600)


def text_hash(text: str) -> str:
    return hashlib.sha256(re.sub(r"[^a-z0-9ñ]+", " ", dbm.fold(text)).strip().encode()).hexdigest()


def _trigrams(text: str) -> set:
    t = " " + re.sub(r"[^a-z0-9ñ]+", " ", dbm.fold(text)).strip() + " "
    return {t[i:i + 3] for i in range(max(0, len(t) - 2))}


def similarity(a: str, b: str) -> float:
    ta, tb = _trigrams(a), _trigrams(b)
    return len(ta & tb) / float(len(ta | tb) or 1)


# ---------------------------------------------------------------- eventos

def apply_event(conn: sqlite3.Connection, ev: Dict[str, Any]) -> Optional[int]:
    """Aplica un evento del diario a la base (idempotente)."""
    op, at = ev["op"], ev["at"]
    if op == "remember":
        if conn.execute("SELECT 1 FROM facts WHERE uid=?", (ev["uid"],)).fetchone():
            return None
        cur = conn.execute(
            "INSERT INTO facts(uid,kind,text,scope,source,source_date,recorded_at,verified_at,confidence,status,"
            "provisional,supersedes,tags,hash) VALUES (?,?,?,?,?,?,?,?,?, 'active', ?,?,?,?)",
            (ev["uid"], ev["kind"], ev["text"], ev["scope"], ev["source"], ev.get("source_date"), at, at,
             ev["confidence"], 1 if ev.get("provisional") else 0, ev.get("supersedes"),
             dbm.dumps(ev.get("tags", [])), text_hash(ev["text"])))
        fid = int(cur.lastrowid)
        dbm.fts_put(conn, "fts_facts", fid, {"text": ev["text"], "tags": " ".join(ev.get("tags", []))})
        conn.execute("INSERT INTO fact_history(fact_uid,event,detail,at) VALUES (?,?,?,?)",
                     (ev["uid"], "created", ev["source"], at))
        if ev.get("supersedes"):
            conn.execute("UPDATE facts SET status='superseded' WHERE uid=?", (ev["supersedes"],))
            conn.execute("INSERT INTO fact_history(fact_uid,event,detail,at) VALUES (?,?,?,?)",
                         (ev["supersedes"], "superseded", "por " + ev["uid"], at))
        for name in ev.get("entities", []):
            eid = _find_or_create_entity(conn, name, ev["scope"], at, ev["source"])
            conn.execute("INSERT OR IGNORE INTO mentions(entity_id,item_type,item_id) VALUES (?,?,?)",
                         (eid, "fact", fid))
        from .indexer import link_entities
        link_entities(conn, "fact", fid, ev["scope"], ev["text"])
        return fid
    if op in ("reconfirm", "verify"):
        conn.execute("UPDATE facts SET verified_at=?, confidence=MAX(confidence, ?) WHERE uid=?",
                     (at, ev.get("confidence", 0), ev["uid"]))
        conn.execute("INSERT INTO fact_history(fact_uid,event,detail,at) VALUES (?,?,?,?)",
                     (ev["uid"], "reconfirmed" if op == "reconfirm" else "verified", ev.get("source"), at))
        return None
    if op == "retract":
        conn.execute("UPDATE facts SET status='retracted' WHERE uid=?", (ev["uid"],))
        conn.execute("INSERT INTO fact_history(fact_uid,event,detail,at) VALUES (?,?,?,?)",
                     (ev["uid"], "retracted", ev.get("reason"), at))
        return None
    if op == "entity":
        return _upsert_entity(conn, ev)
    if op == "relate":
        src = _find_or_create_entity(conn, ev["src"], ev["scope"], at, ev.get("source"))
        dst = _find_or_create_entity(conn, ev["dst"], ev.get("dst_scope") or ev["scope"], at, ev.get("source"))
        conn.execute("INSERT OR IGNORE INTO relations(src,rel,dst,scope,source,confidence,created_at) "
                     "VALUES (?,?,?,?,?,?,?)", (src, ev["rel"], dst, ev["scope"], ev.get("source"),
                                                ev.get("confidence", 0.8), at))
        return None
    raise MemoryError_("Evento desconocido: %s" % op)


def _upsert_entity(conn: sqlite3.Connection, ev: Dict[str, Any]) -> int:
    norm = dbm.norm_name(ev["name"])
    row = conn.execute("SELECT * FROM entities WHERE scope=? AND type=? AND norm=?",
                       (ev["scope"], ev["type"], norm)).fetchone()
    aliases = sorted(set(ev.get("aliases", [])))
    if row:
        merged = sorted(set(json.loads(row["aliases"] or "[]")) | set(aliases))
        attrs = dict(json.loads(row["attrs"] or "{}"), **ev.get("attrs", {}))
        conn.execute("UPDATE entities SET aliases=?, attrs=?, updated_at=? WHERE id=?",
                     (dbm.dumps(merged), dbm.dumps(attrs), ev["at"], row["id"]))
        eid = int(row["id"])
        aliases = merged
    else:
        eid = int(conn.execute(
            "INSERT INTO entities(type,name,norm,scope,aliases,attrs,source,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)", (ev["type"], ev["name"], norm, ev["scope"], dbm.dumps(aliases),
                                           dbm.dumps(ev.get("attrs", {})), ev.get("source"), ev["at"], ev["at"])
        ).lastrowid)
    dbm.fts_put(conn, "fts_entities", eid, {"name": ev["name"], "aliases": " ".join(aliases)})
    return eid


def _find_or_create_entity(conn: sqlite3.Connection, name: str, scope: str, at: str, source: Optional[str]) -> int:
    norm = dbm.norm_name(name)
    row = conn.execute("SELECT id FROM entities WHERE norm=? AND scope IN (?, 'shared') "
                       "ORDER BY scope=? DESC, id LIMIT 1", (norm, scope, scope)).fetchone()
    if row:
        return int(row["id"])
    for r in conn.execute("SELECT id, aliases FROM entities WHERE scope IN (?, 'shared')", (scope,)):
        if norm in {dbm.norm_name(a) for a in json.loads(r["aliases"] or "[]")}:
            return int(r["id"])
    return _upsert_entity(conn, {"type": "concept", "name": name, "scope": scope, "at": at, "source": source})


def _commit(conn: sqlite3.Connection, home: str, ev: Dict[str, Any]) -> Optional[int]:
    """Aplica en la base y escribe el diario dentro de la misma transacción."""
    with dbm.transaction(conn):
        result = apply_event(conn, ev)
        _append_journal(home, ev)
    return result


# ---------------------------------------------------------------- API

def remember(conn: sqlite3.Connection, home: str, *, text: str, kind: str, scope: str, source: str,
             source_date: Optional[str] = None, confidence: float = 0.8, provisional: bool = False,
             entities: Iterable[str] = (), supersedes: Optional[str] = None,
             tags: Iterable[str] = ()) -> Tuple[str, str, List[str]]:
    """Devuelve (estado, uid, avisos). estado: created | reconfirmed."""
    text = " ".join((text or "").split())
    if kind not in KINDS:
        raise MemoryError_("Tipo no válido: %s (usa %s)" % (kind, ", ".join(KINDS)))
    if not text or len(text) > 1200:
        raise MemoryError_("El recuerdo debe ser una afirmación breve (1–1200 caracteres), no una conversación.")
    if not source:
        raise MemoryError_("Falta la fuente (--source): ruta, URL, tabla o 'usuario'.")
    if not 0.0 <= confidence <= 1.0:
        raise MemoryError_("La confianza va de 0 a 1.")
    secrets = privacy.find_secrets(text) + privacy.find_secrets(source)
    if secrets:
        raise MemoryError_("No se guarda: parece contener un secreto (%s)." % ", ".join(sorted(set(secrets))))
    warnings: List[str] = []
    text, pii = privacy.redact(text)
    if pii:
        warnings.append("Datos personales enmascarados: %s" % ", ".join(pii))
    if source_date and not re.match(r"^\d{4}-\d{2}(-\d{2})?$", source_date):
        raise MemoryError_("Fecha en formato AAAA-MM-DD.")
    if supersedes:
        row = conn.execute("SELECT uid FROM facts WHERE uid=? OR id=?", (supersedes, _int(supersedes))).fetchone()
        if not row:
            raise MemoryError_("No existe el recuerdo a corregir: %s" % supersedes)
        supersedes = row["uid"]
    at = dbm.now_iso()
    if not supersedes:
        h = text_hash(text)
        dup = conn.execute("SELECT uid FROM facts WHERE scope=? AND hash=? AND status='active'", (scope, h)).fetchone()
        if dup is None:
            for row in conn.execute("SELECT uid, text FROM facts WHERE scope=? AND kind=? AND status='active'",
                                    (scope, kind)):
                if similarity(row["text"], text) >= 0.9:
                    dup = row
                    warnings.append("Casi idéntico a un recuerdo existente: se reconfirma en lugar de duplicar.")
                    break
        if dup is not None:
            _commit(conn, home, {"op": "reconfirm", "uid": dup["uid"], "at": at, "source": source,
                                 "confidence": confidence})
            return "reconfirmed", dup["uid"], warnings
    uid = "f-" + uuid.uuid4().hex[:12]
    ev = {"op": "remember", "uid": uid, "kind": kind, "text": text, "scope": scope, "source": source,
          "source_date": source_date, "confidence": round(confidence, 2), "provisional": bool(provisional),
          "supersedes": supersedes, "tags": sorted(set(tags)), "entities": sorted(set(entities)), "at": at}
    _commit(conn, home, ev)
    return "created", uid, warnings


def _int(value: Any) -> int:
    try:
        return int(str(value).lstrip("Ff"))
    except ValueError:
        return -1


def resolve_fact(conn: sqlite3.Connection, ref: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM facts WHERE uid=? OR id=?", (ref, _int(ref))).fetchone()
    if not row:
        raise MemoryError_("No existe el recuerdo %s" % ref)
    return row


def forget(conn, home, ref: str, reason: str) -> str:
    row = resolve_fact(conn, ref)
    _commit(conn, home, {"op": "retract", "uid": row["uid"], "reason": reason, "at": dbm.now_iso()})
    return row["uid"]


def verify(conn, home, ref: str, source: str) -> str:
    row = resolve_fact(conn, ref)
    _commit(conn, home, {"op": "verify", "uid": row["uid"], "source": source, "at": dbm.now_iso(),
                         "confidence": row["confidence"]})
    return row["uid"]


def add_entity(conn, home, *, name: str, etype: str, scope: str, aliases: Iterable[str] = (),
               attrs: Optional[Dict[str, Any]] = None, source: Optional[str] = None) -> int:
    if etype not in ENTITY_TYPES:
        raise MemoryError_("Tipo de entidad no válido: %s (usa %s)" % (etype, ", ".join(ENTITY_TYPES)))
    blob = " ".join([name] + list(aliases) + [json.dumps(attrs or {})])
    if privacy.find_secrets(blob):
        raise MemoryError_("No se guarda: la entidad contiene un secreto.")
    attrs = {k: privacy.redact(str(v))[0] for k, v in (attrs or {}).items()}
    return int(_commit(conn, home, {"op": "entity", "name": name, "type": etype, "scope": scope,
                                    "aliases": list(aliases), "attrs": attrs, "source": source,
                                    "at": dbm.now_iso()}))


def relate(conn, home, *, src: str, rel: str, dst: str, scope: str, source: Optional[str] = None,
           confidence: float = 0.8, dst_scope: Optional[str] = None) -> None:
    _commit(conn, home, {"op": "relate", "src": src, "rel": rel, "dst": dst, "scope": scope,
                         "dst_scope": dst_scope, "source": source, "confidence": confidence, "at": dbm.now_iso()})


def replay(conn: sqlite3.Connection, home: str) -> int:
    """Reconstruye recuerdos/entidades/relaciones desde el diario. Devuelve nº de eventos."""
    path = journal_path(home)
    if not os.path.exists(path):
        return 0
    n = 0
    with dbm.transaction(conn):
        with open(path, "r", encoding="utf-8") as fh:
            for line_no, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    raise MemoryError_("Línea %d del diario dañada; restaura una copia o corrige la línea." % line_no)
                apply_event(conn, ev)
                n += 1
    return n
