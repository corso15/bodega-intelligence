"""Registro de adaptadores. Para añadir una fuente nueva: subclase de `Adapter` con `items()`."""
from .base import Adapter, Item
from .folder import FolderAdapter, ICloudAdapter
from .sources import ADAPTERS as _BASE

ADAPTERS = dict(_BASE)
ADAPTERS["icloud"] = ICloudAdapter


def get_adapter(source, cfg) -> Adapter:
    kind = source["kind"]
    if kind not in ADAPTERS:
        raise ValueError("Tipo de fuente desconocido: %s (disponibles: %s)" % (kind, ", ".join(sorted(ADAPTERS))))
    return ADAPTERS[kind](source, cfg)


__all__ = ["Adapter", "Item", "ADAPTERS", "get_adapter", "FolderAdapter", "ICloudAdapter"]
