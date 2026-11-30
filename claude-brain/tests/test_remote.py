"""Pruebas de la memoria compartida contra un Postgres REAL con `remote/schema.sql`.

Dos instalaciones independientes simulan el Mac ("local", token en archivo) y una sesión de
Claude Code Cloud ("cloud", token inyectado por un proxy). Se omiten si no hay Postgres de pruebas:
    BRAIN_TEST_PG="-h /tmp/brain-pgtest -p 55432 -U postgres"   (por defecto)
"""
import contextlib
import io
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from claude_brain import cli, remote  # noqa: E402
from pg_gateway import Gateway  # noqa: E402

PG = shlex.split(os.environ.get("BRAIN_TEST_PG", "-h /tmp/brain-pgtest -p 55432 -U postgres"))
SCHEMA = os.path.join(ROOT, "remote", "schema.sql")
ROLES = os.path.join(ROOT, "remote", "local-test-roles.sql")
DBNAME = "brain_test"


def psql(sql, db=DBNAME, check=True):
    p = subprocess.run(["psql"] + PG + ["-d", db, "-At", "-q", "-v", "ON_ERROR_STOP=1"], input=sql,
                       capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(p.stderr)
    return p


def pg_available():
    try:
        return psql("select 1", db="postgres", check=False).returncode == 0
    except OSError:
        return False


CLOUD_TOKEN = "cloud-token-" + "x" * 40  # solo vive en la "pasarela/proxy" de la prueba


@unittest.skipUnless(pg_available(), "sin Postgres de pruebas")
class TestSharedMemory(unittest.TestCase):
    def setUp(self):
        psql("drop database if exists %s" % DBNAME, db="postgres")
        psql("create database %s" % DBNAME, db="postgres")
        with open(ROLES) as a, open(SCHEMA) as b:
            psql(a.read() + "\n" + b.read())
        psql("""select brain.create_enrollment('CODE-MAC', 'mac-migue', array['shared','project:*','biz:*','private'],
                                                array['shared','project:*','biz:*','private']);
                select brain.create_enrollment('CODE-CLOUD', 'cloud-default', array['shared','project:a','biz:a'],
                                                array['shared','project:a','biz:a']);""")
        self.gw = Gateway(PG + ["-d", DBNAME], inject_token=CLOUD_TOKEN, placeholder=remote.PROXY_PLACEHOLDER).start()
        self.tmp = tempfile.mkdtemp(prefix="brain-remote-")
        self._env = dict(os.environ)
        for var in ("BRAIN_REMOTE_URL", "BRAIN_REMOTE_KEY", "BRAIN_TOKEN_MODE", "BRAIN_TOKEN"):
            os.environ.pop(var, None)  # nunca apuntar las pruebas al almacén real del entorno Cloud
        self.cwd = os.getcwd()
        self.proj = os.path.join(self.tmp, "proj-a")
        os.makedirs(self.proj)
        self.homes = {}
        for name, mode, code in (("mac", "file", "CODE-MAC"), ("cloud", "proxy", "CODE-CLOUD")):
            home = os.path.join(self.tmp, name)
            self.homes[name] = home
            self.use(name)
            self.brain("init")
            for sc in ("biz:a", "biz:b"):
                self.brain("scope", "add", sc)
            self.brain("scope", "add", "project:a", "--reads", "biz:a")
            self.brain("project", "add", self.proj, "project:a")
            self.brain("remote", "configure", "--url", self.gw.url, "--key", "sb_publishable_test", "--token", mode)
            self.assertIn("Alta correcta", self.brain("remote", "enroll", "--code", code))

    def tearDown(self):
        self.gw.stop()
        os.chdir(self.cwd)
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def use(self, name):
        os.environ["BRAIN_HOME"] = self.homes[name]
        os.environ["BRAIN_DEVICE_KIND"] = "local" if name == "mac" else "cloud"
        os.environ["HOME"] = self.homes[name] + "-home"
        os.chdir(self.proj)

    def brain(self, *args, expect=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        if expect is not None:
            self.assertEqual(code, expect, "%s -> %s\n%s%s" % (args, code, out.getvalue(), err.getvalue()))
        return out.getvalue() + err.getvalue()

    def test_decision_flows_both_ways_with_provenance_and_offline(self):
        # 1) Decisión registrada en el Mac -> aparece en Cloud.
        self.use("mac")
        self.brain("remember", "Decisión: el recuento físico empieza por la cámara de bebidas", "--kind", "decision",
                   "--source", "usuario", "--date", "2026-11-30", "--confidence", "0.9")
        self.brain("remember", "Mi cita médica es el martes", "--scope", "private", "--source", "usuario", "--allow-cross")
        push = json.loads(self.brain("remote", "push"))
        self.assertEqual(push["accepted"], 1)
        self.assertEqual(push["skipped_scope"], 1)  # 'private' nunca sale del equipo
        self.use("cloud")
        self.assertIn('"applied": 1', self.brain("remote", "pull"))
        out = self.brain("search", "recuento camara bebidas")
        self.assertIn("recuento físico", out)
        self.assertIn("·desde local", out)  # procedencia visible
        self.assertNotIn("médica", self.brain("search", "cita medica", "--scope", "private", "--allow-cross"))
        self.assertIn("recuento", self.brain("remote", "search", "recuento bebidas"))

        # 2) Cloud sin conexión: lee de la caché y encola la corrección.
        self.gw.stop()
        fid = self.brain("search", "recuento", "--type", "fact").split()[0]
        self.brain("remember", "Decisión corregida: el recuento empieza por el almacén seco", "--kind", "correction",
                   "--supersedes", fid, "--source", "usuario")
        self.assertIn("Sin conexión", self.brain("remote", "push", expect=4))
        self.assertIn("almacén seco", self.brain("search", "recuento"))
        self.assertIn("sin conexión", self.brain("hook", "session-start"))

        # 3) Vuelve la conexión: se envía y el Mac la recibe; la original queda corregida en ambos.
        self.gw = Gateway(PG + ["-d", DBNAME], inject_token=CLOUD_TOKEN, placeholder=remote.PROXY_PLACEHOLDER,
                          ).start()
        for name in ("mac", "cloud"):
            self.use(name)
            self.brain("remote", "configure", "--url", self.gw.url)
        self.use("cloud")
        self.assertEqual(json.loads(self.brain("remote", "push"))["accepted"], 1)
        self.use("mac")
        self.brain("remote", "sync")
        out = self.brain("search", "recuento")
        self.assertIn("almacén seco", out)
        self.assertNotIn("cámara de bebidas", out)
        self.assertIn("superseded", self.brain("search", "recuento", "--all"))
        row = psql("select status from brain.facts where text like '%cámara de bebidas%'").stdout.strip()
        self.assertEqual(row, "superseded")
        # El proxy inyectó el token real: la sesión Cloud nunca lo tuvo.
        self.assertTrue(all(tok != CLOUD_TOKEN for _, tok in self.gw.requests if tok == remote.PROXY_PLACEHOLDER))
        self.assertFalse(os.path.exists(os.path.join(self.homes["cloud"], "remote.token")))
        self.assertTrue(os.path.exists(os.path.join(self.homes["mac"], "remote.token")))

    def test_dedup_conflicts_and_resolution_converge(self):
        self.use("mac")
        self.brain("remember", "Makro reparte los jueves", "--source", "albarán")
        self.brain("remote", "sync")
        self.use("cloud")
        self.brain("remote", "sync")
        base = self.brain("search", "makro", "--type", "fact").split()[0]
        # Mismo hecho registrado a la vez en los dos sitios -> uno solo, el mismo en ambos.
        for name in ("mac", "cloud"):
            self.use(name)
            self.brain("remember", "Saba factura el alquiler el día 1", "--source", "contrato")
        for name in ("mac", "cloud", "mac"):
            self.use(name)
            self.brain("remote", "sync")
        canon = set()
        for name in ("mac", "cloud"):
            self.use(name)
            c = sqlite3.connect(os.path.join(self.homes[name], "brain.db"))
            rows = c.execute("SELECT uid, status FROM facts WHERE text LIKE 'Saba%' ORDER BY uid").fetchall()
            c.close()
            self.assertEqual(sorted(r[1] for r in rows), ["active", "merged"])
            canon.add([r[0] for r in rows if r[1] == "active"][0])
        self.assertEqual(len(canon), 1)
        self.assertEqual(psql("select count(*) from brain.facts where text like 'Saba%' and status='active'").stdout.strip(), "1")
        # Correcciones concurrentes del mismo recuerdo -> conflicto visible y resoluble.
        self.use("mac")
        mac_base = self.brain("search", "makro jueves", "--type", "fact").split()[0]
        self.brain("remember", "Makro reparte los viernes", "--kind", "correction", "--supersedes", mac_base, "--source", "Mac")
        self.use("cloud")
        self.brain("remember", "Makro reparte los miércoles", "--kind", "correction", "--supersedes", base, "--source", "Cloud")
        for name in ("mac", "cloud", "mac"):
            self.use(name)
            self.brain("remote", "sync")
        self.assertIn("Corrigen a la vez", self.brain("conflicts"))
        keep = [line for line in self.brain("conflicts").splitlines() if "viernes" in line][0].split()[0]
        self.assertIn("se mantiene", self.brain("resolve", keep))
        self.brain("remote", "sync")
        self.use("cloud")
        self.brain("remote", "sync")
        self.assertIn("Sin conflictos", self.brain("conflicts"))
        out = self.brain("search", "makro reparte")
        self.assertIn("viernes", out)
        self.assertNotIn("miércoles", out)

    def test_permissions_secrets_and_immutability(self):
        self.use("cloud")
        # El token de Cloud no puede escribir en biz:b (aunque la caché local lo permita con --allow-cross).
        self.brain("remember", "Dato de B", "--scope", "biz:b", "--source", "usuario", "--allow-cross")
        res = json.loads(self.brain("remote", "push"))
        self.assertEqual(res["rejected"], 1)
        self.assertIn("sin permiso", json.dumps(remote.load_state(self.homes["cloud"])["rejected"], ensure_ascii=False))
        # Ni leerlo: el Mac escribe en biz:b y Cloud no lo recibe.
        self.use("mac")
        self.brain("remember", "Proveedor exclusivo de B: Hielos Sur", "--scope", "biz:b", "--source", "u", "--allow-cross")
        self.brain("remote", "push")
        self.use("cloud")
        self.brain("remote", "pull")
        self.assertNotIn("Hielos Sur", self.brain("search", "hielos", "--scope", "biz:b", "--allow-cross"))
        # Un secreto que esquive al cliente lo rechaza también el servidor.
        evt = {"op": "remember", "uid": "f-x", "scope": "shared", "kind": "fact", "text": "clave sk-ant-api03-AAAAAAAAAAAAAAAAAAAA",
               "source": "x", "at": "2026-11-30T10:00:00Z", "confidence": 0.5, "origin": "test", "event_id": "a" * 64}
        res = remote.rpc(self.homes["cloud"], {"remote": {"url": self.gw.url, "key": "sb_publishable_test", "token": "proxy"}},
                         "brain_push", {"events": [evt]})
        self.assertEqual(res["rejected"][0]["reason"], "contiene un posible secreto")
        # Token falso, código reutilizado y diario inmutable.
        with self.assertRaises(remote.RemoteError):
            remote.rpc(self.homes["mac"], {"remote": {"url": self.gw.url, "key": "sb_publishable_test"}},
                       "brain_whoami", {}, token="t" * 40)
        with self.assertRaises(remote.RemoteError):
            remote.rpc(self.homes["mac"], {"remote": {"url": self.gw.url, "key": "sb_publishable_test"}},
                       "brain_enroll", {"code": "CODE-MAC"}, token="n" * 40)
        self.assertNotEqual(psql("update brain.events set scope='shared'", check=False).returncode, 0)
        self.assertNotEqual(psql("delete from brain.events", check=False).returncode, 0)
        # anon no puede leer las tablas directamente.
        p = psql("set role anon; select count(*) from brain.events", check=False)
        self.assertNotEqual(p.returncode, 0)
        # En la base solo hay hashes de tokens.
        tokens = psql("select token_sha256 from brain.clients").stdout
        self.assertNotIn(CLOUD_TOKEN, tokens)

    def test_future_projects_wildcard_and_private_never_stored(self):
        future = os.path.join(self.tmp, "proyecto-nuevo")
        os.makedirs(future)
        subprocess.run(["git", "init", "-q", future], check=True)
        self.use("mac")
        os.chdir(future)
        self.assertIn("project:proyecto-nuevo", self.brain("context"))  # ámbito propio sin configurar nada
        self.brain("remember", "El proyecto nuevo usa SQLite", "--source", "README")
        self.assertEqual(json.loads(self.brain("remote", "push"))["accepted"], 1)  # project:* lo permite
        # 'private' nunca se guarda en el servidor, aunque el token lo incluya y el cliente lo intente.
        evt = {"op": "remember", "uid": "f-p", "scope": "private", "kind": "fact", "text": "personal", "source": "x",
               "at": "2026-11-30T10:00:00Z", "confidence": 0.5, "origin": "t", "event_id": "b" * 64}
        res = remote.rpc(self.homes["mac"], {"remote": {"url": self.gw.url, "key": "sb_publishable_test"}},
                         "brain_push", {"events": [evt]})
        self.assertEqual(len(res["rejected"]), 1)
        # Cloud (sin project:*) no recibe el proyecto nuevo.
        self.use("cloud")
        self.brain("remote", "pull")
        os.chdir(future)
        self.assertIn("Sin resultados", self.brain("search", "sqlite"))

    def test_cache_survives_rebuild_and_incremental_pull(self):
        self.use("mac")
        for i in range(30):
            self.brain("remember", "Hecho de prueba número %d sobre el almacén" % i, "--source", "test")
        self.brain("remote", "push")
        self.use("cloud")
        self.assertIn('"applied": 30', self.brain("remote", "pull"))
        self.assertIn('"received": 0', self.brain("remote", "pull"))  # incremental: nada se repite
        self.gw.stop()
        self.brain("rebuild")
        self.assertIn("número 7", self.brain("search", "numero 7 almacen"))  # caché offline desde el diario
        self.gw = Gateway(PG + ["-d", DBNAME], inject_token=CLOUD_TOKEN, placeholder=remote.PROXY_PLACEHOLDER).start()

    def test_mcp_server_roundtrip(self):
        self.use("mac")
        self.brain("remember", "Decisión: usar unidades de lata para conservas en el recuento", "--kind", "decision",
                   "--source", "usuario")
        env = dict(os.environ, PYTHONPATH=ROOT)
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "memory_search", "arguments": {"query": "lata conservas"}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                 "params": {"name": "memory_remember", "arguments": {"text": "token=abcdef123456", "kind": "fact", "source": "x"}}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "memory_sync", "arguments": {}}}]
        p = subprocess.run([sys.executable, "-m", "claude_brain", "mcp"], input="\n".join(json.dumps(m) for m in msgs) + "\n",
                           capture_output=True, text=True, env=env, cwd=self.proj, timeout=60)
        replies = {r["id"]: r for r in map(json.loads, p.stdout.splitlines())}
        self.assertEqual(replies[1]["result"]["serverInfo"]["name"], "claude-brain")
        self.assertIn("memory_remember", [t["name"] for t in replies[2]["result"]["tools"]])
        self.assertIn("unidades de lata", replies[3]["result"]["content"][0]["text"])
        self.assertTrue(replies[4]["result"]["isError"])
        self.assertIn('"accepted": 1', replies[5]["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
