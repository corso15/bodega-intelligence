#!/bin/sh
# Verificación y puesta en marcha de claude-brain en el Mac (ejecutar desde esta carpeta, tras ./mac-setup.sh).
# Solo lectura sobre los originales: indexa fuentes YA autorizadas, no conecta proyectos nuevos, no toca producción.
# Pasos con condición de parada: si el simulacro o las comprobaciones fallan, NO sincroniza y lo dice.
# Informe completo en ./verify-report.txt (sin secretos: los extractos se muestran solo como recuentos).
set -u
cd "$(dirname "$0")"
REPORT="$(pwd)/verify-report.txt"
B="$HOME/.claude-brain/bin/brain"
APP="$HOME/.claude-brain/app"
FAIL=0; WARN=0
say()  { printf '\n## %s\n' "$*"; }
ok()   { printf 'OK    %s\n' "$*"; }
warn() { printf 'AVISO %s\n' "$*"; WARN=$((WARN+1)); }
bad()  { printf 'FALLO %s\n' "$*"; FAIL=$((FAIL+1)); }
stop() { bad "$*"; printf '\nDETENIDO antes de sincronizar. Fallos=%s Avisos=%s\n' "$FAIL" "$WARN"; exit 1; }

main() {
say "0. Código"
git pull -q --ff-only 2>&1 || warn "git pull no pudo avanzar (se usa el código local)"
printf 'commit %s\n' "$(git rev-parse --short HEAD)"
./install.sh --hooks --permissions --mcp --autosync >/tmp/claude-brain-install.log 2>&1 \
  && ok "reinstalado (hooks, permisos, MCP, autosync); datos y configuración conservados" \
  || stop "install.sh falló (ver /tmp/claude-brain-install.log)"

say "1. Simulacro (brain sync --dry-run)"
DRY="$("$B" sync --dry-run 2>&1)"; RC=$?
printf '%s\n' "$DRY"
[ $RC -eq 0 ] || stop "el simulacro devolvió código $RC"
printf '%s' "$DRY" | grep -qiE 'traceback|error|denied|not permitted' && stop "el simulacro muestra errores"
NEW=$(printf '%s' "$DRY" | grep -oE 'new=[0-9]+' | cut -d= -f2 | awk '{s+=$1} END {print s+0}')
[ "$NEW" -le 50000 ] || stop "el simulacro indexaría $NEW documentos nuevos (umbral 50.000)"
ok "simulacro limpio: $NEW documentos nuevos"

say "2. Comprobaciones previas de fuentes"
"$B" sources
PYTHONPATH="$APP" python3 -I - <<'PY' || exit 1
import json, os, sys
sys.path.insert(0, os.path.expanduser("~/.claude-brain/app"))
from claude_brain import config as cf
cfg = cf.load_config(os.path.expanduser("~/.claude-brain"))
bad = 0
for s in cfg.get("sources", []):
    if not s.get("enabled", True):
        continue
    root = os.path.expanduser(s.get("root", "") or "")
    if s["kind"] in ("folder", "git") and root in ("", os.path.expanduser("~"), "/"):
        print("FALLO fuente %s con raíz demasiado amplia: %r" % (s["name"], root)); bad += 1
if not bad:
    print("OK    %d fuentes autorizadas revisadas" % len(cfg.get("sources", [])))
sys.exit(1 if bad else 0)
PY
[ $? -eq 0 ] || stop "fuentes con raíz demasiado amplia"

say "3. Indexación (brain sync)"
"$B" sync || bad "brain sync devolvió error"

say "4. Comprobaciones posteriores: rutas, secretos, aislamiento, procedencia, duplicados"
PYTHONPATH="$APP" python3 -I - <<'PY'
import os, sqlite3, sys
sys.path.insert(0, os.path.expanduser("~/.claude-brain/app"))
from claude_brain import config as cf, privacy
home = os.path.expanduser("~/.claude-brain")
cfg = cf.load_config(home)
c = sqlite3.connect("file:%s?mode=ro" % os.path.join(home, "brain.db"), uri=True)
c.row_factory = sqlite3.Row
roots = {s["name"]: os.path.expanduser(s.get("root") or "") for s in cfg["sources"]}
claude_dir = os.path.expanduser("~/.claude") + os.sep
MEM = {"CLAUDE.md", "AGENTS.md", "CLAUDE.local.md"}
fails = warns = 0
def F(m):
    global fails; fails += 1; print("FALLO", m)
def W(m):
    global warns; warns += 1; print("AVISO", m)
docs = c.execute("SELECT id, source, uri, scope, status, content_mode FROM documents").fetchall()
icloud = os.path.expanduser("~/Library/Mobile Documents/")
for d in docs:
    uri, src = d["uri"], d["source"]
    path = uri[4:].split("#")[0] if uri.startswith("git:") else uri
    if src == "claude-memory":
        if not (path.startswith(claude_dir) or os.path.basename(path) in MEM):
            F("fuera de lo autorizado (claude-memory): D%d" % d["id"])
        if path.startswith(claude_dir + "projects" + os.sep) and d["scope"] == "shared":
            F("memoria de proyecto en 'shared' (visible desde todos): D%d" % d["id"])
    else:
        r = roots.get(src, "")
        kind = next((s["kind"] for s in cfg["sources"] if s["name"] == src), "")
        if kind == "icloud":
            if not path.startswith(icloud):
                F("documento iCloud fuera de iCloud Drive: D%d" % d["id"])
        elif not r or not (path == r or path.startswith(r.rstrip(os.sep) + os.sep)):
            F("documento fuera de la raíz autorizada de %s: D%d" % (src, d["id"]))
    if privacy.is_secret_file(path):
        F("archivo de secretos indexado: D%d %s" % (d["id"], os.path.basename(path)))
    for part in path.split(os.sep):
        if privacy.is_excluded_dir(part):
            F("carpeta excluida indexada: D%d" % d["id"]); break
try:
    n_red = c.execute("SELECT count(*) FROM fts_docs WHERE fts_docs MATCH '\"SECRETO\"'").fetchone()[0]
except sqlite3.Error:
    n_red = c.execute("SELECT count(*) FROM fts_docs WHERE body LIKE '%[SECRETO]%'").fetchone()[0]
if n_red:
    W("%d documentos contenían algo con forma de secreto: está enmascarado en el índice; revisa los originales" % n_red)
st = dict(c.execute("SELECT status, count(*) FROM documents GROUP BY 1").fetchall())
print("Documentos por estado:", st)
print("Documentos por ámbito:", dict(c.execute("SELECT scope, count(*) FROM documents WHERE status='active' GROUP BY 1").fetchall()))
print("Por fuente:", dict(c.execute("SELECT source, count(*) FROM documents WHERE status='active' GROUP BY 1").fetchall()))
dups = c.execute("SELECT count(*) FROM documents WHERE dup_of IS NOT NULL AND status='active'").fetchone()[0]
print("Duplicados marcados (no se repiten en búsquedas):", dups)
noorig = c.execute("SELECT count(*) FROM facts WHERE origin IS NULL OR origin=''").fetchone()[0]
nf = c.execute("SELECT count(*) FROM facts").fetchone()[0]
if noorig:
    F("recuerdos sin procedencia: %d de %d" % (noorig, nf))
else:
    print("OK    procedencia: %d/%d recuerdos con origen" % (nf, nf))
nsrc = c.execute("SELECT count(*) FROM facts WHERE source IS NULL OR source=''").fetchone()[0]
if nsrc: F("recuerdos sin fuente: %d" % nsrc)
for s in c.execute("SELECT name, last_status FROM sources"):
    if s["last_status"] and not str(s["last_status"]).startswith("ok"):
        W("fuente %s: %s" % (s["name"], s["last_status"]))
print("RESUMEN_POST fallos=%d avisos=%d" % (fails, warns))
PY
[ $? -eq 0 ] || bad "comprobaciones posteriores no se pudieron ejecutar"

say "5. Integridad, conflictos y duplicados"
"$B" check || bad "brain check"
(cd "$HOME/bodega-intelligence" 2>/dev/null || cd "$HOME"; "$B" conflicts; "$B" dups -n 5; "$B" dups --cross -n 5)

say "6. Sincronización remota y recuperación tras desconexión"
"$B" remote sync || bad "remote sync"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
cd "$HOME/bodega-intelligence" 2>/dev/null || cd "$HOME"
OUT="$(BRAIN_REMOTE_URL=http://127.0.0.1:9 "$B" remote sync 2>&1)"; printf 'simulación sin red: %s\n' "$OUT"
printf '%s' "$OUT" | grep -qi "sin conexión" && ok "sin red: error controlado" || warn "sin red: respuesta inesperada"
R="$("$B" remember --kind note --scope project:bodega-intelligence --source "mac-verify $STAMP" \
     --tag prueba-sync "Prueba de sincronización claude-brain $STAMP creada sin conexión (se retira en la misma prueba)" 2>&1)"
printf '%s\n' "$R"
FID="$(printf '%s' "$R" | grep -oE 'F[0-9]+' | head -1)"
PEND="$(BRAIN_REMOTE_URL=http://127.0.0.1:9 "$B" remote status 2>&1 | grep -oE '[0-9]+ pendientes|pendientes [0-9]+' | head -1)"
printf 'cola local antes de reconectar: %s\n' "${PEND:-desconocida}"
"$B" remote sync && "$B" remote status | grep -q 'pendientes 0' && ok "reconexión: cola enviada (pendientes 0)" || bad "la cola no se vació al reconectar"
if [ -n "$FID" ]; then
  C="$("$B" remember --kind correction --scope project:bodega-intelligence --supersedes "$FID" --source "mac-verify $STAMP" \
       --tag prueba-sync "Prueba de sincronización claude-brain $STAMP corregida (se retira en la misma prueba)" 2>&1)"
  printf '%s\n' "$C"
  CID="$(printf '%s' "$C" | grep -oE 'F[0-9]+' | head -1)"
  "$B" search --all "prueba sincronizacion $STAMP" -n 3
  [ -n "$CID" ] && "$B" forget "$CID" --reason "fin de la prueba mac-verify $STAMP" >/dev/null && ok "corrección y retirada registradas"
  "$B" remote sync >/dev/null && ok "corrección y retirada enviadas al remoto (marca: $STAMP)"
else
  bad "no se pudo crear el recuerdo de prueba"
fi
"$B" remote status
PYTHONPATH="$APP" python3 -I - <<'PY'
import os, sqlite3, sys
sys.path.insert(0, os.path.expanduser("~/.claude-brain/app"))
from claude_brain import memory
home = os.path.expanduser("~/.claude-brain")
me = memory.device_id(home)
c = sqlite3.connect("file:%s?mode=ro" % os.path.join(home, "brain.db"), uri=True)
rows = c.execute("SELECT coalesce(origin,'?'), count(*) FROM facts GROUP BY 1").fetchall()
print("Recuerdos por origen:", dict(rows))
other = sum(n for o, n in rows if o != me)
print(("OK    Cloud→Mac: %d recuerdos recibidos de otros equipos" % other) if other else
      "AVISO Cloud→Mac sin verificar: aún no hay recuerdos creados por otro equipo (falta dar de alta Cloud)")
PY

say "7. Acceso desde sesiones nuevas y desde distintos proyectos"
for d in "$HOME/bodega-intelligence" "$HOME/bodega-intelligence-modulos-1-5" "$HOME"; do
  [ -d "$d" ] || continue
  printf -- '- %s\n' "$d"
  (cd "$d" && "$B" context && printf '  hook SessionStart: ' && "$B" hook session-start </dev/null | head -c 600; echo)
done
for h in session-start prompt stop; do
  grep -q "brain hook $h" "$HOME/.claude/settings.json" 2>/dev/null && ok "hook $h instalado" || bad "falta el hook $h en settings.json"
done
grep -q "claude-brain" "$HOME/.claude/CLAUDE.md" 2>/dev/null && ok "bloque de reglas en ~/.claude/CLAUDE.md" || bad "falta el bloque en CLAUDE.md"
command -v claude >/dev/null 2>&1 && (claude mcp list 2>/dev/null | grep -i brain || warn "MCP brain no aparece en 'claude mcp list'")

say "8. Otros proyectos (solo detección; no se conecta ni indexa nada)"
"$B" projects detect
"$B" suggest-sources 2>/dev/null | head -40

say "9. Automatización sin Claude abierto"
launchctl print "gui/$(id -u)/com.claude-brain.autosync" 2>/dev/null | grep -E 'state|last exit|run interval' || bad "LaunchAgent no cargado"
sleep 20
tail -n 8 "$HOME/.claude-brain/autosync.log" 2>/dev/null || warn "aún no hay autosync.log"
grep -qiE "not permitted|denied" "$HOME/.claude-brain/autosync.log" 2>/dev/null \
  && warn "autosync sin permiso para alguna carpeta (iCloud/Documentos): da Acceso total al disco a /usr/bin/python3 o ejecuta brain sync a mano"

say "10. Consumo de tokens (contexto que se inyecta)"
W1=$(sed -n '/claude-brain/,/claude-brain/p' "$HOME/.claude/CLAUDE.md" 2>/dev/null | wc -w | tr -d ' ')
printf 'bloque CLAUDE.md: %s palabras (~%s tokens)\n' "$W1" "$((W1 * 4 / 3))"
(cd "$HOME/bodega-intelligence" 2>/dev/null && printf 'SessionStart: %s caracteres\n' "$("$B" hook session-start </dev/null | wc -c | tr -d ' ')")
(cd "$HOME/bodega-intelligence" 2>/dev/null && printf 'UserPromptSubmit (ejemplo): %s caracteres\n' \
  "$(printf '{"prompt":"¿a qué hora es el cierre de caja?"}' | "$B" hook prompt | wc -c | tr -d ' ')")
"$B" search "factura" -n 5 | wc -c | awk '{printf "brain search (5 resultados): %s caracteres\n", $1}'

printf '\nFIN. Fallos=%s Avisos=%s (más los de RESUMEN_POST). Informe: %s\n' "$FAIL" "$WARN" "$REPORT"
}

main 2>&1 | tee "$REPORT"
