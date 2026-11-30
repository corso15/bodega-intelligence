# claude-brain — memoria global persistente para Claude Code

Cerebro central **local** (en el Mac) que conecta proyectos, carpetas, documentos y fuentes autorizadas, aprende de
decisiones y correcciones, y se consulta desde cualquier proyecto mediante `~/.claude/CLAUDE.md`.
Solo usa la biblioteca estándar de Python (≥ 3.9, la que trae macOS) y SQLite con FTS5. Sin servicios externos.

## Instalación (en el Mac)

```sh
git clone -b claude/global-persistent-memory-br8513 https://github.com/corso15/bodega-intelligence.git
cd bodega-intelligence/claude-brain
./install.sh --hooks --permissions --perfil-bodega   # opciones explicadas abajo
brain sync --dry-run                                  # qué indexaría (no escribe nada)
brain sync
```

| Opción | Qué hace |
|---|---|
| (ninguna) | Instala en `~/.claude-brain`, enlaza `~/.local/bin/brain`, añade un bloque compacto a `~/.claude/CLAUDE.md` (≈190 palabras, entre marcadores) y la skill `~/.claude/skills/brain`. Solo fuente activa: memorias de Claude existentes (lectura). |
| `--hooks` | Hook `SessionStart`: una línea de contexto y sincronización incremental en segundo plano (como máximo cada 6 h). |
| `--permissions` | Permite sin preguntar `brain search/get/brief/context/related/remember/status/verify`. |
| `--perfil-bodega` | **Autoriza** las fuentes de `profiles/bodega.json` que existan: iCloud `Bodega La Niña` y `Bodega La Esquina`, el repo `-bodega-intelligence` y `~/Bodega Ingesta` (solo metadatos; `clave-ingesta.txt` excluido). Crea los ámbitos `biz:la-nina`, `biz:la-esquina`, `project:bodega-intelligence` e importa `seeds/bodega.jsonl` (reglas y decisiones verificables del proyecto, sin cifras). |

Reinstalar actualiza el código y conserva datos. Desinstalar la integración: `brain install-claude --uninstall`
(restaura `CLAUDE.md`/`settings.json` tal como estaban; hay copia en `~/.claude-brain/backups/claude-config/`).

## Cómo funciona

```
~/.claude/CLAUDE.md ──(bloque de 6 reglas)──► brain search / brief / get / remember
                                                    │
~/.claude-brain/                                    ▼
  config.json      ámbitos, carpetas→ámbito, fuentes autorizadas
  journal.jsonl    diario append-only de recuerdos/entidades/relaciones (fuente de verdad, fsync)
  brain.db         índice SQLite WAL + FTS5 (reconstruible: diario + `brain sync`)
  backups/         copias automáticas (cada 20 h al sincronizar) y manuales, rotación 20
  inbox/           JSONL que Claude vuelca desde conectores (Gmail, Supabase…) para indexarlos
```

- **Sin duplicar originales**: por documento se guarda ruta/URI, SHA-256, tamaño, fechas y un extracto ≤ 4.000
  caracteres (con secretos eliminados y DNI/NIE/IBAN/NAF/tarjetas enmascarados). Carpetas `Personal`, `Nóminas`,
  `Banco`: solo metadatos (y `Personal` va al ámbito `private`). Para cifras siempre se abre el original.
- **Entidades y relaciones**: negocios, proyectos, proveedores, personas, productos… Se crean a mano
  (`brain entity add`, `brain relate`) o por reglas de ruta (p. ej. `Gastos */4Trimestre/<Proveedor>/` crea el
  proveedor y la relación `supplies → Bodega La Niña`). Las menciones se vinculan solas al indexar.
- **Recuerdos**: `fact | decision | correction | preference | note`, con fuente, fecha del dato, fecha de registro,
  confianza 0–1, marca de provisional, historial inmutable y corrección por `--supersedes`. Texto igual o casi
  igual (trigramas ≥ 0,9) reconfirma en vez de duplicar. Secretos: rechazados. Conversaciones: rechazadas (> 1.200
  caracteres).
- **Ámbitos**: cada negocio/proyecto es confidencial. Desde una carpeta de proyecto se lee su ámbito, sus `reads` y
  `shared`. Otro ámbito confidencial solo con `--allow-cross` (Claude debe pedir permiso); de los demás solo se
  muestra el **recuento** de coincidencias, nunca el contenido. `private` nunca aparece en recuentos.
- **Búsqueda**: FTS5/BM25 sin acentos, prefijos, sinónimos configurables (factura↔fra↔invoice…), pasada estricta
  (AND) y relajada (OR), fusión por rango recíproco con recencia y confianza; los documentos originales pesan más
  que los recuerdos. Opcional: vectores locales con Ollama (`brain embed`; solo `127.0.0.1/localhost`).
  Salida: una línea por resultado (≈ 80 tokens), detalle bajo demanda con `brain get`.
