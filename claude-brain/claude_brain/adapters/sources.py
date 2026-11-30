"""Adaptadores de memoria de Claude, Git/GitHub, correo, JSONL genérico y bases de datos (solo lectura)."""
from __future__ import annotations

import glob
import json
import mailbox
import os
import shutil
import sqlite3
import subprocess
import time
from typing import Iterator, Optional

from .. import config as config_mod
from .. import extract, privacy
from .base import Adapter, Item, stable_hash
from .folder import FolderAdapter


def _decode_project_dir(encoded: str, limit: int = 4096) -> Optional[str]:
    """Reconstruye la carpeta de un proyecto a partir del nombre que usa Claude Code en ~/.claude/projects
    ('/' y '.' sustituidos por '-'). Prueba solo combinaciones que existen en disco; None si no hay una."""
    parts = encoded.lstrip("-").split("-")
    if not parts or not parts[0]:
        return None
    tries = [0]

    def walk(base: str, i: int) -> Optional[str]:
        if i == len(parts):
            return base if os.path.isdir(base) else None
        name = ""
        for j in range(i, len(parts)):
            tries[0] += 1
            if tries[0] > limit:
                return None
            name = parts[j] if j == i else name + "-" + parts[j]
            for cand in (name, "." + name) if j == i else (name,):
                nxt = os.path.join(base, cand)
                if os.path.isdir(nxt):
                    found = walk(nxt, j + 1)
                    if found:
                        return found
        return None

    return walk(os.sep, 0)


class ClaudeMemoryAdapter(Adapter):
    """Reutiliza las memorias existentes de Claude Code sin modificarlas.

    - ~/.claude/CLAUDE.md, ~/.claude/rules/*.md
    - ~/.claude/projects/*/memory/*.md (memoria automática por proyecto)
    - CLAUDE.md / AGENTS.md / CLAUDE.local.md de las carpetas de proyecto indicadas en `roots`.
    """
    kind = "claude-memory"

    def items(self) -> Iterator[Item]:
        limit = int(self.cfg.get("excerpt_chars", 4000))
        claude = os.path.expanduser(self.source.get("claude_dir", "~/.claude"))
        paths = [os.path.join(claude, "CLAUDE.md")] + glob.glob(os.path.join(claude, "rules", "*.md"))
        paths += glob.glob(os.path.join(claude, "projects", "*", "memory", "*.md"))
        for root in self.source.get("roots", []):
            root = os.path.expanduser(root)
            for name in ("CLAUDE.md", "AGENTS.md", "CLAUDE.local.md", ".claude/CLAUDE.md"):
                paths += glob.glob(os.path.join(root, name)) + glob.glob(os.path.join(root, "*", name))
        seen = set()
        for path in paths:
            real = os.path.realpath(path)
            if real in seen or not os.path.isfile(real):
                continue
            seen.add(real)
            st = os.stat(real)
            item = Item(uri=real, title=os.path.relpath(real, os.path.expanduser("~")), size=st.st_size,
                        mtime=st.st_mtime, local_path=real, mime="text/markdown",
                        text=(lambda p=real: extract.extract_text(p, limit)))
            item.scope = self._scope_for(real, claude)
            yield item

    def _scope_for(self, path: str, claude: str) -> str:
        proj_dir = os.path.join(claude, "projects") + os.sep
        if path.startswith(proj_dir):
            # Claude Code codifica la ruta del proyecto sustituyendo '/' y '.' por '-'.
            import fnmatch
            import re
            encoded = path[len(proj_dir):].split(os.sep, 1)[0]
            best, best_len = "shared", -1
            for rule in self.cfg.get("projects", []):
                enc = re.sub(r"[^A-Za-z0-9*?]", "-", os.path.expanduser(rule["match"]))
                if (fnmatch.fnmatch(encoded, enc) or fnmatch.fnmatch(encoded, enc.rstrip("-") + "-*")) \
                        and len(enc) > best_len:
                    best, best_len = rule["scope"], len(enc)
            if best_len >= 0:
                return best
            # Sin regla: la memoria de un proyecto NUNCA va a 'shared' (sería visible desde todos los
            # proyectos). Se intenta localizar la carpeta real para dar el mismo ámbito que `brain context`;
            # si no, ámbito propio y confidencial derivado del nombre codificado.
            real_dir = _decode_project_dir(encoded)
            if real_dir:
                scope = config_mod.scope_for_cwd(self.cfg, real_dir)
                if scope != "shared":
                    return scope
            home_enc = re.sub(r"[^A-Za-z0-9]", "-", os.path.expanduser("~"))
            name = encoded[len(home_enc):] if encoded.startswith(home_enc) else encoded
            scope = "project:" + config_mod.slug(name.strip("-"))
            config_mod.ensure_scope(self.cfg, scope, name.strip("-"), True)
            return scope
        if path.startswith(claude + os.sep):
            return "shared"
        return config_mod.scope_for_cwd(self.cfg, os.path.dirname(path))


