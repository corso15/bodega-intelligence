"""Pruebas de extremo a extremo de claude-brain (solo biblioteca estándar).

Ejecutar: python3 -m unittest discover -s tests -v   (desde claude-brain/)
Cada prueba usa un BRAIN_HOME y un HOME temporales: nunca toca datos reales.
"""
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from claude_brain import cli, claude_integration, config, privacy  # noqa: E402


def read(path, mode="r"):
    with open(path, mode) as fh:
        return fh.read()


def tree_digest(path):
    """Huella de un árbol (contenido + mtime) para demostrar que los originales no cambian."""
    h = hashlib.sha256()
    for d, _, files in sorted(os.walk(path)):
        for f in sorted(files):
            p = os.path.join(d, f)
            st = os.stat(p)
            h.update(p.encode())
            h.update(str(st.st_mtime_ns).encode())
            with open(p, "rb") as fh:
                h.update(fh.read())
    return h.hexdigest()


class BrainTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="brain-test-")
        self.home = os.path.join(self.tmp, "brainhome")
        self.fake_home = os.path.join(self.tmp, "home")
        os.makedirs(self.fake_home)
        self._env = dict(os.environ)
        os.environ["BRAIN_HOME"] = self.home
        os.environ["HOME"] = self.fake_home
        self.data = os.path.join(self.tmp, "docs")
        os.makedirs(self.data)
        self.cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self.cwd)
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def brain(self, *args, expect=0, stdout_only=False):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        if expect is not None:
            self.assertEqual(code, expect, "brain %s -> %s\nstdout:%s\nstderr:%s" % (args, code, out.getvalue(), err.getvalue()))
        return out.getvalue() if stdout_only else out.getvalue() + err.getvalue()

    def write(self, rel, text, base=None):
        path = os.path.join(base or self.data, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def setup_scopes(self):
        self.brain("init")
        self.brain("scope", "add", "biz:a", "--title", "Negocio A")
        self.brain("scope", "add", "biz:b", "--title", "Negocio B")
        self.brain("scope", "add", "project:a", "--title", "Proyecto A", "--reads", "biz:a")
        self.proj = os.path.join(self.tmp, "proj-a")
        os.makedirs(self.proj)
        self.brain("project", "add", self.proj, "project:a")
        os.chdir(self.proj)


class TestIncrementalIndex(BrainTestCase):
    def test_new_modified_moved_missing_duplicate_restored(self):
        self.setup_scopes()
        self.write("Gastos/4Trimestre/Saba/factura-001.txt", "Factura Saba número 001 aceitunas manzanilla")
        self.write("notas/proveedores.md", "Proveedor de pan: Panadería Triana")
        self.write("notas/copia.md", "Proveedor de pan: Panadería Triana")  # duplicado exacto
        self.write(".env", "SUPABASE_SERVICE_ROLE_KEY=abc")                  # secreto: excluido
        self.write("clave-ingesta.txt", "x" * 40)                            # secreto: excluido
        self.write("node_modules/pkg/index.js", "ignored")                   # dir excluido
        self.write("Gastos/Personal/nomina.txt", "Nómina con DNI 12345678Z")  # privado, solo metadatos
        before = tree_digest(self.data)
        self.brain("source", "add", "folder", self.data, "--scope", "biz:a", "--name", "docs")
        out = self.brain("sync", "--dry-run")
        self.assertIn("[simulación]", out)
        self.assertIn("new=4", out)
        out = self.brain("sync", "--source", "docs")
        self.assertIn("new=4", out)
        self.assertIn("duplicates=1", out)
        conn = sqlite3.connect(os.path.join(self.home, "brain.db"))
        uris = [r[0] for r in conn.execute("SELECT uri FROM documents")]
        self.assertFalse(any(u.endswith((".env", "clave-ingesta.txt", "index.js")) for u in uris))
        priv = conn.execute("SELECT scope, content_mode FROM documents WHERE uri LIKE '%nomina.txt'").fetchone()
        self.assertEqual(priv, ("private", "metadata"))
        body = conn.execute("SELECT body FROM fts_docs JOIN documents d ON d.id=fts_docs.rowid "
                            "WHERE d.uri LIKE '%nomina.txt'").fetchone()[0]
        self.assertEqual(body, "")
        # Sin cambios -> nada se relee
        self.assertIn("unchanged=4", self.brain("sync"))
        # Modificado
        time.sleep(0.01)
        self.write("notas/proveedores.md", "Proveedor de pan: Panadería Triana. Cambio: ahora reparte los martes")
        out = self.brain("sync")
        self.assertIn("modified=1", out)
        # Movido (mismo contenido, otra ruta)
        os.rename(os.path.join(self.data, "Gastos/4Trimestre/Saba/factura-001.txt"),
                  os.path.join(self.data, "Gastos/4Trimestre/Saba/fra-001.txt"))
        out = self.brain("sync")
        self.assertIn("moved=1", out)
        self.assertNotIn("new=", out)
        # Desaparecido y restaurado
        os.rename(os.path.join(self.data, "notas/copia.md"), os.path.join(self.tmp, "fuera.md"))
        self.assertIn("missing=1", self.brain("sync"))
        shutil.move(os.path.join(self.tmp, "fuera.md"), os.path.join(self.data, "notas/copia.md"))
        out = self.brain("sync")
        self.assertIn("restored=1", out)  # vuelve a su ruta: restaurado, no nuevo
        hist = self.brain("history", os.path.join(self.data, "Gastos/4Trimestre/Saba/fra-001.txt"))
        self.assertIn("moved", hist)
        self.assertIn("new", hist)
        # Los originales no se tocan (salvo los cambios que hizo la propia prueba).
        self.assertNotEqual(before, tree_digest(self.data))
        snap = tree_digest(self.data)
        self.brain("sync")
        self.assertEqual(snap, tree_digest(self.data))

    def test_duplicate_promoted_when_original_disappears(self):
        self.setup_scopes()
        self.write("a.md", "mismo contenido")
        self.write("b.md", "mismo contenido")
        self.brain("source", "add", "folder", self.data, "--scope", "biz:a", "--name", "docs")
        self.brain("sync")
        os.remove(os.path.join(self.data, "a.md"))
        self.brain("sync")
        conn = sqlite3.connect(os.path.join(self.home, "brain.db"))
        row = conn.execute("SELECT dup_of, status FROM documents WHERE uri LIKE '%b.md'").fetchone()
        self.assertEqual(row, (None, "active"))

    def test_cross_scope_duplicates_not_hidden(self):
        self.setup_scopes()
        other = os.path.join(self.tmp, "b")
        self.write("x.md", "misma factura de hielo")
        self.write("y.md", "misma factura de hielo", base=other)
        self.brain("source", "add", "folder", self.data, "--scope", "biz:a", "--name", "a")
        self.brain("source", "add", "folder", other, "--scope", "biz:b", "--name", "b")
        self.brain("sync")
        self.assertIn("x.md", self.brain("search", "factura hielo"))
        out = self.brain("dups", "--cross")
        self.assertIn("biz:a", out)
        self.assertIn("(ámbito no legible)", out)

    def test_digest_promotes_key_documents_only(self):
        self.setup_scopes()
        self.write("TRASPASO.md", "Decisión: el recuento empieza por la cámara")
        self.write("docs/guia.md", "Guía de uso")
        self.write("Gastos Triana/4Trimestre/Makro/factura-1.pdf", "x")
        self.write("notas.txt", "cosas varias")
        self.brain("source", "add", "folder", self.data, "--scope", "project:a", "--name", "docs")
        self.brain("sync")
        out = self.brain("digest")
        self.assertIn("clave 2", out)
        self.assertIn("pendientes 2", out)
        self.assertIn("operativos 1", out)
        self.assertNotIn("factura-1", out)
        self.brain("remember", "El recuento empieza por la cámara", "--kind", "decision", "--source", "docs/TRASPASO.md")
        did = [l for l in self.brain("digest").splitlines() if "guia.md" in l][0].split()[0]
        self.assertIn("pendientes 1", self.brain("digest"))
        self.brain("digest", "--done", did)
        self.assertIn("pendientes 0", self.brain("digest"))
        # Si el documento cambia, vuelve a ser candidato.
        import time as _t
        _t.sleep(1.1)
        self.write("docs/guia.md", "Guía de uso v2 con una regla nueva")
        self.brain("sync")
        self.assertIn("pendientes 1", self.brain("digest"))

    def test_path_entities_and_relations(self):
        self.setup_scopes()
        self.write("Gastos Triana/4Trimestre/Saba Tradición/f1.txt", "Factura 1")
        self.write("Gastos Triana/4Trimestre/Makro/f2.txt", "Factura 2")
        rules = os.path.join(self.tmp, "rules.json")
        with open(rules, "w") as fh:
            json.dump({"path_entities": [{"regex": "/Gastos [^/]+/[^/]*Trimestre/(?P<supplier>[^/]+)/",
                                          "rel": "supplies", "to": "Negocio A"}]}, fh)
        self.brain("source", "add", "folder", self.data, "--scope", "biz:a", "--name", "docs", "--rules", rules)
        self.brain("sync")
        out = self.brain("related", "Saba Tradición")
        self.assertIn("supplies", out)
        self.assertIn("Negocio A", out)
        self.assertIn("menciones: 1 documentos", out)

    def test_icloud_stub_not_downloaded(self):
        self.setup_scopes()
        self.write("Bodega/.factura.pdf.icloud", "stub")
        self.brain("source", "add", "folder", self.data, "--scope", "biz:a", "--name", "docs")
        self.brain("sync")
        out = self.brain("search", "factura")
        self.assertIn("factura.pdf", out)
        self.assertIn("solo metadatos", out)

    def test_broken_source_does_not_stop_others(self):
        self.setup_scopes()
        self.write("ok.md", "documento correcto")
        self.brain("source", "add", "folder", self.data, "--scope", "biz:a", "--name", "ok")
        missing = os.path.join(self.tmp, "no-existe")
        os.makedirs(missing)
        self.brain("source", "add", "folder", missing, "--scope", "biz:a", "--name", "rota")
        os.rmdir(missing)
        out = self.brain("sync", expect=1)
        self.assertIn("ok: new=1", out)
        self.assertIn("ERROR", out)


class TestMemory(BrainTestCase):
    def test_remember_dedup_correction_and_history(self):
        self.setup_scopes()
        out = self.brain("remember", "Saba factura el alquiler con retención del 19 %", "--kind", "fact",
                         "--source", "contrato.pdf", "--date", "2026-01-01", "--confidence", "1.0", "--entity", "Saba")
        self.assertIn("Guardado F1", out)
        self.assertIn("reconfirmado F1", self.brain("remember", "Saba factura el alquiler con retención del 19%",
                                                    "--source", "usuario"))
        out = self.brain("remember", "Saba factura el alquiler con retención del 19 % desde 2025", "--kind",
                         "correction", "--supersedes", "F1", "--source", "contrato-2025.pdf")
        self.assertIn("Guardado F2", out)
        out = self.brain("get", "F1")
        self.assertIn("superseded", out)
        self.assertIn("corregido por F2", out)
        out = self.brain("search", "alquiler retencion")
        self.assertIn("F2", out)
        self.assertNotIn("F1 ", out)
        self.assertIn("F1", self.brain("search", "alquiler retencion", "--all"))
        self.assertIn("menciones: 0 documentos, 2 recuerdos", self.brain("related", "Saba"))

    def test_secrets_rejected_and_pii_masked(self):
        self.setup_scopes()
        for text in ("la clave API es sk-ant-api03-abcdefghijklmnopqrstuv", "password: hunter2hunter2",
                     "token ghp_abcdefghijklmnopqrstuvwxyz0123", "postgres://user:pa55word@db.host/x"):
            self.assertIn("No se guarda", self.brain("remember", text, "--source", "usuario", expect=3))
        out = self.brain("remember", "Empleado con DNI 12345678Z e IBAN ES9121000418450200051332", "--source", "usuario")
        self.assertIn("enmascarados", out)
        conn = sqlite3.connect(os.path.join(self.home, "brain.db"))
        text = conn.execute("SELECT text FROM facts").fetchone()[0]
        self.assertNotIn("12345678Z", text)
        self.assertNotIn("ES9121000418450200051332", text)
        with open(os.path.join(self.home, "journal.jsonl")) as fh:
            self.assertNotIn("12345678Z", fh.read())

    def test_rejects_conversations_and_requires_source(self):
        self.setup_scopes()
        self.brain("remember", "x" * 1300, "--source", "usuario", expect=3)
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                cli.main(["remember", "algo sin fuente"])

    def test_scope_isolation(self):
        self.setup_scopes()
        self.brain("remember", "Proveedor de hielo del negocio B: Hielos Sur", "--scope", "biz:b",
                   "--source", "usuario", "--allow-cross")
        self.brain("remember", "Proveedor de hielo del negocio A: Hielos Norte", "--scope", "biz:a", "--source", "usuario")
        out = self.brain("search", "proveedor hielo")
        self.assertIn("Hielos Norte", out)          # biz:a es legible desde project:a
        self.assertNotIn("Hielos Sur", out)          # biz:b no
        self.assertIn("biz:b (1)", out)              # solo el recuento
        self.assertIn("confidencial", self.brain("search", "hielo", "--scope", "biz:b", expect=3))
        self.assertIn("Hielos Sur", self.brain("search", "hielo", "--scope", "biz:b", "--allow-cross"))
        self.brain("remember", "dato en B sin permiso", "--scope", "biz:b", "--source", "usuario", expect=3)
        self.assertIn("confidencial", self.brain("get", "F1", expect=3))
        # private nunca aparece en el recuento de otros ámbitos
        self.brain("remember", "Mi médico es el doctor Hielo", "--scope", "private", "--source", "usuario",
                   "--allow-cross")
        self.assertNotIn("private", self.brain("search", "hielo"))

    def test_forget_and_purge(self):
        self.setup_scopes()
        self.brain("remember", "Dato erróneo que no debía guardarse", "--source", "usuario")
        self.brain("backup")
        self.brain("forget", "F1", "--reason", "error")
        self.assertIn("Sin resultados", self.brain("search", "erróneo"))
        self.brain("purge", "F1", expect=2)
        self.brain("purge", "F1", "--yes")
        for name in os.listdir(os.path.join(self.home, "backups")):
            path = os.path.join(self.home, "backups", name)
            if name.endswith(".jsonl"):
                with open(path) as fh:
                    self.assertNotIn("erróneo", fh.read())
        with open(os.path.join(self.home, "journal.jsonl")) as fh:
            self.assertNotIn("erróneo", fh.read())
        with open(os.path.join(self.home, "brain.db"), "rb") as fh:
            self.assertNotIn("erróneo".encode(), fh.read())

    def test_history_is_immutable(self):
        self.setup_scopes()
        self.brain("remember", "Hecho inmutable", "--source", "usuario")
        conn = sqlite3.connect(os.path.join(self.home, "brain.db"))
        with self.assertRaises(sqlite3.DatabaseError):
            conn.execute("DELETE FROM fact_history")
        with self.assertRaises(sqlite3.DatabaseError):
            conn.execute("UPDATE fact_history SET event='x'")


class TestRecovery(BrainTestCase):
    def test_corruption_recovery_and_rebuild(self):
        self.setup_scopes()
        self.brain("remember", "Primer hecho antes de la copia", "--source", "usuario")
        self.brain("backup")
        self.brain("remember", "Segundo hecho después de la copia", "--source", "usuario")
        dbp = os.path.join(self.home, "brain.db")
        for suffix in ("-wal", "-shm"):
            if os.path.exists(dbp + suffix):
                os.remove(dbp + suffix)
        with open(dbp, "r+b") as fh:
            fh.seek(0)
            fh.write(b"\x00" * 4096)  # base destrozada
        self.assertIn("Restaurada", self.brain("recover"))
        out = self.brain("search", "hecho copia")
        self.assertIn("Primer hecho", out)
        self.assertIn("Segundo hecho", out)  # recuperado desde el diario
        self.assertIn("Base reconstruida con", self.brain("rebuild"))
        self.assertIn("Segundo hecho", self.brain("search", "segundo"))
        self.assertIn("ok", self.brain("check"))

    def test_restore_keeps_later_memories(self):
        self.setup_scopes()
        self.brain("remember", "Antes", "--source", "usuario")
        path = self.brain("backup").split(": ", 1)[1].strip()
        self.brain("remember", "Después de la copia", "--source", "usuario")
        self.brain("restore", path)
        self.assertIn("Después", self.brain("search", "despues copia"))

    def test_export_import_roundtrip(self):
        self.setup_scopes()
        self.brain("entity", "add", "Saba", "--type", "supplier", "--alias", "SABA S.L.")
        self.brain("relate", "Saba", "supplies", "Negocio A")
        self.brain("remember", "Saba entrega los lunes", "--source", "usuario", "--entity", "Saba")
        exp = os.path.join(self.tmp, "export.jsonl")
        self.brain("export", exp)
        other = os.path.join(self.tmp, "otra")
        os.environ["BRAIN_HOME"] = other
        self.brain("init")
        self.brain("scope", "add", "project:a")
        os.chdir(self.proj)
        self.brain("project", "add", self.proj, "project:a")
        self.assertIn("Importados 4", self.brain("import", exp))
        self.assertIn("supplies", self.brain("related", "SABA S.L."))


class TestClaudeIntegration(BrainTestCase):
    def test_install_preserves_existing_and_is_idempotent(self):
        claude = os.path.join(self.fake_home, ".claude")
        os.makedirs(claude)
        original = "# Mis reglas\n\n- Responder en español.\n"
        with open(os.path.join(claude, "CLAUDE.md"), "w") as fh:
            fh.write(original)
        with open(os.path.join(claude, "settings.json"), "w") as fh:
            json.dump({"hooks": {"Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "x"}]}]},
                       "permissions": {"allow": ["Skill"]}}, fh)
        self.brain("init")
        self.brain("install-claude", "--claude-dir", claude, "--brain-cmd", "brain", "--hooks", "--permissions")
        self.brain("install-claude", "--claude-dir", claude, "--brain-cmd", "brain", "--hooks", "--permissions")
        text = read(os.path.join(claude, "CLAUDE.md"))
        self.assertTrue(text.startswith(original))
        self.assertEqual(text.count(claude_integration.START), 1)
        self.assertLess(len(text.split()), 400)  # bloque compacto
        settings = json.loads(read(os.path.join(claude, "settings.json")))
        self.assertEqual(settings["hooks"]["Stop"][0]["hooks"][0]["command"], "x")
        self.assertEqual(len(settings["hooks"]["SessionStart"]), 1)
        self.assertIn("Skill", settings["permissions"]["allow"])
        self.assertTrue(os.path.exists(os.path.join(claude, "skills", "brain", "SKILL.md")))
        self.brain("install-claude", "--claude-dir", claude, "--brain-cmd", "brain", "--uninstall")
        self.assertEqual(read(os.path.join(claude, "CLAUDE.md")), original)
        settings = json.loads(read(os.path.join(claude, "settings.json")))
        self.assertNotIn("SessionStart", settings["hooks"])
        self.assertEqual(settings["permissions"]["allow"], ["Skill"])
        self.assertFalse(os.path.exists(os.path.join(claude, "skills", "brain")))

    def test_claude_memory_adapter_reads_existing_memories(self):
        claude = os.path.join(self.fake_home, ".claude")
        self.write("CLAUDE.md", "Preferencia global: commits en español", base=claude)
        self.setup_scopes()
        import re
        enc = re.sub(r"[^A-Za-z0-9]", "-", self.proj)  # codificación de Claude Code
        self.write(os.path.join("projects", enc, "memory", "notas.md"), "El proyecto A usa pnpm", base=claude)
        self.write("CLAUDE.md", "Reglas del proyecto A: cifras con local y periodo", base=self.proj)
        cfg = config.load_config(self.home)
        cfg["sources"][0]["roots"] = [self.proj]
        config.save_config(cfg, self.home)
        self.brain("sync")
        conn = sqlite3.connect(os.path.join(self.home, "brain.db"))
        rows = dict(conn.execute("SELECT uri, scope FROM documents"))
        self.assertEqual(rows[os.path.join(claude, "CLAUDE.md")], "shared")
        self.assertEqual(rows[os.path.join(self.proj, "CLAUDE.md")], "project:a")
        self.assertEqual(rows[os.path.join(claude, "projects", enc, "memory", "notas.md")], "project:a")
        self.assertIn("pnpm", self.brain("search", "pnpm"))

    def test_prompt_recall_and_stop_reminder(self):
        self.setup_scopes()
        self.brain("remember", "Las conservas se cuentan en latas, nunca en cajas", "--kind", "decision", "--source", "usuario")
        self.brain("remember", "El pan llega a las ocho", "--source", "usuario")
        old = sys.stdin
        try:
            sys.stdin = io.StringIO(json.dumps({"prompt": "Prepara el recuento de conservas en latas del almacén"}))
            out = self.brain("hook", "prompt", stdout_only=True)
            self.assertIn("latas", out)
            self.assertNotIn("pan", out)
            sys.stdin = io.StringIO(json.dumps({"prompt": "hola"}))
            self.assertEqual(self.brain("hook", "prompt", stdout_only=True), "")
            tr = os.path.join(self.tmp, "t.jsonl")
            with open(tr, "w") as fh:
                fh.write(json.dumps({"type": "user", "message": {"content": "arregla el bug"}}) + "\n")
                for i in range(9):
                    name = "Edit" if i == 0 else "Bash"
                    fh.write(json.dumps({"type": "assistant", "message": {"content": [
                        {"type": "tool_use", "name": name, "input": {"command": "ls"}}]}}) + "\n")
            sys.stdin = io.StringIO(json.dumps({"transcript_path": tr, "stop_hook_active": False}))
            self.assertIn('"decision": "block"', self.brain("hook", "stop", stdout_only=True))
            sys.stdin = io.StringIO(json.dumps({"transcript_path": tr, "stop_hook_active": True}))
            self.assertEqual(self.brain("hook", "stop", stdout_only=True), "")  # nunca en bucle
            with open(tr, "a") as fh:
                fh.write(json.dumps({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": "brain remember 'x' --source y"}}]}}) + "\n")
            sys.stdin = io.StringIO(json.dumps({"transcript_path": tr, "stop_hook_active": False}))
            self.assertEqual(self.brain("hook", "stop", stdout_only=True), "")
        finally:
            sys.stdin = old

    def test_session_hook_is_one_line(self):
        self.setup_scopes()
        out = self.brain("hook", "session-start", stdout_only=True)
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertIn("project:a", out)


class TestAdapters(BrainTestCase):
    def test_git_jsonl_mail_and_database(self):
        self.setup_scopes()
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q", repo], check=True)
        self.write("README.md", "Repositorio de prueba con decisiones de arquitectura", base=repo)
        self.write("secreto.md", "no versionado", base=repo)
        self.write(".gitignore", "secreto.md\n", base=repo)
        subprocess.run(["git", "-C", repo, "add", "README.md", ".gitignore"], check=True)
        subprocess.run(["git", "-C", repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm",
                        "Decisión: usar SQLite"], check=True)
        self.brain("source", "add", "git", repo, "--scope", "project:a", "--name", "repo")
        inbox = self.write("gmail.jsonl", json.dumps({"uri": "gmail:thread/abc", "title": "Factura Makro noviembre",
                                                      "date": "2026-11-20", "text": "Remitente makro.es; adjunto PDF"}) + "\n")
        self.brain("source", "add", "jsonl", inbox, "--scope", "biz:a", "--name", "gmail")
        mbox = os.path.join(self.tmp, "Correo.mbox")
        with open(mbox, "w") as fh:
            fh.write("From a@b Sat Jan  1 00:00:00 2026\nSubject: Pedido de cervezas\nFrom: prov@cerveza.es\n"
                     "Message-ID: <1@x>\nDate: Sat, 1 Jan 2026 00:00:00 +0000\n\nCuerpo privado que no se indexa\n\n")
        self.brain("source", "add", "mail", mbox, "--scope", "biz:a", "--name", "mail")
        sq = os.path.join(self.tmp, "app.db")
        c = sqlite3.connect(sq)
        c.execute("CREATE TABLE facturas (id INTEGER, proveedor TEXT, total REAL)")
        c.execute("INSERT INTO facturas VALUES (1, 'Makro', 99.5)")
        c.commit()
        c.close()
        before = hashlib.sha256(read(sq, "rb")).hexdigest()
        self.brain("source", "add", "database", sq, "--scope", "project:a", "--name", "appdb", "--engine", "sqlite")
        self.brain("sync")
        self.assertIn("README.md", self.brain("search", "arquitectura"))
        self.assertIn("Historial Git", self.brain("search", "usar sqlite"))
        self.assertIn("Sin resultados", self.brain("search", "versionado"))
        self.assertIn("Factura Makro", self.brain("search", "makro noviembre"))
        self.assertIn("Pedido de cervezas", self.brain("search", "cervezas"))
        self.assertIn("Sin resultados", self.brain("search", "cuerpo privado"))
        out = self.brain("search", "facturas proveedor")
        self.assertIn("main.facturas", out)
        self.assertNotIn("99.5", out)
        self.assertEqual(before, hashlib.sha256(read(sq, "rb")).hexdigest())

    def test_docx_and_synonyms(self):
        import zipfile
        self.setup_scopes()
        path = os.path.join(self.data, "contrato.docx")
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("word/document.xml", "<w:document><w:p><w:t>Contrato de suministro con el supplier"
                                             " Hielos</w:t></w:p></w:document>")
        self.brain("source", "add", "folder", self.data, "--scope", "biz:a", "--name", "docs")
        self.brain("sync")
        self.assertIn("contrato.docx", self.brain("search", "proveedor hielos"))  # sinónimo proveedor→supplier
        self.assertIn("contrato.docx", self.brain("search", "suministró"))         # sin acentos / prefijo


class TestEmbeddings(BrainTestCase):
    """Simula Ollama en 127.0.0.1 para probar la ruta de vectores sin dependencias externas."""

    def test_vector_search_finds_semantic_match(self):
        import http.server
        import threading

        concepts = {"cerveza": 0, "birra": 0, "cana": 0, "hielo": 1, "frio": 1, "pan": 2}

        class Fake(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                vecs = []
                for text in body["input"]:
                    v = [0.01, 0.01, 0.01]
                    for w in text.lower().split():
                        if w.strip(".,") in concepts:
                            v[concepts[w.strip(".,")]] += 1.0
                    vecs.append(v)
                data = json.dumps({"embeddings": vecs}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            self.setup_scopes()
            cfg = config.load_config(self.home)
            cfg["embeddings"] = {"backend": "ollama", "model": "fake", "url": "http://127.0.0.1:%d" % srv.server_port}
            config.save_config(cfg, self.home)
            self.brain("remember", "El proveedor de birra entrega los jueves", "--source", "usuario")
            self.brain("remember", "El pan llega a las ocho", "--source", "usuario")
            self.assertIn("Vectores actualizados: 2", self.brain("embed", "--quiet"))
            out = self.brain("search", "cerveza", "-n", "1")  # ninguna palabra en común: solo vectores
            self.assertIn("birra", out)
            self.assertIn("Vectores actualizados: 0", self.brain("embed", "--quiet"))  # incremental
        finally:
            srv.shutdown()
            srv.server_close()

    def test_remote_embedding_endpoint_refused(self):
        from claude_brain import search as se
        with self.assertRaises(RuntimeError):
            se.embed_texts({"embeddings": {"backend": "ollama", "url": "https://api.example.com"}}, ["x"])


class TestClaudeMemoryIsolation(BrainTestCase):
    def test_unconfigured_project_memory_is_not_shared(self):
        """La memoria automática de un proyecto sin regla no puede acabar en 'shared' (visible desde todos)."""
        self.setup_scopes()
        other = os.path.join(self.fake_home, "otro-proyecto")
        os.makedirs(os.path.join(other, ".git"))
        enc = re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(other))
        self.write(os.path.join(".claude", "projects", enc, "memory", "m.md"), "Comisiones zanahoria afiliados",
                   base=self.fake_home)
        enc2 = re.sub(r"[^A-Za-z0-9]", "-", os.path.join(self.fake_home, "ya-no-existe"))
        self.write(os.path.join(".claude", "projects", enc2, "memory", "m.md"), "Rabanito borrado",
                   base=self.fake_home)
        self.brain("sync")
        out = self.brain("search", "zanahoria")
        self.assertNotIn("Comisiones", out)
        self.assertIn("project:otro-proyecto (1)", out)
        self.assertNotIn("Rabanito", self.brain("search", "rabanito"))
        os.chdir(other)
        self.assertIn("Comisiones", self.brain("search", "zanahoria"))


class TestPrivacy(unittest.TestCase):
    def test_patterns(self):
        self.assertTrue(privacy.is_secret_file(".env.local"))
        self.assertTrue(privacy.is_secret_file("id_ed25519"))
        self.assertTrue(privacy.is_secret_file("clave-ingesta.txt"))
        self.assertFalse(privacy.is_secret_file("factura.pdf"))
        text, found = privacy.redact("Tarjeta 4111 1111 1111 1111 y pedido 1234567890123")
        self.assertIn("[tarjeta …1111]", text)
        self.assertIn("1234567890123", text)  # no supera Luhn: no se toca
        self.assertEqual(found, ["tarjeta"])
        self.assertIn("NIE", privacy.redact("NIE X1234567L")[1])
        self.assertEqual(privacy.redact("CIF B12345678 de proveedor")[1], [])  # NIF de empresa se conserva
        self.assertTrue(privacy.find_secrets("Authorization: Bearer abcdefghijklmnop"))
        self.assertFalse(privacy.find_secrets("La clave de servicio está solo en el Mac"))


if __name__ == "__main__":
    unittest.main()
