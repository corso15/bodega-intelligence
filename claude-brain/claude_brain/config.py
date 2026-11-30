"""Configuración local (JSON) y resolución de ámbitos.

La configuración vive en ``$BRAIN_HOME/config.json`` (por defecto ``~/.claude-brain``).
Se escribe de forma atómica y con copia previa (``config.json.bak``).
"""
from __future__ import annotations

import copy
import fnmatch
import json
import os
import tempfile
from typing import Any, Dict, List, Optional

DEFAULT_HOME = os.path.expanduser("~/.claude-brain")

DEFAULT_CONFIG: Dict[str, Any] = {
    "version": 1,
    # Cuánto texto de cada documento se guarda en el índice (extracto, no copia).
    "excerpt_chars": 4000,
    # Archivos más grandes no se leen (solo metadatos); se hashean hasta max_hash_mb.
    "max_extract_mb": 25,
    "max_hash_mb": 200,
    "backups_keep": 20,
    "auto_backup_hours": 20,
    # Ámbitos: confidential=True significa que no se mezcla con otros sin permiso.
    # reads: ámbitos que este puede leer automáticamente (p. ej. un proyecto y sus negocios).
    "scopes": {
        "shared": {"title": "Conocimiento general y preferencias operativas", "confidential": False, "reads": []},
        "private": {"title": "Datos personales", "confidential": True, "reads": []},
    },
    # Mapeo carpeta de trabajo -> ámbito (patrones glob sobre la ruta absoluta del cwd).
    "projects": [],
    "sources": [],
    "exclude_globs": [],
    "synonyms": {
        "factura": ["fra", "invoice", "albaran"],
        "proveedor": ["supplier", "vendor"],
        "nomina": ["payroll", "salario"],
        "decision": ["acuerdo", "decidido"],
        "inventario": ["stock", "existencias", "almacen"],
    },
    "embeddings": {"backend": "none", "model": "nomic-embed-text", "url": "http://127.0.0.1:11434"},
}


def brain_home() -> str:
    return os.path.expanduser(os.environ.get("BRAIN_HOME", DEFAULT_HOME))


def config_path(home: Optional[str] = None) -> str:
    return os.path.join(home or brain_home(), "config.json")


def load_config(home: Optional[str] = None) -> Dict[str, Any]:
    path = config_path(home)
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            user = json.load(fh)
        for key, value in user.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict) and key != "scopes":
                cfg[key].update(value)
            else:
                cfg[key] = value
        for name, scope in DEFAULT_CONFIG["scopes"].items():
            cfg["scopes"].setdefault(name, copy.deepcopy(scope))
    return cfg


def save_config(cfg: Dict[str, Any], home: Optional[str] = None) -> None:
    path = config_path(home)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        with open(path, "rb") as src, open(path + ".bak", "wb") as dst:
            dst.write(src.read())
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".config-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def ensure_scope(cfg: Dict[str, Any], name: str, title: str = "", confidential: bool = True) -> None:
    cfg["scopes"].setdefault(name, {"title": title or name, "confidential": confidential, "reads": []})


def slug(text: str) -> str:
    import re
    import unicodedata
    t = unicodedata.normalize("NFKD", text.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9._-]+", "-", t).strip("-")[:60] or "proyecto"


def git_root(path: str) -> Optional[str]:
    path = os.path.realpath(path)
    while True:
        if os.path.exists(os.path.join(path, ".git")):
            return path
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent


def scope_for_cwd(cfg: Dict[str, Any], cwd: Optional[str] = None) -> str:
    """Ámbito de la carpeta de trabajo actual.

    Sin regla: si está dentro de un repo Git, ámbito propio y confidencial `project:<repo>` (proyectos
    futuros separados por defecto); si no, 'shared'.
    """
    cwd = os.path.realpath(cwd or os.getcwd())
    best, best_len = "shared", -1
    for rule in cfg.get("projects", []):
        pattern = os.path.expanduser(rule["match"])
        candidates = [pattern, pattern.rstrip("/") + "/*"]
        if any(fnmatch.fnmatch(cwd, p) for p in candidates) and len(pattern) > best_len:
            best, best_len = rule["scope"], len(pattern)
    if best_len < 0 and cfg.get("auto_project_scopes", True):
        root = git_root(cwd)
        if root and root != os.path.expanduser("~"):
            best = "project:" + slug(os.path.basename(root).lstrip("-"))
            ensure_scope(cfg, best, os.path.basename(root), True)
    return best


def readable_scopes(cfg: Dict[str, Any], context: str) -> List[str]:
    """Ámbitos que se consultan sin pedir permiso desde el contexto dado."""
    scopes = cfg.get("scopes", {})
    out = [context]
    for extra in scopes.get(context, {}).get("reads", []):
        if extra not in out:
            out.append(extra)
    if "shared" not in out:
        out.append("shared")
    return out


def is_confidential(cfg: Dict[str, Any], scope: str) -> bool:
    return bool(cfg.get("scopes", {}).get(scope, {}).get("confidential", True))


def find_source(cfg: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
    for src in cfg.get("sources", []):
        if src["name"] == name:
            return src
    return None