- **Incremental**: tamaño+mtime sin cambios → no se relee. Detecta nuevos, modificados, movidos (mismo SHA en otra
  ruta), desaparecidos (se marcan, nunca se borran), restaurados y duplicados (mismo ámbito; entre ámbitos con
  `brain dups --cross`). iCloud: los archivos no descargados (`.x.icloud`) se registran sin descargarlos.
  Fallos por archivo o por fuente no detienen el resto; cada lote es transaccional; cerrojo contra syncs simultáneos.

## Adaptadores (todos de solo lectura)

| Tipo | Fuente | Qué indexa |
|---|---|---|
| `claude-memory` | `~/.claude/CLAUDE.md`, `~/.claude/rules`, `~/.claude/projects/*/memory`, `CLAUDE.md`/`AGENTS.md` de los proyectos | Reutiliza las memorias actuales sin modificarlas |
| `folder` / `icloud` | Carpeta local / ruta relativa a iCloud Drive | Texto, Markdown, CSV, JSON, HTML, código, PDF (`pdftotext` si existe), docx/xlsx/pptx/odt, doc/rtf (`textutil`), eml |
| `git` | Repo local | Archivos versionados (respeta `.gitignore`) + resumen del historial |
| `github` | `--repo owner/name` vía `gh` | Descripción + README |
| `mail` | `.eml`/`.mbox` exportados (Apple Mail) | Cabeceras (cuerpo solo con `--content excerpt`) |
| `database` | SQLite (`?mode=ro`) o Postgres (`--dsn-env VAR`, sesión `read_only`) | Solo esquema (tablas/columnas), nunca filas |
| `jsonl` | Archivo JSONL | Puente para conectores de Claude (Gmail, Supabase, Drive…) |

Nuevo adaptador: subclase de `claude_brain.adapters.base.Adapter` con `items()` que produce `Item`s, y registrarla en
`adapters/__init__.py`.

## Copias y recuperación

`brain check [--repair]` · `brain recover` (base dañada → última copia sana + reaplicar diario; sin copias, base
nueva desde el diario) · `brain backup` · `brain restore <copia>` (guarda antes `pre-restore`, conserva recuerdos
posteriores) · `brain rebuild` · `brain export`/`import` (JSONL portátil) · `brain purge F<n> --yes` (borrado
definitivo de un dato sensible del índice, del diario y de las copias).

## Memoria compartida local ↔ Cloud (v2)

```
 Mac (Claude Code local)                         Claude Code Cloud (contenedor efímero)
 ~/.claude-brain  caché + diario                 /root/.claude-brain  caché + diario de la sesión
 token en remote.token (0600)                    token como secreto de red: el proxy añade x-brain-token
        │  push/pull incremental (HTTPS)                 │
        └──────────────► Supabase DEDICADO ◄─────────────┘
                         brain.events (inmutable) · brain.facts (proyección) · RPC brain_*
```

- **Qué se comparte**: solo eventos de memoria (recuerdos, correcciones, entidades, relaciones) con
  `event_id` (SHA-256 canónico), procedencia (`origin` = equipo/entorno, cliente, fecha UTC) y ámbito.
  Los documentos indexados se quedan en cada equipo. `private` nunca sale del equipo (cliente) ni se admite
  en el servidor.
- **Servidor** (`remote/schema.sql`, idempotente): tablas sin acceso directo (RLS sin políticas, `anon` sin
  permisos); todo pasa por funciones `brain_whoami/enroll/push/pull/search` con un token por cliente cuyo
  SHA-256 es lo único guardado. Permisos de lectura/escritura por ámbito y por cliente, con comodín
  (`project:*` = proyectos futuros). Rechaza secretos también en el servidor. Diario inmutable por trigger.
- **Altas sin compartir secretos**: el administrador crea un código de un solo uso con sus ámbitos
  (`brain.create_enrollment`); el equipo se da de alta con `brain remote enroll --code …` y genera su
  token localmente. En Cloud el token lo inyecta el proxy: la sesión nunca ve su valor.
- **Sincronización**: `brain remote push|pull|sync` incremental (cursor de diario y de `seq`), lotes de 200,
  idempotente. **Deduplicación determinista**: recuerdos idénticos del mismo ámbito → gana el más antiguo
  (instante UTC, uid), igual en cliente y servidor, así todos convergen. **Conflictos**: correcciones
  concurrentes del mismo recuerdo → `brain conflicts` / `brain resolve F<n>` (la resolución también se
  sincroniza). Retirar gana a reconfirmar.
- **Sin conexión**: lectura desde la caché local (solo ámbitos que el token puede leer); los cambios quedan
  en cola y se envían al volver la conexión. `brain rebuild` reconstruye la caché desde el diario.
- **Hooks** (`--hooks`): `SessionStart` hace pull y muestra una línea; `UserPromptSubmit` inyecta hasta 3
  recuerdos muy pertinentes (coincidencia estricta); `Stop` recuerda registrar lo verificado una vez en turnos
  largos con cambios y envía la cola en segundo plano.
- **MCP**: `brain mcp` (stdio) con `memory_search/get/brief/remember/related/sync`; `./install.sh --mcp`
  lo registra para todas las sesiones locales.
- **Proyectos**: `brain projects detect` lista los proyectos que Claude Code conoce y los repos Git;
  `brain projects connect <ruta>` los conecta en solo lectura. Un repo sin configurar recibe su propio
  ámbito confidencial `project:<repo>`.
