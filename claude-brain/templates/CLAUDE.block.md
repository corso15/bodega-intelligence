## Memoria global (claude-brain)
Índice local en `~/.claude-brain`, CLI `brain`. Es memoria de apoyo: **mandan los documentos originales, la BD y los datos recientes**; si discrepan, gana el original y se corrige el recuerdo (`--kind correction --supersedes F<id>`).
- Antes de una tarea que dependa de contexto previo (proveedores, decisiones, rutas, otros proyectos): `brain search "<términos>"` (5–8 resultados, solo ámbitos del proyecto actual). Abre el original (`brain get D<id>` da la ruta) antes de usar cifras. Resumen del proyecto: `brain brief`.
- Guarda sin que te lo pidan, en una línea, lo durable y verificable: hechos, correcciones, preferencias operativas, decisiones. `brain remember "<afirmación>" --kind fact|decision|correction|preference --source "<ruta|URL|tabla|usuario>" [--date AAAA-MM-DD] [--confidence 0-1] [--provisional] [--entity "Nombre"]`. Nunca conversaciones, secretos, ni DNI/IBAN/NAF; cifras con local, periodo y fuente.
- Ámbitos separados (cada negocio/proyecto + `private`). Consultar otro ámbito confidencial (`--scope X --allow-cross`) o copiar datos entre ámbitos: solo con permiso explícito del usuario.
- Fuentes nuevas (`brain source add …`) solo con autorización. claude-brain nunca modifica originales ni escribe en producción.
- Referencia completa: skill `brain`.
