"""Promoción incremental: documentos indexados → conocimiento recuperable.

Indexar no basta: Claude Chat y el móvil solo ven recuerdos, nunca el índice local de documentos.
Este módulo detecta los documentos clave (decisiones, traspasos, reglas, datos maestros) que han cambiado y aún
no tienen ningún recuerdo que los cite como fuente, para que Claude los convierta en hechos con `brain remember`.

- Un documento queda «promovido» si algún recuerdo activo lo cita en `source` (ruta relativa o nombre) y
  el documento no ha cambiado después; o si se marca como revisado (`brain digest --done D<n>`).
- Si el documento cambia (otro SHA-256), vuelve a ser candidato: así no queda conocimiento obsoleto.
- Facturas, tickets, nóminas, extractos e imágenes nunca son candidatos: sus datos viven en la BD de la app.
"""
from __future__ import annotations

import os
import re
import sqlite3
from typing import Any, Dict, List

from . import db as dbm

KEY_NAME = re.compile(r"(tanda|traspaso|resumen|consulta|revision|decision|acuerdo|acta|reglas?|politica|"
                      r"progreso|readme|claude|agents|setup|activacion|verificacion|saldos|proveedor|contrato)", re.I)
KEY_EXT = {".md", ".markdown", ".txt", ".docx", ".odt", ".rtf", ".pdf"}
NEVER = re.compile(r"(/gastos [^/]+/|/personal/|/banco/|/ventas|factura|ticket|albaran|nomina|extracto|"
                   r"node_modules|/supabase/(migrations|seed)/|/tests?/|/\.claude/projects/)", re.I)


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS digest_marks (doc_id INTEGER PRIMARY KEY, sha256 TEXT, "
                 "outcome TEXT NOT NULL, at TEXT NOT NULL)")


def classify(row: sqlite3.Row) -> str:
    uri = (row["uri"] or "").lower()
    root = (row["root"] or "").lower().rstrip("/")
    if root and uri.startswith(root + "/"):
        uri = uri[len(root):]  # ruta relativa a la fuente: las carpetas superiores no cuentan
    ext = os.path.splitext(uri)[1]
    if row["content_mode"] == "metadata" or NEVER.search(uri):
        return "operativo"          # datos transaccionales o personales: no se convierten en recuerdos
    if ext not in KEY_EXT and not uri.endswith("#log"):
        return "otro"
    name = os.path.basename(uri)
    if KEY_NAME.search(name) or "/docs/" in uri or uri.endswith("#log"):
        return "clave"
    return "otro"


def _cited(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    name = os.path.basename(row["uri"].split("#")[0])
    if len(name) < 4:
        return False
    hit = conn.execute("SELECT max(recorded_at) FROM facts WHERE status='active' AND source LIKE ?",
                       ("%" + name + "%",)).fetchone()[0]
    if not hit:
        return False
    # Si el documento cambió después del recuerdo más reciente que lo cita, vuelve a ser candidato.
    return dbm.to_epoch(hit) >= dbm.to_epoch(row["updated_at"]) - 1


def audit(conn: sqlite3.Connection, scopes: List[str]) -> Dict[str, Any]:
    ensure_schema(conn)
    m = ",".join("?" * len(scopes))
    rows = conn.execute("SELECT d.id, d.uri, d.title, d.scope, d.sha256, d.content_mode, d.updated_at, "
                        "k.sha256 AS mark_sha, s.root FROM documents d LEFT JOIN digest_marks k ON k.doc_id=d.id "
                        "LEFT JOIN sources s ON s.name=d.source "
                        "WHERE d.status='active' AND d.dup_of IS NULL AND d.scope IN (%s)" % m, scopes).fetchall()
    out: Dict[str, Any] = {"total": len(rows), "operativo": 0, "otro": 0, "clave": 0, "promovidos": 0,
                           "revisados": 0, "pendientes": []}
    for r in rows:
        kind = classify(r)
        out[kind] += 1
        if kind != "clave":
            continue
        if r["mark_sha"] and r["mark_sha"] == r["sha256"]:
            out["revisados"] += 1
        elif _cited(conn, r):
            out["promovidos"] += 1
        else:
            out["pendientes"].append(r)
    out["pendientes"].sort(key=lambda r: r["updated_at"] or "", reverse=True)
    facts = conn.execute("SELECT count(*) FROM facts WHERE status='active' AND scope IN (%s)" % m, scopes).fetchone()[0]
    out["recuerdos"] = facts
    return out


def mark(conn: sqlite3.Connection, doc_id: int, outcome: str = "revisado") -> None:
    ensure_schema(conn)
    row = conn.execute("SELECT sha256 FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not row:
        raise LookupError(doc_id)
    conn.execute("INSERT OR REPLACE INTO digest_marks(doc_id, sha256, outcome, at) VALUES (?,?,?,?)",
                 (doc_id, row["sha256"], outcome, dbm.utc_iso()))
