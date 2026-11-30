"""Filtros de privacidad: archivos excluidos, secretos y datos personales.

Reglas:
- Los archivos de secretos (.env, claves, tokens, llaveros...) no se leen NI se registran.
- Un recuerdo que contenga un secreto se rechaza.
- DNI/NIE, IBAN, nº de la Seguridad Social y tarjetas se enmascaran antes de guardar.
"""
from __future__ import annotations

import fnmatch
import os
import re
from typing import Iterable, List, Tuple

SECRET_FILE_GLOBS = [
    ".env", ".env.*", "*.env", ".envrc", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
    "*.keychain", "*.keychain-db", "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "*.kdbx", "*.kdb",
    "*.ovpn", "*.mobileprovision", "credentials", "credentials.*", "*credential*", "*secret*", "*token*",
    "clave*", "*password*", "*passwd*", "*contrasena*", "*contraseña*", ".netrc", ".npmrc", ".pypirc",
    ".pgpass", "service-account*.json", "*.gpg", "*.asc", "*.sqlite-journal",
]

EXCLUDED_DIR_NAMES = {
    ".git", ".hg", ".svn", "node_modules", ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker",
    "Keychains", ".Trash", "__pycache__", ".venv", "venv", ".next", ".vercel", ".turbo", ".cache",
    ".pytest_cache", ".mypy_cache", "dist", "build", ".temp", ".claude-brain", "1Password",
}

# Patrones de secretos (se rechazan en recuerdos y se borran de extractos).
SECRET_PATTERNS: List[Tuple[str, "re.Pattern[str]"]] = [
    ("clave privada", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(-----END [A-Z ]*PRIVATE KEY-----|$)")),
    ("clave API", re.compile(r"\b(sk-ant-[A-Za-z0-9_\-]{10,}|sk-[A-Za-z0-9_\-]{20,}|sk_live_[A-Za-z0-9]{10,}|rk_live_[A-Za-z0-9]{10,})")),
    ("token GitHub", re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("clave AWS", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("token Slack", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}")),
    ("token Google", re.compile(r"\bya29\.[A-Za-z0-9_\-]{20,}|\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
    ("contraseña en URL", re.compile(r"\b[a-z][a-z0-9+.\-]*://[^\s:/@]+:[^\s@/]{3,}@")),
    ("asignación de secreto", re.compile(
        r"(?i)\b(password|passwd|pwd|contrase(?:ñ|n)a|clave|secret|token|api[_\-]?key|access[_\-]?key|bearer)"
        r"\b\s*[:=]\s*['\"]?[^\s'\"]{6,}")),
    ("cabecera Bearer", re.compile(r"(?i)\bauthorization:\s*bearer\s+[A-Za-z0-9._\-]{12,}")),
]

PII_PATTERNS: List[Tuple[str, "re.Pattern[str]"]] = [
    ("IBAN", re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){3,7}(?:[ ]?[A-Z0-9]{1,3})?\b")),
    ("DNI", re.compile(r"\b\d{8}[ \-]?[TRWAGMYFPDXBNJZSQVHLCKE]\b")),
    ("NIE", re.compile(r"\b[XYZ][ \-]?\d{7}[ \-]?[TRWAGMYFPDXBNJZSQVHLCKE]\b")),
    ("NAF", re.compile(r"\b\d{2}[ /]?\d{8}[ /]?\d{2}\b")),
    ("tarjeta", re.compile(r"\b(?:\d[ \-]?){13,19}\b")),
]


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def is_secret_file(path: str) -> bool:
    name = os.path.basename(path).lower()
    return any(fnmatch.fnmatch(name, g) for g in SECRET_FILE_GLOBS)


def is_excluded_dir(name: str) -> bool:
    return name in EXCLUDED_DIR_NAMES


def matches_any(path: str, globs: Iterable[str]) -> bool:
    low = path.lower()
    for g in globs:
        g = os.path.expanduser(g).lower()
        if fnmatch.fnmatch(low, g) or fnmatch.fnmatch(os.path.basename(low), g):
            return True
    return False


def find_secrets(text: str) -> List[str]:
    return [label for label, rx in SECRET_PATTERNS if rx.search(text or "")]


def redact(text: str) -> Tuple[str, List[str]]:
    """Devuelve (texto_enmascarado, etiquetas encontradas)."""
    if not text:
        return text, []
    found: List[str] = []
    for label, rx in SECRET_PATTERNS:
        if rx.search(text):
            found.append(label)
            text = rx.sub("[SECRETO]", text)
    for label, rx in PII_PATTERNS:
        def _mask(m: "re.Match[str]", label: str = label) -> str:
            raw = m.group(0)
            digits = re.sub(r"\D", "", raw)
            if label == "tarjeta" and not (13 <= len(digits) <= 19 and _luhn_ok(digits)):
                return raw
            if label == "NAF" and len(digits) != 12:
                return raw
            found.append(label)
            tail = re.sub(r"[^A-Za-z0-9]", "", raw)[-4:]
            return "[%s …%s]" % (label, tail) if label in ("IBAN", "tarjeta") else "[%s]" % label
        text = rx.sub(_mask, text)
    return text, sorted(set(found))
