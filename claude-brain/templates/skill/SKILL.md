---
name: brain
description: Memoria global persistente (claude-brain). Úsala para consultar o guardar conocimiento entre proyectos y sesiones (proveedores, decisiones, correcciones, preferencias, documentos indexados), para indexar fuentes autorizadas (carpetas, iCloud, Git, GitHub, correo, BD) y para copias/recuperación del índice.
---

# claude-brain — referencia

Datos en `~/.claude-brain/` (`brain.db` índice SQLite, `journal.jsonl` diario de recuerdos = fuente de verdad,
`config.json`, `backups/`). Todo local; los originales nunca se copian ni se modifican: el índice guarda ruta,
huella SHA-256 y un extracto acotado (≤4.000 caracteres, con secretos eliminados y DNI/IBAN/NAF enmascarados).

## Consultar (barato en tokens)
- `brain context` → ámbito del directorio actual y ámbitos legibles.
- `brain search "consulta" [-n 8] [--type doc|fact|entity] [--all]` → una línea por resultado (`D` documento, `F` recuerdo, `E` entidad). Si hay coincidencias en otros ámbitos confidenciales solo se muestra el recuento.
- `brain get D12 | F5 | E3 [--full]` → detalle, historial y ruta del original. Lee el original para cifras.
- `brain brief` → resumen del ámbito (≤40 líneas). `brain related "Nombre"` → relaciones de una entidad.
- `brain dups` → grupos de documentos duplicados. `brain history D12` → nuevo/modificado/movido/desaparecido.

## Guardar (automático, sin pedir permiso, solo lo que cumple)
`brain remember "<afirmación breve>" --kind fact|decision|correction|preference|note --source "<origen>" [--date AAAA-MM-DD] [--confidence 0.9] [--provisional] [--entity "Saba"] [--tag fiscal] [--scope S]`
- Confianza orientativa: 1.0 verificado en el original/BD; 0.8 dicho por el usuario; 0.6 inferido; ≤0.5 dudoso (mejor no guardar).
- Corregir: `--kind correction --supersedes F<id>` (el anterior queda como `superseded`, con historial).
- Duplicados: un texto igual o casi igual reconfirma el existente en vez de crear otro.
- Rechazados automáticamente: secretos (claves, tokens, contraseñas). Enmascarados: DNI/NIE, IBAN, NAF, tarjetas.
- Retirar: `brain forget F<id> --reason "..."`. Borrado definitivo de un dato sensible: `brain purge F<id> --yes`.
- Verificado de nuevo contra el original: `brain verify F<id> --source "<ruta>"`.
- Entidades/relaciones: `brain entity add "Saba" --type supplier --alias "SABA S.L." [--scope S]`; `brain relate "Saba" supplies "Bodega La Niña"`.

## Ámbitos y privacidad
- Un ámbito por negocio/proyecto (`biz:...`, `project:...`), `shared` (general) y `private` (personal).
- Desde un proyecto se leen su ámbito, sus `reads` y `shared`. Otro ámbito confidencial: `--scope X --allow-cross`, **solo con permiso explícito del usuario en esta conversación**. No copiar recuerdos entre ámbitos sin permiso.
- `brain scope add project:x --title "..." --reads biz:y` · `brain project add "~/code/x" project:x`.

## Fuentes (solo con autorización expresa del usuario)
`brain source add <tipo> <ruta|archivo> --scope S [--name N] [--content excerpt|metadata] [--exclude GLOB]`
- `folder` carpeta local · `icloud` ruta relativa a iCloud Drive (no descarga archivos no descargados) · `git` repo local (archivos versionados + historial) · `github --repo owner/name` (vía `gh`, solo lectura) · `mail` .eml/.mbox exportados (por defecto solo cabeceras) · `database` esquema SQLite o Postgres (`--engine postgres --dsn-env VAR`, sesión read-only, nunca filas) · `jsonl` importación genérica.
- Conectores de Claude (Gmail, Supabase, Drive…): vuelca solo metadatos/extractos autorizados a un JSONL (`{"uri","title","date","text","scope","meta"}` por línea, p. ej. `~/.claude-brain/inbox/gmail.jsonl`) y registra la fuente `jsonl`. Nunca cuerpos completos ni adjuntos salvo autorización.
- `brain sync [--source N] [--dry-run]` incremental (detecta nuevos, modificados, movidos, desaparecidos, duplicados). `brain sources` lista estado.
- Excluidos siempre: `.env*`, claves, certificados, tokens, llaveros, `.ssh`, `.git`, `node_modules`, etc.

## Convertir documentos en conocimiento
- `brain digest` lista documentos clave (decisiones, traspasos, reglas, datos maestros) cambiados que ningún recuerdo cita todavía. Claude Chat y el móvil solo ven recuerdos, no documentos.
- Por cada uno: extrae hechos verificables con `brain remember … --source <ruta del documento>`, etiquetando `--tag confirmado|inferencia|conflicto|estado-AAAA-MM-DD`. Si no aporta nada, usa `brain digest --done D<n>`.
- Facturas, tickets, nóminas y extractos no se convierten: viven en la BD de la app.

## Mantenimiento
`brain status` · `brain check` (integridad) · `brain recover` (restaura la última copia sana y reaplica el diario) · `brain backup` · `brain restore <archivo>` · `brain rebuild` · `brain export <archivo.jsonl>` · `brain embed` (vectores locales con Ollama si `embeddings.backend=ollama`).