class GitRepoAdapter(Adapter):
    """Repositorio Git local: documentos versionados (respeta .gitignore) + resumen del historial."""
    kind = "git"
    DOC_EXT = {".md", ".markdown", ".txt", ".rst", ".sql", ".json", ".yaml", ".yml", ".toml"}

    def check(self) -> Optional[str]:
        if not os.path.isdir(os.path.join(self.root, ".git")):
            return "No es un repositorio Git: %s" % self.root
        return None

    def _git(self, *args: str) -> str:
        out = subprocess.run(["git", "-C", self.root] + list(args), capture_output=True, text=True, timeout=60)
        return out.stdout if out.returncode == 0 else ""

    def items(self) -> Iterator[Item]:
        limit = int(self.cfg.get("excerpt_chars", 4000))
        exts = set(self.source.get("extensions", [])) or self.DOC_EXT
        for rel in self._git("ls-files", "-z").split("\0"):
            if not rel or os.path.splitext(rel)[1].lower() not in exts:
                continue
            path = os.path.join(self.root, rel)
            parts = rel.split("/")
            if any(privacy.is_excluded_dir(p) for p in parts[:-1]) or privacy.is_secret_file(parts[-1]):
                continue
            if privacy.matches_any(path, self.excludes) or not os.path.isfile(path):
                continue
            st = os.stat(path)
            item = Item(uri=path, title=rel, size=st.st_size, mtime=st.st_mtime, local_path=path,
                        mime=extract.guess_mime(path), text=(lambda p=path: extract.extract_text(p, limit)),
                        doc_date=time.strftime("%Y-%m-%d", time.localtime(st.st_mtime)))
            yield self.apply_rules(item, rel)
        head = self._git("rev-parse", "HEAD").strip()
        if head:
            log = self._git("log", "-n", str(self.source.get("log_commits", 60)), "--date=short",
                            "--pretty=format:%ad %h %s")
            branch = self._git("rev-parse", "--abbrev-ref", "HEAD").strip()
            last = self._git("log", "-1", "--date=short", "--pretty=format:%ad").strip()
            yield Item(uri="git:%s#log" % self.root, doc_date=last or None, title="Historial Git de %s (%s)" % (os.path.basename(self.root), branch),
                       version=head, sha256="git-log:" + head, mime="text/plain",
                       text=(lambda t=log: t[:limit]), meta={"head": head, "branch": branch})


class GitHubAdapter(Adapter):
    """Repositorios de GitHub vía `gh` (ya autenticado en el Mac). Solo lectura: metadatos + README."""
    kind = "github"

    def check(self) -> Optional[str]:
        if not (shutil.which("gh") or os.path.exists(os.path.expanduser("~/.local/bin/gh"))):
            return "No se encuentra el CLI `gh`."
        return None

    def _gh(self, *args: str):
        gh = shutil.which("gh") or os.path.expanduser("~/.local/bin/gh")
        out = subprocess.run([gh, "api", "-X", "GET"] + list(args), capture_output=True, text=True, timeout=60)
        if out.returncode != 0:
            raise RuntimeError("gh api falló: %s" % out.stderr.strip()[:200])
        return json.loads(out.stdout or "null")

    def items(self) -> Iterator[Item]:
        limit = int(self.cfg.get("excerpt_chars", 4000))
        for full in self.source.get("repos", []):
            meta = self._gh("repos/%s" % full)
            readme = ""
            try:
                import base64
                data = self._gh("repos/%s/readme" % full)
                readme = base64.b64decode(data.get("content", "")).decode("utf-8", "replace")
            except RuntimeError:
                pass
            text = "%s\n%s\nRama por defecto: %s\n%s" % (full, meta.get("description") or "",
                                                         meta.get("default_branch"), readme)
            yield Item(uri=meta.get("html_url") or "https://github.com/" + full, title="GitHub " + full,
                       version=str(meta.get("pushed_at")), sha256="github:%s:%s" % (full, meta.get("pushed_at")),
                       doc_date=(meta.get("pushed_at") or "")[:10], mime="text/markdown",
                       text=(lambda t=text: t[:limit]),
                       meta={"private": meta.get("private"), "default_branch": meta.get("default_branch")})


class MailAdapter(Adapter):
    """Correo exportado localmente (.eml sueltos o .mbox de Apple Mail). Por defecto solo cabeceras."""
    kind = "mail"

    def check(self) -> Optional[str]:
        return None if os.path.exists(self.root) else "No existe: %s" % self.root

    def items(self) -> Iterator[Item]:
        limit = int(self.cfg.get("excerpt_chars", 4000))
        mode = self.source.get("content", "metadata")
        paths = [self.root] if os.path.isfile(self.root) else sorted(
            glob.glob(os.path.join(self.root, "**", "*.eml"), recursive=True)
            + glob.glob(os.path.join(self.root, "**", "*.mbox"), recursive=True)
            + glob.glob(os.path.join(self.root, "**", "mbox"), recursive=True))
        for path in paths:
            if path.endswith(".eml"):
                st = os.stat(path)
                yield Item(uri=path, title=os.path.basename(path), size=st.st_size, mtime=st.st_mtime,
                           local_path=path, mime="message/rfc822", content_mode=mode,
                           text=(lambda p=path: extract.extract_text(p, limit)))
                continue
            box = mailbox.mbox(path, create=False)
            for key, msg in box.iteritems():
                mid = msg.get("message-id") or "%s#%s" % (path, key)
                subject, sender, date = msg.get("subject", ""), msg.get("from", ""), msg.get("date", "")
                header = "Asunto: %s\nDe: %s\nFecha: %s" % (subject, sender, date)
                yield Item(uri="mbox:%s#%s" % (path, mid), title=str(subject)[:200] or "(sin asunto)",
                           version=stable_hash(mid, date), sha256="mail:" + stable_hash(mid),
                           mime="message/rfc822", content_mode=mode, text=(lambda t=header: t))


