#!/bin/sh
# Alta del Mac en la memoria compartida claude-brain (ejecutar en el Mac, desde esta carpeta).
# Uso: ./mac-setup.sh <código-de-alta>
# - Instala/actualiza claude-brain con hooks, permisos de lectura/guardado, perfil Bodega y MCP.
# - Configura el almacén remoto (URL y clave PUBLICABLE; no son secretos).
# - Se da de alta con un token generado en este Mac (queda en ~/.claude-brain/remote.token, 0600).
set -eu
CODE="${1:?Falta el código de alta}"
cd "$(dirname "$0")"
./install.sh --hooks --permissions --perfil-bodega --mcp
B="$HOME/.claude-brain/bin/brain"
"$B" remote configure --url https://vbwaslkujbbouxpyatli.supabase.co \
     --key sb_publishable_4VNNi2imrMIFOkHpj06Rzw_6phIZ9U5 --token file
"$B" remote enroll --code "$CODE"
"$B" remote sync
"$B" remote status
echo "Prueba Mac↔Cloud: cd a un proyecto y ejecuta: brain search \"prueba cloud\""
