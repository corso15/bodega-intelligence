# claude-brain en sesiones de Claude Code Cloud (script de configuración del entorno).
# Descarga el cliente del repositorio público y lo instala en modo Cloud. No contiene secretos:
# la URL y la clave publicable van en variables del entorno; el token, como secreto de red (proxy).
if [ ! -d /opt/claude-brain-src/.git ]; then
  git clone -q --depth 1 -b claude/global-persistent-memory-br8513 https://github.com/corso15/bodega-intelligence.git /opt/claude-brain-src || true
fi
if [ -x /opt/claude-brain-src/claude-brain/install.sh ]; then
  /opt/claude-brain-src/claude-brain/install.sh --cloud || true
fi
