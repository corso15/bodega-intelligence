"""Base de datos SQLite (WAL) con FTS5, historial inmutable y migraciones."""
from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import time
import unicodedata
from typing import Any, Dict, Iterator

SCHEMA_VERSION = 2

SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

    CREATE TABLE IF NOT EXISTS sources (
        name TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        root TEXT NOT NULL,
        scope TEXT NOT NULL,
        authorized_at TEXT NOT NULL,
        last_sync TEXT,
        last_status TEXT
    );

    CREATE TABLE IF NOT EXISTS documents (
        id INTEGER PRIMARY KEY,
        source TEXT NOT NULL,
        uri TEXT NOT NULL,              -- ruta absoluta o URI del original (nunca se copia el original)
        title TEXT NOT NULL,
        scope TEXT NOT NULL,
        sha256 TEXT,
        size INTEGER,
        mtime REAL,
        mime TEXT,
        doc_date TEXT,
        status TEXT NOT NULL DEFAULT 'active',   -- active | missing
        content_mode TEXT NOT NULL DEFAULT 'excerpt', -- excerpt | metadata
        dup_of INTEGER REFERENCES documents(id),
        meta TEXT,
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE UNIQUE INDEX IF NOT EXISTS ux_documents_source_uri ON documents(source, uri);
    CREATE INDEX IF NOT EXISTS ix_documents_sha ON documents(sha256);
    CREATE INDEX IF NOT EXISTS ix_documents_scope ON documents(scope, status);

    CREATE TABLE IF NOT EXISTS document_history (
        id INTEGER PRIMARY KEY,
        doc_id INTEGER NOT NULL,
        event TEXT NOT NULL,            -- new | modified | moved | missing | restored | duplicate
        old_uri TEXT, new_uri TEXT, old_sha TEXT, new_sha TEXT,
        at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS ix_dochist_doc ON document_history(doc_id);

    CREATE TABLE IF NOT EXISTS entities (
        id INTEGER PRIMARY KEY,
        type TEXT NOT NULL,             -- business | project | supplier | person | company | product | account | place | concept
        name TEXT NOT NULL,
        norm TEXT NOT NULL,
        scope TEXT NOT NULL,
        aliases TEXT NOT NULL DEFAULT '[]',
        attrs TEXT NOT NULL DEFAULT '{}',
        source TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE UNIQUE INDEX IF NOT EXISTS ux_entities ON entities(scope, type, norm);

    CREATE TABLE IF NOT EXISTS relations (
        id INTEGER PRIMARY KEY,
        src INTEGER NOT NULL REFERENCES entities(id),
        rel TEXT NOT NULL,
        dst INTEGER NOT NULL REFERENCES entities(id),
        scope TEXT NOT NULL,
        source TEXT,
        confidence REAL NOT NULL DEFAULT 0.8,
        created_at TEXT NOT NULL
    );
    CREATE UNIQUE INDEX IF NOT EXISTS ux_relations ON relations(src, rel, dst, scope);

    CREATE TABLE IF NOT EXISTS mentions (
        entity_id INTEGER NOT NULL REFERENCES entities(id),
        item_type TEXT NOT NULL,        -- doc | fact
        item_id INTEGER NOT NULL,
        PRIMARY KEY (entity_id, item_type, item_id)
    );
    CREATE INDEX IF NOT EXISTS ix_mentions_item ON mentions(item_type, item_id);

    CREATE TABLE IF NOT EXISTS facts (
        id INTEGER PRIMARY KEY,
        uid TEXT NOT NULL UNIQUE,       -- identificador estable (sobrevive a reconstrucciones)
        kind TEXT NOT NULL,             -- fact | decision | correction | preference | note
        text TEXT NOT NULL,
        scope TEXT NOT NULL,
        source TEXT NOT NULL,           -- ruta, URL, tabla, 'usuario', ...
        source_date TEXT,               -- fecha del dato en origen
        recorded_at TEXT NOT NULL,
        verified_at TEXT,
        confidence REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',   -- active | superseded | retracted
        provisional INTEGER NOT NULL DEFAULT 0,
        supersedes TEXT,                -- uid del recuerdo corregido
        tags TEXT NOT NULL DEFAULT '[]',
        hash TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS ix_facts_scope ON facts(scope, status);
    CREATE INDEX IF NOT EXISTS ix_facts_hash ON facts(scope, hash);

    CREATE TABLE IF NOT EXISTS fact_history (
        id INTEGER PRIMARY KEY,
        fact_uid TEXT NOT NULL,
        event TEXT NOT NULL,            -- created | reconfirmed | superseded | retracted | verified
        detail TEXT,
        at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS sync_runs (
        id INTEGER PRIMARY KEY,
        source TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        status TEXT NOT NULL,           -- running | ok | error | dry-run
        stats TEXT,
        error TEXT
    );

    CREATE TABLE IF NOT EXISTS vectors (
        item_type TEXT NOT NULL,
        item_id INTEGER NOT NULL,
        model TEXT NOT NULL,
        dim INTEGER NOT NULL,
        vec BLOB NOT NULL,
        content_hash TEXT NOT NULL,
        PRIMARY KEY (item_type, item_id, model)
    );

    -- El historial es inmutable.
    CREATE TRIGGER IF NOT EXISTS t_dochist_noupd BEFORE UPDATE ON document_history
        BEGIN SELECT RAISE(ABORT, 'document_history es inmutable'); END;
    CREATE TRIGGER IF NOT EXISTS t_dochist_nodel BEFORE DELETE ON document_history
        WHEN (SELECT value FROM meta WHERE key='allow_purge') IS NOT '1'
        BEGIN SELECT RAISE(ABORT, 'document_history es inmutable'); END;
    CREATE TRIGGER IF NOT EXISTS t_facthist_noupd BEFORE UPDATE ON fact_history
        BEGIN SELECT RAISE(ABORT, 'fact_history es inmutable'); END;
    CREATE TRIGGER IF NOT EXISTS t_facthist_nodel BEFORE DELETE ON fact_history
        WHEN (SELECT value FROM meta WHERE key='allow_purge') IS NOT '1'
        BEGIN SELECT RAISE(ABORT, 'fact_history es inmutable'); END;
    """,
]


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


def utc_iso() -> str:
    """Marca temporal de eventos: UTC explícito (comparable entre equipos y zonas horarias)."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def to_epoch(ts: str) -> float:
    """Acepta '...Z', con desfase, o sin zona (eventos antiguos: hora local del equipo)."""
    import datetime as _dt
    if not ts:
        return 0.0
    t = ts.strip().replace("Z", "+00:00")
    if len(t) >= 5 and t[-5] in "+-" and t[-3] != ":" and t[-4:].isdigit():
        t = t[:-2] + ":" + t[-2:]
    try:
        d = _dt.datetime.fromisoformat(t)
    except ValueError:
        return 0.0
    return d.timestamp()


def fold(text: str) -> str:
    """Minúsculas, sin acentos, espacios normalizados."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(text.lower().split())


def norm_name(text: str) -> str:
    text = fold(text)
    text = re.sub(r"[^a-z0-9ñ ]+", " ", text)
    text = re.sub(r"\b(s ?l ?u?|s ?a|s ?c|c ?b|sociedad limitada)\b", " ", text)
    return " ".join(text.split())


def db_path(home: str) -> str:
    return os.path.join(home, "brain.db")


def _fts_tokenizer(conn: sqlite3.Connection) -> str:
    for tok in ("unicode61 remove_diacritics 2", "unicode61 remove_diacritics 1", "unicode61"):
        try:
            conn.execute("CREATE VIRTUAL TABLE temp._tok_probe USING fts5(x, tokenize=%r)" % tok)
            conn.execute("DROP TABLE temp._tok_probe")
            return tok
        except sqlite3.OperationalError:
            continue
    raise RuntimeError("SQLite sin FTS5")


def has_fts5(conn: sqlite3.Connection) -> bool:
    try:
        _fts_tokenizer(conn)
        return True
    except RuntimeError:
        return False


def connect(home: str) -> sqlite3.Connection:
    os.makedirs(home, exist_ok=True)
    path = db_path(home)
    new = not os.path.exists(path)
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    if new:
        os.chmod(path, 0o600)
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA[0])
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    current = int(row["value"]) if row else 0
    fts = has_fts5(conn)
    if fts:
        tok = _fts_tokenizer(conn)
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts_docs USING fts5(title, uri, body, tokenize=%r)" % tok)
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts_facts USING fts5(text, tags, tokenize=%r)" % tok)
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts_entities USING fts5(name, aliases, tokenize=%r)" % tok)
    else:  # Respaldo sin FTS5: tablas normales, búsqueda con LIKE.
        conn.execute("CREATE TABLE IF NOT EXISTS fts_docs (rowid INTEGER PRIMARY KEY, title, uri, body)")
        conn.execute("CREATE TABLE IF NOT EXISTS fts_facts (rowid INTEGER PRIMARY KEY, text, tags)")
        conn.execute("CREATE TABLE IF NOT EXISTS fts_entities (rowid INTEGER PRIMARY KEY, name, aliases)")
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('fts5', ?)", ("1" if fts else "0",))
    # v2: procedencia, eventos aplicados (idempotencia de la sincronización remota).
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(facts)")}
    if "origin" not in cols:
        conn.execute("ALTER TABLE facts ADD COLUMN origin TEXT")
    conn.execute("CREATE TABLE IF NOT EXISTS applied_events (event_id TEXT PRIMARY KEY, origin TEXT, at TEXT)")
    if current < SCHEMA_VERSION:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))


def fts_enabled(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT value FROM meta WHERE key='fts5'").fetchone()
    return bool(row and row["value"] == "1")


@contextlib.contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def fts_put(conn: sqlite3.Connection, table: str, rowid: int, values: Dict[str, Any]) -> None:
    conn.execute("DELETE FROM %s WHERE rowid=?" % table, (rowid,))
    cols = ", ".join(["rowid"] + list(values))
    marks = ", ".join(["?"] * (len(values) + 1))
    conn.execute("INSERT INTO %s(%s) VALUES (%s)" % (table, cols, marks), [rowid] + list(values.values()))


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


@contextlib.contextmanager
def file_lock(home: str) -> Iterator[None]:
    """Cerrojo exclusivo para sincronizaciones concurrentes (p. ej. dos sesiones)."""
    import fcntl

    os.makedirs(home, exist_ok=True)
    fh = open(os.path.join(home, ".lock"), "w")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("Otra sincronización está en curso (cerrojo ocupado).")
        yield
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
