"""Extracción de texto de solo lectura. Devuelve un extracto acotado, nunca el documento entero."""
from __future__ import annotations

import email
import email.policy
import hashlib
import html
import mimetypes
import os
import re
import shutil
import subprocess
import zipfile
from typing import Optional, Tuple

TEXT_EXT = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".xml", ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".sql", ".sh", ".rb", ".go", ".rs", ".java",
    ".kt", ".swift", ".c", ".h", ".cpp", ".css", ".scss", ".log", ".rst", ".tex", ".org",
}
HTML_EXT = {".html", ".htm"}
OOXML = {".docx": ("word/document.xml",), ".pptx": ("ppt/slides/",), ".xlsx": ("xl/sharedStrings.xml",),
         ".odt": ("content.xml",), ".ods": ("content.xml",), ".odp": ("content.xml",)}
TEXTUTIL_EXT = {".doc", ".rtf", ".rtfd", ".webarchive", ".wordml"}


def sha256_file(path: str, max_mb: int) -> Tuple[str, bool]:
    """SHA-256 completo; para archivos enormes, huella parcial (inicio+fin+tamaño) marcada 'partial:'."""
    size = os.path.getsize(path)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        if size <= max_mb * 1024 * 1024:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
            return h.hexdigest(), False
        h.update(fh.read(4 * 1024 * 1024))
        fh.seek(max(0, size - 4 * 1024 * 1024))
        h.update(fh.read())
        h.update(str(size).encode())
        return "partial:" + h.hexdigest(), True


def guess_mime(path: str) -> str:
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


def _decode(data: bytes) -> str:
    for enc in ("utf-8", "utf-16", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _strip_xml(text: str) -> str:
    text = re.sub(r"</(w:p|a:p|text:p|p|div|br|tr|li|h\d)>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    return html.unescape(text)


def _clean(text: str) -> str:
    text = text.replace("\x00", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


def _run(cmd, limit: int) -> Optional[str]:
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return _decode(out.stdout[: limit * 4])


def extract_text(path: str, limit: int) -> Optional[str]:
    """Texto (acotado a ~limit caracteres) o None si el formato no se puede leer localmente."""
    ext = os.path.splitext(path)[1].lower()
    raw_limit = max(limit * 4, 16384)
    try:
        if ext in TEXT_EXT:
            with open(path, "rb") as fh:
                return _clean(_decode(fh.read(raw_limit)))[:limit]
        if ext in HTML_EXT:
            with open(path, "rb") as fh:
                text = _decode(fh.read(raw_limit * 2))
            text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
            return _clean(_strip_xml(text))[:limit]
        if ext == ".pdf":
            if shutil.which("pdftotext"):
                text = _run(["pdftotext", "-q", "-l", "5", "-enc", "UTF-8", path, "-"], raw_limit)
                return _clean(text)[:limit] if text else None
            return None
        if ext in OOXML:
            with zipfile.ZipFile(path) as zf:
                parts = []
                for name in sorted(zf.namelist()):
                    if any(name.startswith(p) if p.endswith("/") else name == p for p in OOXML[ext]):
                        parts.append(_decode(zf.read(name)[:raw_limit]))
                    if sum(len(p) for p in parts) > raw_limit:
                        break
            return _clean(_strip_xml(" ".join(parts)))[:limit]
        if ext in TEXTUTIL_EXT and shutil.which("textutil"):  # macOS
            text = _run(["textutil", "-convert", "txt", "-stdout", path], raw_limit)
            return _clean(text)[:limit] if text else None
        if ext == ".eml":
            with open(path, "rb") as fh:
                msg = email.message_from_binary_file(fh, policy=email.policy.default)
            return email_summary(msg, limit)
    except (OSError, zipfile.BadZipFile, ValueError, KeyError):
        return None
    return None


def email_summary(msg, limit: int) -> str:
    head = "Asunto: %s\nDe: %s\nFecha: %s\n" % (msg.get("subject", ""), msg.get("from", ""), msg.get("date", ""))
    body = ""
    try:
        part = msg.get_body(preferencelist=("plain", "html"))
        if part is not None:
            body = part.get_content()
            if part.get_content_type() == "text/html":
                body = _strip_xml(body)
    except (KeyError, LookupError, AttributeError):
        pass
    return _clean(head + body)[:limit]
