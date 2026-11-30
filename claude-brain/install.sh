#!/bin/sh
# Instalador de claude-brain para macOS (también funciona en Linux).
# Uso: ./install.sh [--hooks] [--permissions] [--perfil-bodega] [--sin-claude]
#  --hooks          añade un hook SessionStart (1 línea de contexto + sync incremental en segundo plano)
#  --permissions    permite sin preguntar los comandos de lectura/guardado de `brain`
#  --perfil-bodega  autoriza las fuentes de Bodega Intelligence que existan (iCloud, repo, Bodega Ingesta)
#  --sin-claude     no toca ~/.claude
# Es idempotente: reinstalar actualiza el código y conserva datos, diario y configuración.
set -eu
SRC="$(cd "$(dirname "$0")" && pwd)"
BRAIN_HOME="${BRAIN_HOME:-$HOME/.claude-brain}"
PY="${BRAIN_PYTHON:-python3}"
HOOKS=""; PERMS=""; PROFILE=""; CLAUDE=1
for arg in "$@"; do
  case "$arg" in
    --hooks) HOOKS="--hooks";;
    --permissions) PERMS="--permissions";;
    --perfil-bodega) PROFILE=1;;
    --sin-claude) CLAUDE=0;;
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
  "$BRAIN" profile apply "$BRAIN_HOME/app/profiles/bodega.json"
fi
if [ "$CLAUDE" = 1 ]; then
  CMD="brain"
  case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) CMD="$BRAIN";; esac
  "$BRAIN" install-claude --brain-cmd "$CMD" $HOOKS $PERMS
fi
"$BRAIN" check || true
echo
echo "claude-brain instalado en $BRAIN_HOME. Siguientes pasos:"
echo "  brain sync --dry-run    # qué se indexaría (no escribe nada)"
echo "  brain sync              # indexación incremental"
echo "  brain status"