- **Cloud**: `cloud/setup-script.sh` (script del entorno) clona este repo público e instala `--cloud`;
  variables del entorno `BRAIN_REMOTE_URL` y `BRAIN_REMOTE_KEY` (clave publicable) y secreto de red
  `x-brain-token` para el host del proyecto.

Pruebas: `tests/test_remote.py` usa un Postgres real con el mismo `schema.sql` y una pasarela que imita
PostgREST y el proxy de Cloud (`BRAIN_TEST_PG`).

## Conector MCP remoto (v3) — una sola memoria para todos los entornos

`remote/mcp/index.ts` (Supabase Edge Function `brain-mcp`, MCP Streamable HTTP sin estado) expone el mismo
almacén por HTTPS: funciona con el Mac apagado y desde cualquier cliente MCP. No guarda nada propio: usa las RPC
`brain_*` con el token del cliente, así que permisos por ámbito, rechazo de secretos, enmascarado y deduplicación
son los mismos que en el Mac. Herramientas: `search`, `fetch` (formato compatible con ChatGPT), `recent`,
`remember` (con `supersedes` para corregir), `forget`, `whoami`. Las `instructions` del servidor piden consultar
antes de responder y guardar solo lo verificado.

URL: `https://<proyecto>.supabase.co/functions/v1/brain-mcp/<token>` (o la URL sin token y la cabecera
`Authorization: Bearer <token>` / `x-brain-token`). Cada agente tiene su propio token (procedencia y revocación):

```sql
select brain.new_client('codex', array['shared','biz:*','project:*'], array['shared','biz:*','project:*']); -- devuelve el token una vez
update brain.clients set revoked_at = now() where name = 'codex';                                          -- revocar
```

| Cliente | Cómo conectarlo | Consulta / alimentación |
|---|---|---|
| Claude (Chat, Web, Desktop, móvil, Cowork, Code en la nube) | Ajustes → Conectores → Añadir conector personalizado → URL con token. Se comparte en todas las superficies de la cuenta | Por las `instructions` del servidor y la petición del usuario (sin hooks) |
| Claude Code en el Mac | Ya tiene `brain mcp` local + hooks (más rápido, con documentos indexados) | Automática (hooks) |
| ChatGPT | Ajustes → Conectores → modo desarrollador → Crear → URL con token, sin autenticación | `search`/`fetch` estándar |
| Codex (CLI/IDE) | `~/.codex/config.toml`: `[mcp_servers.brain]` con `url = "…/brain-mcp"` y `bearer_token_env_var = "BRAIN_MCP_TOKEN"`; o en el Mac, `command = "~/.claude-brain/bin/brain"`, `args = ["mcp"]` | AGENTS.md: «consulta `search` antes de responder; guarda con `remember`» |
| Otros agentes | Cualquier cliente MCP HTTP, o las RPC `brain_*` directamente | — |

El Mac recibe lo escrito por el conector en la siguiente sincronización (autosync cada 30 min o hook
SessionStart); lo escrito en el Mac llega al conector al enviarse la cola. Proyectos nuevos: `project:<nombre>`
está permitido por el comodín `project:*` sin tocar la configuración; en el Mac el ámbito se crea solo.
Esquema adicional: `remote/v3-mcp.sql` (idempotente). Pruebas: `tests/mcp_smoke.py` (Deno + Postgres de pruebas).

## Pruebas

```sh
python3 -m unittest discover -s tests -v
```

23 pruebas de extremo a extremo con `HOME`/`BRAIN_HOME` temporales (Python 3.9 y 3.13): incremental (nuevo,
modificado, movido, desaparecido, restaurado, duplicado), originales intactos, exclusión de secretos, privacidad,
aislamiento de ámbitos, correcciones, inmutabilidad, recuperación tras corrupción, restauración, exportación,
integración con `~/.claude` (idempotente y reversible), adaptadores Git/JSONL/mbox/SQLite/docx y vectores con un
Ollama simulado. Rendimiento medido: 5.000 archivos → resincronización sin cambios 0,3 s; búsqueda 0,12 s.

## Limitaciones

- No hace OCR: imágenes y PDFs escaneados se indexan solo por nombre/ruta. PDFs con texto necesitan `pdftotext`
  (`brew install poppler`); sin él, solo metadatos.
- Sin vectores, la búsqueda es léxica con sinónimos (no entiende paráfrasis); con Ollama sí, en local.
- Gmail, Supabase y otros conectores de Claude no son accesibles desde Python: Claude vuelca a `inbox/*.jsonl`
  solo lo autorizado y se indexa con el adaptador `jsonl`. GitHub requiere `gh` autenticado.
- El guardado "automático" depende de que Claude siga las reglas de `CLAUDE.md` (no hay extracción automática
  de conversaciones, a propósito).
- Movimientos entre fuentes distintas aparecen como "desaparecido" + "nuevo" (con el mismo SHA).
- El enmascarado de datos personales es por patrones (DNI/NIE/IBAN/NAF/tarjetas); los nombres propios no se ocultan.
