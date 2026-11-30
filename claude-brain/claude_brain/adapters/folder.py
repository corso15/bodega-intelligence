"""Carpetas locales e iCloud Drive (solo lectura; no descarga archivos expulsados de iCloud)."""
from __future__ import annotations

import os
import time
from typing import Iterator, Optional

from .. import extract, privacy
from .base import Adapter, Item

ICLOUD_ROOT = "~/Library/Mobile Documents/com~apple~CloudDocs"
DEFAULT_RULES = [
    # Carpetas personales: solo metadatos y ámbito privado, salvo que la fuente diga otra cosa.
    {"glob": "*/personal/*", "scope": "private", "content": "metadata"},
    {"glob": "*/nominas/*", "content": "metadata"},
    {"glob": "*/nóminas/*", "content": "metadata"},
]


class FolderAdapter(Adapter):
    kind = "folder"

    def __init__(self, source, cfg):
        super().__init__(source, cfg)
        if not source.get("no_default_rules"):
            self.source = dict(source)
            self.source["scope_rules"] = list(source.get("scope_rules", [])) + DEFAULT_RULES

    def check(self) -> Optional[str]:
        if not os.path.isdir(self.root):
            return "La carpeta no existe o no está montada: %s" % self.root
        return None

    def items(self) -> Iterator[Item]:
        limit = int(self.cfg.get("excerpt_chars", 4000))
        max_extract = int(self.cfg.get("max_extract_mb", 25)) * 1024 * 1024
        exts = {e.lower() for e in self.source.get("extensions", [])}
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames
                                 if not privacy.is_excluded_dir(d) and not (d.startswith(".") and d != ".")
                                 and not privacy.matches_any(os.path.join(dirpath, d) + "/", self.excludes))
            for name in sorted(filenames):
                path = os.path.join(dirpath, name)
                evicted = name.startswith(".") and name.endswith(".icloud")
                if name.startswith(".") and not evicted:
                    continue
                real_name = name[1:-len(".icloud")] if evicted else name
                if privacy.is_secret_file(real_name) or privacy.matches_any(path, self.excludes):
                    continue  # secretos: ni se leen ni se registran
                if exts and os.path.splitext(real_name)[1].lower() not in exts:
                    continue
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if not os.path.isfile(path) or os.path.islink(path):
                    continue
                rel = os.path.relpath(path, self.root)
                if evicted:
                    uri = os.path.join(dirpath, real_name)
                    item = Item(uri=uri, title=real_name, size=None, mtime=st.st_mtime,
                                version="icloud-stub:%d" % int(st.st_mtime), mime=extract.guess_mime(real_name),
                                content_mode="metadata", meta={"icloud": "no descargado"})
                    yield self.apply_rules(item, os.path.join(os.path.dirname(rel), real_name))
                    continue
                item = Item(uri=path, title=name, size=st.st_size, mtime=st.st_mtime, local_path=path,
                            mime=extract.guess_mime(path),
                            doc_date=time.strftime("%Y-%m-%d", time.localtime(st.st_mtime)))
                if st.st_size <= max_extract:
                    item.text = (lambda p=path: extract.extract_text(p, limit))
                yield self.apply_rules(item, rel)


class ICloudAdapter(FolderAdapter):
    kind = "icloud"

    def __init__(self, source, cfg):
        source = dict(source)
        root = source.get("root") or ""
        if not root.startswith(("/", "~")):
            source["root"] = os.path.join(ICLOUD_ROOT, root)
        super().__init__(source, cfg)
