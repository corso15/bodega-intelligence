"""Contrato común de los adaptadores de fuentes (todos de solo lectura)."""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional

from .. import privacy


@dataclass
class Item:
    uri: str                                 # ruta absoluta o URI estable del original
    title: str
    size: Optional[int] = None
    mtime: Optional[float] = None
    version: Optional[str] = None            # etag/sha/commit si la fuente lo da; evita leer de nuevo
    sha256: Optional[str] = None             # huella del contenido (para movidos y duplicados)
    local_path: Optional[str] = None         # si es un archivo local, para hashear/extraer
    mime: Optional[str] = None
    doc_date: Optional[str] = None
    scope: Optional[str] = None              # sustituye al ámbito de la fuente (reglas por ruta)
    content_mode: Optional[str] = None       # excerpt | metadata
    text: Optional[Callable[[], Optional[str]]] = None
    meta: Dict[str, Any] = field(default_factory=dict)
    entities: List[Dict[str, str]] = field(default_factory=list)  # [{type,name,rel,to}]


class Adapter:
    kind = "base"

    def __init__(self, source: Dict[str, Any], cfg: Dict[str, Any]):
        self.source = source
        self.cfg = cfg
        self.root = os.path.expanduser(source.get("root", ""))
        self.excludes = list(cfg.get("exclude_globs", [])) + list(source.get("exclude", []))

    def check(self) -> Optional[str]:
        """Devuelve un mensaje de error si la fuente no está disponible (no lanza)."""
        return None

    def items(self) -> Iterator[Item]:
        raise NotImplementedError

    # Utilidades comunes -------------------------------------------------
    def apply_rules(self, item: Item, rel_path: str) -> Item:
        """Reglas de ámbito/contenido y entidades por ruta, definidas en la fuente."""
        probe = "/" + rel_path.replace(os.sep, "/")
        for rule in self.source.get("scope_rules", []):
            if privacy.matches_any(probe, [rule["glob"]]):
                if rule.get("scope"):
                    item.scope = rule["scope"]
                if rule.get("content"):
                    item.content_mode = rule["content"]
                break
        for rule in self.source.get("path_entities", []):
            m = re.search(rule["regex"], probe)
            if m:
                for etype, name in m.groupdict().items():
                    if name and not name.startswith("."):
                        item.entities.append({"type": etype, "name": name.strip(),
                                              "rel": rule.get("rel", ""), "to": rule.get("to", "")})
        return item


def stable_hash(*parts: Any) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(repr(p).encode("utf-8", "replace"))
        h.update(b"\x00")
    return h.hexdigest()
