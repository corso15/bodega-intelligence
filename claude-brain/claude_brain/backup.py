"""Copias de seguridad, comprobación de integridad, recuperación y purga."""
from __future__ import annotations

import glob
import json
import os
import shutil
import sqlite3
import time
from typing import List, Optional, Tuple

from . import db as dbm
from . import memory


def backups_dir(home: str) -> str:
    d = os.path.join(home, "backups")
    os.makedirs(d, exist_ok=True)
    return d


def list_backups(home: str) -> List[str]:
    return sorted(glob.glob(os.path.join(backups_dir(home), "brain-*.db")))


def make_backup(conn: sqlite3.Connection, home: str, reason: str = "manual", keep: int = 20) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(backups_dir(home), "brain-%s-%s.db" % (stamp, reason))
    dst = sqlite3.connect(path)
    with dst:
        conn.backup(dst)
    dst.close()
    os.chmod(path, 0o600)
    jp = memory.journal_path(home)
    if os.path.exists(jp):
        shutil.copy2(jp, path[:-3] + ".journal.jsonl")
        os.chmod(path[:-3] + ".journal.jsonl", 0o600)
    for old in list_backups(home)[:-keep] if keep > 0 else []:
        for f in (old, old[:-3] + ".journal.jsonl"):
            if os.path.exists(f):
                os.remove(f)  # solo copias propias de claude-brain, nunca originales
    return path


def maybe_auto_backup(conn: sqlite3.Connection, home: str, hours: float, keep: int) -> Optional[str]:
    existing = list_backups(home)
    if existing and time.time() - os.path.getmtime(existing[-1]) < hours * 3600:
        return None
    return make_backup(conn, home, "auto", keep)


def integrity(path: str) -> Tuple[bool, str]:
    try:
        c = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        res = c.execute("PRAGMA integrity_check").fetchone()[0]
        c.close()
        return res == "ok", res
    except sqlite3.DatabaseError as exc:
        return False, str(exc)


