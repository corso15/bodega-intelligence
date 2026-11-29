# Saneamiento de la ingesta Gmail — bodegalaesquina78@gmail.com

Estado: **diagnóstico hecho, implementación bloqueada por acceso al repositorio de la app**.
Fecha del diagnóstico: 2026-11-29. Todo lo de aquí se obtuvo con SQL de solo lectura; no se ha
escrito nada en Supabase, Gmail ni Vercel.

## 1. Dónde vive cada cosa

| Pieza | Ubicación |
|---|---|
| Código de la app (Next.js) | GitHub `corso15/-bodega-intelligence` (con guion), rama `main` |
| Despliegue | Vercel, proyecto `bodega-intelligence-ev4g` (push a `main` → producción) |
| Endpoint de ingesta | `POST https://bodega-intelligence-ev4g.vercel.app/api/cron/gmail-ingest` |
| Cron | `pg_cron` job 4 `gmail-invoice-ingest`, `7,22,37,52 * * * *`, Bearer con secreto de Vault `numier_cron_secret` |
| Base de datos | Supabase `dujcwfkihatbslheyign` (eu-central-1) |
| Tablas Gmail | `gmail_accounts`, `gmail_label_sources`, `gmail_scan_state`, `gmail_message_progress`, `gmail_ingest_items` |
| Facturas | `purchase_invoices` (+ líneas, matches, anomalías, operaciones, movimientos de inventario) |
| Otras fuentes | `purchase_folder_ingest_items` (carpeta/iCloud), `purchase_source_records`, Numier (`numier_*`) |

Este repositorio (`corso15/bodega-intelligence`) está vacío salvo el README; no contiene la app.

## 2. Diagnóstico (bodegalaesquina78@)

1. **El histórico no entra por la fecha de inicio, no por la bandeja.**
   `gmail_accounts.import_from = 2026-10-01` y `gmail_scan_state.query = 'has:attachment after:2026/09/30'`.
   La búsqueda ya cubre todo el buzón (no solo INBOX), pero solo desde el 1/10/2026.
   `backfill_complete = true` tras 1 página y 92 mensajes; `gmail_message_progress`: 140 mensajes `done`
   entre 2026-09-30 y 2026-11-28.
2. **Etiquetas**: solo hay 2 fuentes en `gmail_label_sources`:
   - `Facturas` → `Label_3` → laEsquina (se lee).
   - `Facturas Niña` → **`label_id` NULL** → laNina. **Nunca se ha leído** (`last_success_at` NULL).
   Las ~45 etiquetas de proveedor/categoría no se usan como pista. El resto entra por la
   búsqueda general (`detection = 'discovery'`).
3. **`gmail_ingest_items` de la cuenta** (186 adjuntos):

   | status | discovery | label |
   |---|---:|---:|
   | imported | 72 | 58 |
   | dismissed | 59 | – |
   | duplicate | 15 | – |
   | review | 13 | – |
   | skipped NO_INVOICE_ATTACHMENT | 10 | – |
   | approved | 2 | – |
   | skipped BEFORE_IMPORT_START | 1 | 1 |

4. **Duplicados en `purchase_invoices` vivas (todas las fuentes)**:
   - proveedor + nº + total + fecha: **0 grupos**. proveedor + nº + total: **0 grupos**.
   - mismo `gmail_message_id`+parte → >1 factura: **0**. mismo hash entre facturas de Gmail: **0**.
   - mismo `file_sha256`: **3 grupos, 52 filas, ninguna de Gmail**:

     | archivo | filas | proveedores | estados | acción propuesta |
     |---|---:|---:|---|---|
     | `Barea2T.pdf` | 45 | 2 | reversed, review_required | revisar: PDF trimestral partido en 45 facturas; no es duplicado trivial |
     | `Mayma2T.pdf` | 2 | 2 | reversed, review_required | revisar |
     | `Ventas Facturas.pdf` | 5 | 1 | confirmed | **no tocar** (regla 4); probable PDF multifactura |

   Conclusión: los "duplicados" no vienen de Gmail sino de PDFs multifactura subidos por otra
   fuente. Confirma el criterio 5/6: *un documento ≠ una factura*; el hash de archivo **no** puede
   ser clave única de factura.
5. **Proveedor vs remitente (facturas de Gmail)**: solo Jurado Gourmet llega desde 2 dominios
   (`juradogourmet.com` y una cuenta `gmail.com`). Probablemente legítimo; validar con muestra ≤5.
6. **Salud**: cron con 672 ejecuciones `succeeded` en 7 días; `consecutive_failures = 0` en las 3 cuentas.
   `net._http_response` de las últimas 6 h: 42 respuestas HTTP 200, sin timeouts (incluye los
   dos crons, Numier y Gmail).

## 3. Diseño propuesto

