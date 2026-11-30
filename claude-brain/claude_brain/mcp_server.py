"""Servidor MCP (stdio, JSON-RPC 2.0) que expone la memoria a Claude Code.

Registro local (todas las sesiones y proyectos):
    claude mcp add --scope user brain -- ~/.claude-brain/bin/brain mcp
Las herramientas reutilizan los comandos de la CLI, con los mismos controles de ámbito y privacidad.
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
from typing import Any, Dict, List

from . import __version__

PROTOCOL = "2025-06-18"

TOOLS: List[Dict[str, Any]] = [
    {"name": "memory_search",
     "description": "Busca en la memoria global (recuerdos, entidades y documentos indexados) del ámbito del proyecto actual. "
                    "Devuelve una línea por resultado. Para cifras, abre el original.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string"}, "limit": {"type": "integer", "default": 6},
         "type": {"type": "string", "enum": ["doc", "fact", "entity"]}}, "required": ["query"]}},
    {"name": "memory_get", "description": "Detalle de un resultado (D<n>, F<n> o E<n>): ruta del original, historial y procedencia.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    {"name": "memory_brief", "description": "Resumen compacto del ámbito actual: decisiones, correcciones, preferencias y hechos recientes.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "memory_remember",
     "description": "Guarda conocimiento duradero y verificado (una afirmación breve, con fuente). Nunca secretos ni conversaciones.",
     "inputSchema": {"type": "object", "properties": {
         "text": {"type": "string"},
         "kind": {"type": "string", "enum": ["fact", "decision", "correction", "preference", "note"]},
         "source": {"type": "string"}, "date": {"type": "string", "description": "AAAA-MM-DD del dato"},
         "confidence": {"type": "number"}, "provisional": {"type": "boolean"},
         "supersedes": {"type": "string"}, "entity": {"type": "array", "items": {"type": "string"}}},
         "required": ["text", "kind", "source"]}},
    {"name": "memory_related", "description": "Relaciones de una entidad (proveedor, proyecto, negocio...).",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "memory_sync", "description": "Sincroniza con el almacén remoto compartido (envía pendientes y recibe novedades).",
     "inputSchema": {"type": "object", "properties": {}}},
]


def _argv(name: str, a: Dict[str, Any]) -> List[str]:
    if name == "memory_search":
        argv = ["search", str(a["query"]), "-n", str(int(a.get("limit", 6)))]
        if a.get("type"):
            argv += ["--type", a["type"]]
        return argv
    if name == "memory_get":
        return ["get", str(a["id"])]
    if name == "memory_brief":
        return ["brief"]
    if name == "memory_related":
        return ["related", str(a["name"])]
    if name == "memory_sync":
        return ["remote", "sync"]
    if name == "memory_remember":
        argv = ["remember", str(a["text"]), "--kind", a.get("kind", "fact"), "--source", str(a["source"])]
        if a.get("date"):
            argv += ["--date", a["date"]]
        if a.get("confidence") is not None:
            argv += ["--confidence", str(a["confidence"])]
        if a.get("provisional"):
            argv.append("--provisional")
        if a.get("supersedes"):
            argv += ["--supersedes", a["supersedes"]]
        for e in a.get("entity") or []:
            argv += ["--entity", e]
        return argv
    raise KeyError(name)


def call_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    from . import cli
    out, err = io.StringIO(), io.StringIO()
    try:
        argv = _argv(name, args or {})
    except KeyError:
        return {"content": [{"type": "text", "text": "Herramienta desconocida: %s" % name}], "isError": True}
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(argv)
        except SystemExit as exc:  # errores de argumentos
            code = int(exc.code or 2)
    text = (out.getvalue() + err.getvalue()).strip() or "(sin salida)"
    return {"content": [{"type": "text", "text": text}], "isError": code not in (0, None)}


def handle(msg: Dict[str, Any]) -> Dict[str, Any] | None:
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:  # notificación
        return None
    if method == "initialize":
        result = {"protocolVersion": msg.get("params", {}).get("protocolVersion", PROTOCOL),
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": "claude-brain", "version": __version__},
                  "instructions": "Memoria global de apoyo: los originales y datos recientes mandan. "
                                  "Usa memory_search al empezar tareas con contexto previo y memory_remember para lo verificado."}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params") or {}
        result = call_tool(p.get("name", ""), p.get("arguments") or {})
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Método no soportado: %s" % method}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def serve(stdin=None, stdout=None) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON no válido"}}
        else:
            try:
                resp = handle(msg)
            except Exception as exc:  # nunca tumbar el servidor
                resp = {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32603, "message": str(exc)}}
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()
    return 0
