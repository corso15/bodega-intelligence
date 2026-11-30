#!/bin/sh
# Instalador de claude-brain para macOS (también funciona en Linux).
# Uso: ./install.sh [--hooks] [--permissions] [--perfil-bodega] [--mcp] [--autosync] [--cloud] [--sin-claude]
#  --hooks          añade tres hooks de Claude Code:
#                     SessionStart     pull del remoto + 1 línea de contexto + sync incremental en segundo plano
#                     UserPromptSubmit inyecta hasta 3 recuerdos muy pertinentes (coincidencia estricta)
#                     Stop             recuerda registrar lo verificado en turnos largos y envía la cola
#                   (copia previa de settings.json en ~/.claude-brain/backups/claude-config/)
#  --permissions    permite sin preguntar los comandos de lectura/guardado de `brain`
#  --perfil-bodega  autoriza las fuentes de Bodega Intelligence que existan (iCloud, repo, Bodega Ingesta)
#  --mcp            registra el servidor MCP `brain` para todas las sesiones (claude mcp add --scope user)
#  --autosync       (macOS) LaunchAgent que ejecuta `brain sync` + `brain remote sync` al iniciar sesión y
#                   cada 30 min, sin depender de Claude. Log: ~/.claude-brain/autosync.log.
#                   Quitarlo: launchctl bootout gui/$(id -u)/com.claude-brain.autosync &&
#                             rm ~/Library/LaunchAgents/com.claude-brain.autosync.plist
#  --cloud          modo Claude Code Cloud: token inyectado por el proxy, hooks y permisos; URL y clave
#                   publicable se leen en tiempo de ejecución de BRAIN_REMOTE_URL / BRAIN_REMOTE_KEY
#  --sin-claude     no toca ~/.claude
# Es idempotente: reinstalar actualiza el código y conserva datos, diario y configuración.
set -eu
SRC="$(cd "$(dirname "$0")" && pwd)"
BRAIN_HOME="${BRAIN_HOME:-$HOME/.claude-brain}"
PY="${BRAIN_PYTHON:-python3}"
HOOKS=""; PERMS=""; PROFILE=""; CLAUDE=1; MCP=""; CLOUD=""; AUTOSYNC=""
for arg in "$@"; do
  case "$arg" in
    --hooks) HOOKS="--hooks";;
    --permissions) PERMS="--permissions";;
    --perfil-bodega) PROFILE=1;;
    --sin-claude) CLAUDE=0;;
    --mcp) MCP=1;;
    --autosync) AUTOSYNC=1;;
    --cloud) CLOUD=1; HOOKS="--hooks"; PERMS="--permissions"; PROFILE=1;;
    *) echo "Opción desconocida: $arg" >&2; exit 2;;
  esac
done

"$PY" - <<'PYEOF'
import sys, sqlite3
if sys.version_info < (3, 9):
    sys.exit("Se necesita Python >= 3.9 (instala las Command Line Tools: xcode-select --install)")
c = sqlite3.connect(":memory:")
try:
    c.execute("create virtual table t using fts5(x)")
except sqlite3.OperationalError:
    print("Aviso: SQLite sin FTS5; la búsqueda usará LIKE (más lenta).")
PYEOF

umask 077
mkdir -p "$BRAIN_HOME/bin" "$BRAIN_HOME/inbox" "$BRAIN_HOME/backups"
chmod 700 "$BRAIN_HOME"
# Copia atómica del código (nunca toca brain.db, journal.jsonl ni config.json).
rm -rf "$BRAIN_HOME/app.new"
mkdir -p "$BRAIN_HOME/app.new"
cp -R "$SRC/claude_brain" "$SRC/templates" "$SRC/profiles" "$SRC/seeds" "$BRAIN_HOME/app.new/"
find "$BRAIN_HOME/app.new" -name '__pycache__' -prune -exec rm -rf {} +
rm -rf "$BRAIN_HOME/app.old"
[ -d "$BRAIN_HOME/app" ] && mv "$BRAIN_HOME/app" "$BRAIN_HOME/app.old"
mv "$BRAIN_HOME/app.new" "$BRAIN_HOME/app"
rm -rf "$BRAIN_HOME/app.old"
sed "s#@APP@#$BRAIN_HOME/app#" "$SRC/bin/brain" > "$BRAIN_HOME/bin/brain"
chmod 755 "$BRAIN_HOME/bin/brain"

mkdir -p "$HOME/.local/bin"
if [ ! -e "$HOME/.local/bin/brain" ] || [ -L "$HOME/.local/bin/brain" ]; then
  ln -sf "$BRAIN_HOME/bin/brain" "$HOME/.local/bin/brain"
fi
BRAIN="$BRAIN_HOME/bin/brain"
"$BRAIN" init

if [ -n "$PROFILE" ]; then
  if [ -n "$CLOUD" ]; then
    "$BRAIN" profile apply "$BRAIN_HOME/app/profiles/bodega.json" --no-seed
  else
    "$BRAIN" profile apply "$BRAIN_HOME/app/profiles/bodega.json"
  fi
fi
if [ -n "$CLOUD" ]; then
  # Sin secretos en disco: el proxy de Cloud añade la cabecera x-brain-token a las peticiones.
  "$BRAIN" remote configure --token proxy
fi
if [ "$CLAUDE" = 1 ]; then
  CMD="brain"
  case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) CMD="$BRAIN";; esac
  "$BRAIN" install-claude --brain-cmd "$CMD" $HOOKS $PERMS
fi
if [ -n "$MCP" ]; then
  if command -v claude >/dev/null 2>&1; then
    claude mcp remove --scope user brain >/dev/null 2>&1 || true
    claude mcp add --scope user brain -- "$BRAIN" mcp && echo "- MCP brain registrado para todas las sesiones"
  else
    echo "- Aviso: no se encuentra el CLI 'claude'; registra el MCP con: claude mcp add --scope user brain -- $BRAIN mcp"
  fi
fi
if [ -n "$AUTOSYNC" ]; then
  if [ "$(uname)" = "Darwin" ]; then
    LABEL="com.claude-brain.autosync"
    PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
    mkdir -p "$HOME/Library/LaunchAgents"
    cat > "$PLIST.tmp" <<PLEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>/bin/sh</string><string>-c</string>
    <string>date -u +%FT%TZ; "$BRAIN" sync --quiet; s=\$?; "$BRAIN" remote sync --quiet; r=\$?; echo "sync=\$s remote=\$r"</string>
  </array>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>BRAIN_HOME</key><string>$BRAIN_HOME</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>StartInterval</key><integer>1800</integer>
  <key>ProcessType</key><string>Background</string>
  <key>LowPriorityIO</key><true/>
  <key>Nice</key><integer>10</integer>
  <key>StandardOutPath</key><string>$BRAIN_HOME/autosync.log</string>
  <key>StandardErrorPath</key><string>$BRAIN_HOME/autosync.log</string>
</dict></plist>
PLEOF
    mv "$PLIST.tmp" "$PLIST"
    launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST" && echo "- autosync activo (cada 30 min): $PLIST"
  else
    echo "- Aviso: --autosync solo está disponible en macOS (usa cron: */30 * * * * $BRAIN sync --quiet; $BRAIN remote sync --quiet)"
  fi
fi
"$BRAIN" check || true
echo
echo "claude-brain instalado en $BRAIN_HOME. Siguientes pasos:"
echo "  brain sync --dry-run    # qué se indexaría (no escribe nada)"
echo "  brain sync              # indexación incremental"
echo "  brain status"