class JsonlAdapter(Adapter):
    """Importación genérica: un archivo JSONL con {uri, title, date?, text?, scope?, meta?} por línea.

    Sirve para fuentes a las que Claude accede por conectores (Gmail, Supabase, Drive...):
    Claude vuelca solo metadatos/extractos autorizados a un JSONL y este adaptador lo indexa.
    """
    kind = "jsonl"

    def check(self) -> Optional[str]:
        return None if os.path.isfile(self.root) else "No existe el archivo: %s" % self.root

    def items(self) -> Iterator[Item]:
        limit = int(self.cfg.get("excerpt_chars", 4000))
        with open(self.root, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                text = str(rec.get("text") or "")[:limit]
                yield Item(uri=rec["uri"], title=str(rec.get("title") or rec["uri"])[:300],
                           version=stable_hash(rec), sha256=rec.get("sha256") or "rec:" + stable_hash(rec.get("uri"), text),
                           doc_date=rec.get("date"), mime=rec.get("mime", "text/plain"), scope=rec.get("scope"),
                           content_mode=rec.get("content"), text=(lambda t=text: t), meta=rec.get("meta") or {},
                           entities=rec.get("entities") or [])


class DatabaseAdapter(Adapter):
    """Esquema de una base de datos (tablas y columnas), nunca filas. Solo lectura.

    - engine=sqlite: root = ruta del archivo (se abre en modo ?mode=ro).
    - engine=postgres: la cadena de conexión se toma de la variable de entorno `dsn_env`
      (jamás se guarda en la configuración) y la sesión se fuerza a read-only.
    """
    kind = "database"

    def check(self) -> Optional[str]:
        engine = self.source.get("engine", "sqlite")
        if engine == "sqlite" and not os.path.isfile(self.root):
            return "No existe la base SQLite: %s" % self.root
        if engine == "postgres":
            if not shutil.which("psql"):
                return "Falta `psql`."
            if not os.environ.get(self.source.get("dsn_env", "")):
                return "Variable de entorno %s no definida (no se guarda la cadena de conexión)." % self.source.get("dsn_env")
        return None

    def items(self) -> Iterator[Item]:
        name = self.source["name"]
        if self.source.get("engine", "sqlite") == "sqlite":
            conn = sqlite3.connect("file:%s?mode=ro" % self.root, uri=True)
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            for table in tables:
                cols = conn.execute("PRAGMA table_info(%s)" % json.dumps(table)).fetchall()
                desc = ", ".join("%s %s" % (c[1], c[2]) for c in cols)
                yield self._table_item(name, "main", table, desc)
            conn.close()
            return
        sql = ("select table_schema, table_name, string_agg(column_name || ' ' || data_type, ', ' order by ordinal_position) "
               "from information_schema.columns where table_schema not in ('pg_catalog','information_schema') "
               "group by 1,2 order by 1,2")
        env = dict(os.environ, PGOPTIONS="-c default_transaction_read_only=on")
        out = subprocess.run(["psql", os.environ[self.source["dsn_env"]], "-At", "-F", "\t", "-c", sql],
                             capture_output=True, text=True, timeout=120, env=env)
        if out.returncode != 0:
            raise RuntimeError("psql falló: %s" % out.stderr.strip()[:200])
        for line in out.stdout.splitlines():
            schema, table, desc = (line.split("\t") + ["", "", ""])[:3]
            yield self._table_item(name, schema, table, desc)

    @staticmethod
    def _table_item(name: str, schema: str, table: str, desc: str) -> Item:
        text = "Tabla %s.%s: %s" % (schema, table, desc)
        return Item(uri="db:%s/%s.%s" % (name, schema, table), title="%s.%s" % (schema, table),
                    version=stable_hash(text), sha256="schema:" + stable_hash(name, schema, table, desc),
                    mime="text/x-sql-schema", text=(lambda t=text: t))


ADAPTERS = {
    "folder": FolderAdapter,
    "claude-memory": ClaudeMemoryAdapter,
    "git": GitRepoAdapter,
    "github": GitHubAdapter,
    "mail": MailAdapter,
    "jsonl": JsonlAdapter,
    "database": DatabaseAdapter,
}