def check_journal(home: str) -> Tuple[bool, str]:
    path = memory.journal_path(home)
    if not os.path.exists(path):
        return True, "sin diario (aún no hay recuerdos)"
    n = 0
    with open(path, "r", encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            if line.strip():
                try:
                    json.loads(line)
                except ValueError:
                    return False, "línea %d dañada" % n
    return True, "ok (%d líneas)" % n


def restore(home: str, backup_path: str) -> str:
    """Restaura una copia. Antes guarda el estado actual como 'pre-restore'."""
    ok, msg = integrity(backup_path)
    if not ok:
        raise RuntimeError("La copia no supera la comprobación de integridad: %s" % msg)
    target = dbm.db_path(home)
    if os.path.exists(target):
        stamp = time.strftime("%Y%m%d-%H%M%S")
        safe = os.path.join(backups_dir(home), "pre-restore-%s.db" % stamp)
        shutil.copy2(target, safe)
    for suffix in ("-wal", "-shm"):
        if os.path.exists(target + suffix):
            os.remove(target + suffix)
    shutil.copy2(backup_path, target)
    os.chmod(target, 0o600)
    return target


def recover(home: str) -> str:
    """Recuperación automática: base dañada -> última copia sana + reaplicar el diario."""
    target = dbm.db_path(home)
    ok, msg = integrity(target) if os.path.exists(target) else (False, "no existe")
    if ok:
        return "La base está sana; no hace falta recuperar."
    for candidate in reversed(list_backups(home)):
        if integrity(candidate)[0]:
            restore(home, candidate)
            conn = dbm.connect(home)
            n = memory.replay(conn, home)
            conn.close()
            return "Restaurada %s y reaplicados %d eventos del diario." % (os.path.basename(candidate), n)
    if os.path.exists(target):
        os.replace(target, target + ".damaged-%d" % int(time.time()))
    conn = dbm.connect(home)
    n = memory.replay(conn, home)
    conn.close()
    return "Sin copias sanas: base recreada desde el diario (%d eventos). Ejecuta `brain sync` para reindexar." % n


def rebuild(home: str) -> str:
    """Reconstruye la base: recuerdos desde el diario; documentos se reindexan con `brain sync`."""
    target = dbm.db_path(home)
    if os.path.exists(target):
        conn = dbm.connect(home)
        make_backup(conn, home, "pre-rebuild", keep=0)
        conn.close()
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(target + suffix):
                os.replace(target + suffix, target + suffix + ".old")
    conn = dbm.connect(home)
    n = memory.replay(conn, home)
    conn.close()
    return "Base reconstruida con %d eventos del diario. Ejecuta `brain sync` para reindexar documentos." % n


def purge_fact(conn: sqlite3.Connection, home: str, ref: str) -> str:
    """Borrado definitivo de un recuerdo (p. ej. dato sensible guardado por error).

    Excepción documentada a la inmutabilidad: reescribe el diario sustituyendo el texto por
    '[purgado]' y elimina el texto de la base y de las copias de seguridad del diario.
    """
    row = memory.resolve_fact(conn, ref)
    uid = row["uid"]
    make_backup(conn, home, "pre-purge", keep=0)
    jp = memory.journal_path(home)
    if os.path.exists(jp):
        tmp = jp + ".tmp"
        with open(jp, "r", encoding="utf-8") as src, open(tmp, "w", encoding="utf-8") as dst:
            for line in src:
                if line.strip():
                    ev = json.loads(line)
                    if ev.get("uid") == uid and "text" in ev:
                        ev["text"] = "[purgado]"
                    line = json.dumps(ev, ensure_ascii=False, sort_keys=True) + "\n"
                dst.write(line)
        os.replace(tmp, jp)
    with dbm.transaction(conn):
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('allow_purge','1')")
        conn.execute("UPDATE facts SET text='[purgado]', status='retracted' WHERE uid=?", (uid,))
        dbm.fts_put(conn, "fts_facts", int(row["id"]), {"text": "", "tags": ""})
        conn.execute("DELETE FROM vectors WHERE item_type='fact' AND item_id=?", (row["id"],))
        conn.execute("INSERT INTO fact_history(fact_uid,event,detail,at) VALUES (?,?,?,?)",
                     (uid, "retracted", "purgado", dbm.now_iso()))
        conn.execute("DELETE FROM meta WHERE key='allow_purge'")
    # Las copias antiguas pueden contener el texto: se depuran también.
    for f in glob.glob(os.path.join(backups_dir(home), "*.journal.jsonl")):
        with open(f, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
        with open(f, "w", encoding="utf-8") as fh:
            for line in lines:
                if uid in line and line.strip():
                    ev = json.loads(line)
                    if "text" in ev:
                        ev["text"] = "[purgado]"
                    line = json.dumps(ev, ensure_ascii=False, sort_keys=True) + "\n"
                fh.write(line)
    for f in glob.glob(os.path.join(backups_dir(home), "*.db")):
        try:
            c = sqlite3.connect(f)
            c.execute("UPDATE facts SET text='[purgado]' WHERE uid=?", (uid,))
            try:
                c.execute("UPDATE fts_facts SET text='' WHERE rowid=?", (row["id"],))
            except sqlite3.DatabaseError:
                pass
            c.commit()
            c.execute("VACUUM")
            c.close()
        except sqlite3.DatabaseError:
            pass
    conn.execute("VACUUM")
    return uid


def export_jsonl(conn: sqlite3.Connection, path: str) -> int:
    """Exporta recuerdos, entidades y relaciones activos (portabilidad / revisión humana)."""
    n = 0
    with open(path, "w", encoding="utf-8") as fh:
        for r in conn.execute("SELECT uid, kind, text, scope, source, source_date, recorded_at, verified_at, "
                              "confidence, status, provisional, supersedes, tags FROM facts ORDER BY id"):
            fh.write(json.dumps(dict(r, type="fact"), ensure_ascii=False) + "\n")
            n += 1
        for r in conn.execute("SELECT type, name, scope, aliases, attrs, source FROM entities ORDER BY id"):
            fh.write(json.dumps(dict(r, kind="entity"), ensure_ascii=False) + "\n")
            n += 1
        for r in conn.execute("SELECT a.name AS src, r.rel, b.name AS dst, r.scope, r.source, r.confidence "
                              "FROM relations r JOIN entities a ON a.id=r.src JOIN entities b ON b.id=r.dst"):
            fh.write(json.dumps(dict(r, kind="relation"), ensure_ascii=False) + "\n")
            n += 1
    os.chmod(path, 0o600)
    return n