### 3.1 Modelo: mensaje → adjunto → documento → factura
- **Mensaje**: `(account_id, gmail_message_id)` — id estable de Gmail; nunca el label.
- **Adjunto**: `(account_id, gmail_message_id, attachment_part_id)` + `file_sha256`. Ya existe en
  `gmail_ingest_items` (clave idempotente). Las etiquetas se guardan en `gmail_label_ids` como
  *snapshot informativo*: un cambio de etiqueta **no** cambia la clave → no reimporta.
- **Documento**: por `file_sha256` global (todas las fuentes). Si el hash ya existe en
  `purchase_invoices` / `purchase_folder_ingest_items` / `purchase_source_records`, el adjunto se
  enlaza al documento existente (`status='duplicate'`, `duplicate_of_invoice_id`) sin re-extraer.
- **Factura**: de un documento pueden salir N facturas. Clave fiscal:
  `(supplier_tax_id normalizado, invoice_number normalizado, invoice_date, total_cents)`.
  Si colisiona con otra viva (cualquier fuente, cualquier negocio) → `duplicate_candidate`, no se
  crea ni se borra nada.

### 3.2 Mapa de etiquetas (`gmail_label_map`)
Pista, nunca verdad fiscal. Columnas: `account_id, label_id (estable), label_name (último visto),
kind ∈ {proveedor, categoria, ignorar, revisar}, supplier_hint_id, business_hint, include,
last_synced_at`. Se sincroniza por `labels.list` en cada ejecución (por id, así un renombrado no
afecta). Uso:
- `proveedor`: el proveedor de la etiqueta solo se acepta si coincide con el NIF/nombre extraído
  del documento; si no coincide → `review` con motivo `LABEL_SUPPLIER_MISMATCH`.
- `categoria` (Facturas, Facturas Bebidas, Facturas comidas): se procesan; proveedor siempre por
  documento (NIF) y remitente.
- `ignorar` (bancos, TPV, SGAE, urbanismo…): no se extraen; se registran como `skipped LABEL_IGNORED`.
- `revisar` (Fenie, Gestoría, La Niña, Facturas Niña…): se listan y cuentan, **no se ingieren**
  hasta que Migue decida.
Negocio: solo se asigna automáticamente si NIF del receptor/etiqueta/cuenta coinciden; si es
ambiguo → `review` (`BUSINESS_AMBIGUOUS`).

### 3.3 Backfill histórico reanudable
- Nueva tabla `gmail_backfill_cursor (account_id, label_id, window_start, window_end, page_token,
  status, listed, new, duplicate, skipped, errors, last_error_code, updated_at)`.
- Ventanas mensuales hacia atrás desde `import_from` hasta la fecha que decida Migue; cada
  ejecución del cron procesa ≤ N mensajes y guarda `page_token` tras cada página (checkpoint).
- Idempotencia: `INSERT … ON CONFLICT (account_id, gmail_message_id, attachment_part_id) DO NOTHING`
  y `gmail_message_progress` como lease por mensaje; un reinicio repite la página sin duplicar.
- `dry_run=true` por cuenta: lista y clasifica, escribe contadores, **no** descarga ni extrae.
- Presupuesto: reutilizar `purchase_ingest_budgets` para no disparar coste de extracción.

### 3.4 Lo que no se toca
iCloud/carpeta (`purchase_folder_ingest_items`), WhatsApp, Numier, y las otras dos cuentas Gmail
(la lógica es genérica pero se activa solo para bodegalaesquina78 con un flag por cuenta).

## 4. Verificación (definición de hecho)
Consultas en [`sql/verificacion.sql`](sql/verificacion.sql). Pendiente de ejecutar tras desplegar:
- [ ] una ejecución real del cron con HTTP 200 y contadores por etiqueta;
- [ ] segunda ejecución: 0 filas nuevas en `gmail_ingest_items` y `purchase_invoices`;
- [ ] Gmail `messagesTotal` por etiqueta vs adjuntos procesados, diferencias explicadas;
- [ ] 0 facturas con proveedor ≠ NIF extraído.

## 5. Bloqueos y decisiones pendientes (Migue)
1. **Acceso al repo `corso15/-bodega-intelligence`** en la sesión de Claude Code (al añadirlo
   desde esta sesión, el control de permisos lo bloqueó). Sin él no se puede cambiar la función ni
   abrir el PR.
2. **Fecha de inicio del histórico** para bodegalaesquina78@ (hoy 2026-10-01).
3. **Etiquetas reales**: el conector Gmail de Claude está en otra cuenta (sin etiquetas de
   usuario); la lista se obtendrá con el OAuth de la app (`labels.list`) desde el código.
4. Clasificación de `Fenie`, `Gestoría`, `La Niña`, `Facturas Niña`, `Facturas*`.
5. Grupos `Barea2T.pdf` (45), `Mayma2T.pdf` (2), `Ventas Facturas.pdf` (5 confirmadas): revisión
   manual; no se aplica soft delete automático.
