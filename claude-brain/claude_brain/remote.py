"""Sincronización con el almacén remoto compartido (Supabase/PostgREST, funciones brain_*).

Modelo:
- Solo se sincronizan EVENTOS de memoria (recuerdos, correcciones, entidades, relaciones). Los documentos
  indexados se quedan en cada equipo (sus originales no existen en el otro entorno).
- push: eventos del diario local creados en ESTE equipo (procedencia = device_id), en lotes, idempotente
  por event_id. Los rechazados (sin permiso, posible secreto…) se anotan y no bloquean la cola.
- pull: eventos nuevos (seq > cursor) de los ámbitos que el token puede leer; se aplican y se añaden al
  diario local, que hace de caché autorizada para trabajar sin conexión.
- Sin conexión: todo sigue funcionando sobre la caché; la cola se envía en la siguiente sincronización.

Credenciales:
- token "file": ~/.claude-brain/remote.token (0600), generado en el propio equipo al darse de alta.
- token "env": variable BRAIN_TOKEN.
- token "proxy": Claude Code Cloud; el proxy de red inyecta la cabecera x-brain-token (el valor real
  nunca llega a la sesión). Se envía un marcador que el proxy sustituye.
"""
from __future__ import annotations

import json
import os
import secrets
import socket
import ssl
import tempfile
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from . import db as dbm
from . import memory

PROXY_PLACEHOLDER = "brain-token-injected-by-proxy-0000000000"


class RemoteError(RuntimeError):
    pass


class Offline(RemoteError):
    pass


def remote_cfg(cfg: Dict[str, Any]) -> Dict[str, Any]:
    r = dict(cfg.get("remote") or {})
    r["url"] = (os.environ.get("BRAIN_REMOTE_URL") or r.get("url") or "").rstrip("/")
    r["key"] = os.environ.get("BRAIN_REMOTE_KEY") or r.get("key") or ""
    r["token"] = os.environ.get("BRAIN_TOKEN_MODE") or r.get("token") or "file"
    r.setdefault("exclude_scopes", ["private"])
    r.setdefault("timeout", 8)
    return r


def configured(cfg: Dict[str, Any]) -> bool:
    r = remote_cfg(cfg)
    return bool(r["url"] and r["key"])


def state_path(home: str) -> str:
    return os.path.join(home, "remote-state.json")


def load_state(home: str) -> Dict[str, Any]:
    try:
        with open(state_path(home), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"push_line": 0, "pull_seq": 0, "rejected": {}}


def save_state(home: str, st: Dict[str, Any]) -> None:
    fd, tmp = tempfile.mkstemp(dir=home, prefix=".remote-state-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(st, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, state_path(home))


def token_path(home: str) -> str:
    return os.path.join(home, "remote.token")


def _token(home: str, r: Dict[str, Any]) -> str:
    mode = r["token"]
    if mode == "proxy":
        return PROXY_PLACEHOLDER
    if mode == "env":
        tok = os.environ.get("BRAIN_TOKEN", "")
    else:
        try:
            with open(token_path(home), "r", encoding="utf-8") as fh:
                tok = fh.read().strip()
        except OSError:
            tok = ""
    if not tok:
        raise RemoteError("Este equipo no está dado de alta en el almacén remoto (`brain remote enroll --code ...`).")
    return tok


def _ssl_context() -> Optional[ssl.SSLContext]:
    for var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS"):
        path = os.environ.get(var)
        if path and os.path.exists(path):
            return ssl.create_default_context(cafile=path)
    return None


def rpc(home: str, cfg: Dict[str, Any], fn: str, args: Dict[str, Any], token: Optional[str] = None) -> Any:
    r = remote_cfg(cfg)
    if not (r["url"] and r["key"]):
        raise RemoteError("Almacén remoto no configurado (`brain remote configure`).")
    headers = {"content-type": "application/json", "apikey": r["key"], "x-brain-token": token or _token(home, r)}
    if not r["key"].startswith("sb_"):  # claves antiguas (JWT anon) también van como Bearer
        headers["authorization"] = "Bearer " + r["key"]
    req = urllib.request.Request("%s/rest/v1/rpc/%s" % (r["url"], fn), data=json.dumps(args).encode(),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=float(r["timeout"]), context=_ssl_context()) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:400].decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("message", detail)
        except ValueError:
            pass
        raise RemoteError("HTTP %s: %s" % (exc.code, detail))
    except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as exc:
        raise Offline("Sin conexión con el almacén remoto (%s)." % getattr(exc, "reason", exc))
    return json.loads(body or b"null")


