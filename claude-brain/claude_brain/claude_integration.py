"""Integración con Claude Code: bloque en ~/.claude/CLAUDE.md, skill `brain` y hooks opcionales.

Todo es reversible: se hace copia previa y el bloque va entre marcadores.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from typing import Optional

START = "<!-- claude-brain:start (gestionado por `brain install-claude`; no editar dentro) -->"
END = "<!-- claude-brain:end -->"
PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATES = os.path.join(PKG_DIR, "templates")
SKILL_MARK = "# claude-brain — referencia"


def _atomic_write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".brain-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    if os.path.exists(path):
        shutil.copymode(path, tmp)
    os.replace(tmp, path)


def _backup(path: str, brain_home: str) -> Optional[str]:
    if not os.path.exists(path):
        return None
    d = os.path.join(brain_home, "backups", "claude-config")
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, "%s.%s" % (os.path.basename(path), time.strftime("%Y%m%d-%H%M%S")))
    shutil.copy2(path, dst)
    return dst


def render_block(brain_cmd: str) -> str:
    with open(os.path.join(TEMPLATES, "CLAUDE.block.md"), "r", encoding="utf-8") as fh:
        body = fh.read().strip()
    if brain_cmd != "brain":
        body += "\n- Si `brain` no está en el PATH: `%s`." % brain_cmd
    return "%s\n%s\n%s" % (START, body, END)


def upsert_block(text: str, block: str) -> str:
    if START in text and END in text:
        pre = text.split(START, 1)[0]
        post = text.split(END, 1)[1]
        return pre + block + post
    sep = "" if not text else ("\n" if text.endswith("\n") else "\n\n")
    if text and not text.endswith("\n\n"):
        sep = "\n" if text.endswith("\n") else "\n\n"
    return text + sep + block + "\n"


def remove_block(text: str) -> str:
    if START not in text:
        return text
    pre = text.split(START, 1)[0].rstrip("\n")
    post = text.split(END, 1)[1].lstrip("\n")
    return (pre + ("\n\n" if pre and post else "\n" if pre else "") + post) if (pre or post) else ""


def _is_brain_hook(command: str, sub: str = "") -> bool:
    parts = command.split()
    return len(parts) >= 3 and parts[-2] == "hook" and os.path.basename(parts[-3]) == "brain" \
        and (not sub or parts[-1] == sub)


def install(claude_dir: str, brain_home: str, brain_cmd: str, hooks: bool = False,
            permissions: bool = False) -> list:
    done = []
    claude_md = os.path.join(claude_dir, "CLAUDE.md")
    old = open(claude_md, encoding="utf-8").read() if os.path.exists(claude_md) else ""
    new = upsert_block(old, render_block(brain_cmd))
    if new != old:
        b = _backup(claude_md, brain_home)
        _atomic_write(claude_md, new)
        done.append("CLAUDE.md actualizado" + (" (copia: %s)" % b if b else ""))
    else:
        done.append("CLAUDE.md ya estaba al día")

    skill_dst = os.path.join(claude_dir, "skills", "brain", "SKILL.md")
    with open(os.path.join(TEMPLATES, "skill", "SKILL.md"), encoding="utf-8") as fh:
        skill = fh.read()
    if os.path.exists(skill_dst) and SKILL_MARK not in open(skill_dst, encoding="utf-8").read():
        done.append("AVISO: ya existe otra skill 'brain' en %s; no se sobrescribe" % skill_dst)
    else:
        _atomic_write(skill_dst, skill)
        done.append("skill brain instalada")

    if hooks or permissions:
        settings_path = os.path.join(claude_dir, "settings.json")
        settings = {}
        if os.path.exists(settings_path):
            with open(settings_path, encoding="utf-8") as fh:
                settings = json.load(fh)  # si el JSON está roto, se aborta sin tocarlo
        changed = False
        if hooks:
            # Ruta absoluta: los hooks no siempre heredan el PATH de la terminal.
            launcher = os.path.join(brain_home, "bin", "brain")
            base = launcher if os.path.exists(launcher) else brain_cmd
            wanted = {"SessionStart": ("session-start", 15), "UserPromptSubmit": ("prompt", 5), "Stop": ("stop", 10)}
            for event, (sub, timeout) in wanted.items():
                cmd = "%s hook %s" % (base, sub)
                groups = settings.setdefault("hooks", {}).setdefault(event, [])
                present = False
                for g in groups:
                    for h in g.get("hooks", []):
                        if _is_brain_hook(h.get("command", ""), sub):
                            present = True
                            if h["command"] != cmd:  # actualiza instalaciones anteriores
                                h["command"] = cmd
                                changed = True
                if not present:
                    groups.append({"matcher": "", "hooks": [{"type": "command", "command": cmd, "timeout": timeout}]})
                    changed = True
            done.append("hooks SessionStart/UserPromptSubmit/Stop de brain al día")
        if permissions:
            allow = settings.setdefault("permissions", {}).setdefault("allow", [])
            for sub in ("search", "get", "brief", "context", "related", "remember", "status", "verify"):
                for prefix in ("brain", brain_cmd):
                    rule = "Bash(%s %s:*)" % (prefix, sub)
                    if rule not in allow:
                        allow.append(rule)
                        changed = True
            done.append("permisos de lectura/guardado de brain añadidos")
        if changed:
            b = _backup(settings_path, brain_home)
            _atomic_write(settings_path, json.dumps(settings, ensure_ascii=False, indent=2) + "\n")
            if b:
                done.append("copia de settings.json: %s" % b)
    return done


def uninstall(claude_dir: str, brain_home: str, brain_cmd: str) -> list:
    done = []
    claude_md = os.path.join(claude_dir, "CLAUDE.md")
    if os.path.exists(claude_md):
        old = open(claude_md, encoding="utf-8").read()
        new = remove_block(old)
        if new != old:
            _backup(claude_md, brain_home)
            _atomic_write(claude_md, new)
            done.append("bloque retirado de CLAUDE.md")
    skill_dst = os.path.join(claude_dir, "skills", "brain", "SKILL.md")
    if os.path.exists(skill_dst) and SKILL_MARK in open(skill_dst, encoding="utf-8").read():
        _backup(skill_dst, brain_home)
        os.remove(skill_dst)
        try:
            os.rmdir(os.path.dirname(skill_dst))
        except OSError:
            pass
        done.append("skill brain retirada")
    settings_path = os.path.join(claude_dir, "settings.json")
    if os.path.exists(settings_path):
        with open(settings_path, encoding="utf-8") as fh:
            settings = json.load(fh)
        before = json.dumps(settings, sort_keys=True)
        for event in ("SessionStart", "UserPromptSubmit", "Stop"):
            groups = settings.get("hooks", {}).get(event)
            if groups is None:
                continue
            for g in groups:
                g["hooks"] = [h for h in g.get("hooks", []) if not _is_brain_hook(h.get("command", ""))]
            settings["hooks"][event] = [g for g in groups if g.get("hooks")]
            if not settings["hooks"][event]:
                del settings["hooks"][event]
        allow = settings.get("permissions", {}).get("allow")
        if allow is not None:
            settings["permissions"]["allow"] = [r for r in allow if not (r.startswith("Bash(brain ")
                                                                        or r.startswith("Bash(%s " % brain_cmd))]
        if json.dumps(settings, sort_keys=True) != before:
            _backup(settings_path, brain_home)
            _atomic_write(settings_path, json.dumps(settings, ensure_ascii=False, indent=2) + "\n")
            done.append("hooks/permisos de brain retirados de settings.json")
    return done or ["nada que retirar"]
