"""Pasarela de pruebas que imita la API RPC de PostgREST/Supabase sobre un Postgres real.

POST /rest/v1/rpc/<función> con cabeceras `apikey` y `x-brain-token` → ejecuta la función como rol
`anon` con `request.headers` igual que PostgREST. Opcionalmente sustituye el marcador de token por uno
real, como hace el proxy de Claude Code Cloud (`inject_token`).
Solo para pruebas: el SQL que se ejecuta es el mismo `remote/schema.sql` que irá a Supabase.
"""
import http.server
import json
import subprocess
import threading

CALLS = {
    "brain_whoami": "select public.brain_whoami()",
    "brain_enroll": "select public.brain_enroll(code => (:'args'::jsonb->>'code'))",
    "brain_push": "select public.brain_push(events => (:'args'::jsonb->'events'))",
    "brain_pull": "select public.brain_pull(since => (:'args'::jsonb->>'since')::bigint, lim => (:'args'::jsonb->>'lim')::int)",
    "brain_search": "select public.brain_search(q => (:'args'::jsonb->>'q'), "
                    "scopes => (select array_agg(x) from jsonb_array_elements_text(nullif(:'args'::jsonb->'scopes', 'null')) x), "
                    "lim => coalesce((:'args'::jsonb->>'lim')::int, 8))",
    "brain_recent": "select public.brain_recent(scope => (:'args'::jsonb->>'scope'), lim => coalesce((:'args'::jsonb->>'lim')::int, 10))",
    "brain_get": "select public.brain_get(uid => (:'args'::jsonb->>'uid'))",
}


class Gateway:
    def __init__(self, pg_args, apikey="sb_publishable_test", inject_token=None, placeholder=None):
        self.pg_args = pg_args
        self.apikey = apikey
        self.inject_token = inject_token
        self.placeholder = placeholder
        self.requests = []
        gw = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}"
                fn = self.path.rsplit("/", 1)[-1]
                headers = {k.lower(): v for k, v in self.headers.items()}
                if gw.inject_token and headers.get("x-brain-token") == gw.placeholder:
                    headers["x-brain-token"] = gw.inject_token  # como el proxy de Cloud
                gw.requests.append((fn, headers.get("x-brain-token")))
                if headers.get("apikey") != gw.apikey:
                    return self._send(401, {"message": "Invalid API key"})
                if fn not in CALLS:
                    return self._send(404, {"message": "función desconocida"})
                code, out = gw.call(fn, json.loads(body), headers)
                self._send(code, out)

            def _send(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_port
        self.thread = None

    def call(self, fn, args, headers):
        sql = ("begin;\nset local role anon;\nselect set_config('request.headers', :'hdrs', true) \\g /dev/null\n"
               + CALLS[fn] + ";\ncommit;\n")
        proc = subprocess.run(["psql"] + self.pg_args + ["-At", "-q", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose",
                                                         "-v", "args=" + json.dumps(args), "-v", "hdrs=" + json.dumps(headers)],
                              input=sql, capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            err = proc.stderr
            msg = err.split("ERROR:", 1)[-1].strip().splitlines()[0] if "ERROR:" in err else err.strip()
            return (403 if "28000" in err else 400), {"message": msg}
        lines = [x for x in proc.stdout.splitlines() if x.strip()]
        return 200, json.loads(lines[-1]) if lines else None

    def start(self):
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