# ------------------------------------------------------------------ operaciones

def enroll(home: str, cfg: Dict[str, Any], code: str) -> Dict[str, Any]:
    r = remote_cfg(cfg)
    if r["token"] == "proxy":
        return rpc(home, cfg, "brain_enroll", {"code": code})
    if os.path.exists(token_path(home)):
        raise RemoteError("Este equipo ya tiene token (%s). Bórralo solo si quieres darte de alta de nuevo." % token_path(home))
    tok = secrets.token_urlsafe(32)
    res = rpc(home, cfg, "brain_enroll", {"code": code}, token=tok)
    fd = os.open(token_path(home), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(tok + "\n")
    return res


def _journal_events(home: str, start: int):
    path = memory.journal_path(home)
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for n, line in enumerate(fh):
            if n < start or not line.strip():
                continue
            yield n, json.loads(line)


def pending(home: str, cfg: Dict[str, Any]) -> int:
    me = memory.device_id(home)
    st = load_state(home)
    excl = set(remote_cfg(cfg)["exclude_scopes"])
    return sum(1 for _, ev in _journal_events(home, st.get("push_line", 0))
               if ev.get("origin", me) == me and _scope(ev) not in excl)


def _scope(ev: Dict[str, Any]) -> str:
    return ev.get("scope") or ""


def _wire(ev: Dict[str, Any], me: str) -> Dict[str, Any]:
    out = dict(ev)
    out.setdefault("origin", me)
    out["event_id"] = ev.get("event_id") or memory.event_id(ev)
    if out.get("at") and not out["at"].endswith("Z") and "+" not in out["at"][10:]:
        import time
        out["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(dbm.to_epoch(out["at"])))  # eventos antiguos
    return out


def push(conn, home: str, cfg: Dict[str, Any], batch: int = 200) -> Dict[str, Any]:
    me = memory.device_id(home)
    st = load_state(home)
    excl = set(remote_cfg(cfg)["exclude_scopes"])
    stats = {"sent": 0, "accepted": 0, "duplicate": 0, "rejected": 0, "skipped_scope": 0}
    buf: List[Dict[str, Any]] = []
    last_line = st.get("push_line", 0) - 1

    def flush(upto: int) -> None:
        if buf:
            res = rpc(home, cfg, "brain_push", {"events": buf})
            stats["sent"] += len(buf)
            stats["accepted"] += res.get("accepted", 0)
            stats["duplicate"] += res.get("duplicate", 0)
            for rej in res.get("rejected", []):
                stats["rejected"] += 1
                st.setdefault("rejected", {})[rej["event_id"]] = rej["reason"]
            buf.clear()
        st["push_line"] = upto + 1
        save_state(home, st)

    for n, ev in _journal_events(home, st.get("push_line", 0)):
        last_line = n
        if ev.get("origin", me) != me:
            continue  # recibido de otro equipo: ya está en el remoto
        if _scope(ev) in excl:
            stats["skipped_scope"] += 1
            continue
        buf.append(_wire(ev, me))
        if len(buf) >= batch:
            flush(n)
    flush(last_line)
    return stats


def pull(conn, home: str, cfg: Dict[str, Any], page: int = 500) -> Dict[str, Any]:
    st = load_state(home)
    stats = {"received": 0, "applied": 0}
    while True:
        res = rpc(home, cfg, "brain_pull", {"since": int(st.get("pull_seq", 0)), "lim": page})
        events = res.get("events") or []
        stats["received"] += len(events)
        if events:
            stats["applied"] += memory.ingest_remote(conn, home, events)
        st["pull_seq"] = int(res.get("next") or st.get("pull_seq", 0))
        save_state(home, st)
        if not res.get("more"):
            break
    return stats


def sync(conn, home: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    out = {"push": push(conn, home, cfg)}
    out["pull"] = pull(conn, home, cfg)
    return out
