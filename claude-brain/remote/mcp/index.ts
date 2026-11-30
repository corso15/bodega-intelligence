// claude-brain · servidor MCP remoto (Streamable HTTP sin estado) sobre las RPC brain_* de Supabase.
// Un mismo almacén para Claude (Chat/Web/Desktop/móvil/Cowork/Code), ChatGPT, Codex y otros agentes,
// aunque el Mac esté apagado. No guarda nada propio: permisos, secretos y deduplicación los aplica la BD.
// Token del cliente (≥32 caracteres; en la BD solo su SHA-256), por orden de preferencia:
//   cabecera x-brain-token · Authorization: Bearer <token> · último segmento de la URL (/brain-mcp/<token>)
import "jsr:@supabase/functions-js/edge-runtime.d.ts";

const BASE = Deno.env.get("SUPABASE_URL")!;
const KEY = Deno.env.get("BRAIN_PUBLIC_KEY") ?? Deno.env.get("SUPABASE_ANON_KEY")!; // clave pública, nunca la de servicio
const VERSION = "3.0.0";
const INSTRUCTIONS =
  "Memoria compartida de Migue (negocios Bodega La Esquina/La Niña y sus proyectos). " +
  "Antes de responder sobre sus negocios, proyectos, decisiones o preferencias, usa `search` con 2-4 palabras clave " +
  "y abre con `fetch` solo lo necesario. Cita uid y fuente; un dato provisional no es definitivo; para cifras abre el original. " +
  "Guarda con `remember` solo hechos verificados, decisiones, correcciones o preferencias estables, en una frase, con fuente " +
  "y el ámbito adecuado (ver `whoami`). Para corregir, `remember` con supersedes=<uid>. Nunca guardes secretos ni conversaciones.";

class RpcError extends Error {
  constructor(msg: string, public status = 400) { super(msg); }
}

async function rpc(token: string, fn: string, args: Record<string, unknown>): Promise<any> {
  const headers: Record<string, string> = { "content-type": "application/json", apikey: KEY, "x-brain-token": token };
  if (!KEY.startsWith("sb_")) headers.authorization = "Bearer " + KEY;
  const r = await fetch(`${BASE}/rest/v1/rpc/${fn}`, { method: "POST", headers, body: JSON.stringify(args) });
  const body = await r.text();
  if (!r.ok) {
    let msg = body.slice(0, 300);
    try { msg = JSON.parse(body).message ?? msg; } catch { /* texto plano */ }
    throw new RpcError(msg, r.status === 401 || /token/.test(msg) ? 401 : 400);
  }
  return body ? JSON.parse(body) : null;
}

// ------------------------------------------------------------------ privacidad (como claude_brain/privacy.py)
const SECRET = [
  /-----BEGIN [A-Z ]*PRIVATE KEY-----/, /\b(sk-ant-[\w-]{10,}|sk-[\w-]{20,}|sk_live_\w{10,}|rk_live_\w{10,})/,
  /\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|\bgithub_pat_\w{20,}/, /\bAKIA[0-9A-Z]{16}\b/, /\bxox[abprs]-[\w-]{10,}/,
  /\bya29\.[\w-]{20,}|\bAIza[\w-]{35}\b/, /\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}/, /\b[a-z][a-z0-9+.-]*:\/\/[^\s:/@]+:[^\s@/]{3,}@/,
  /\b(password|passwd|pwd|contrase(ñ|n)a|clave|secret|token|api[_-]?key|access[_-]?key|bearer)\b\s*[:=]\s*['"]?[^\s'"]{6,}/i,
];
function luhn(d: string): boolean {
  let s = 0, alt = false;
  for (let i = d.length - 1; i >= 0; i--) { let n = +d[i]; if (alt) { n *= 2; if (n > 9) n -= 9; } s += n; alt = !alt; }
  return s % 10 === 0;
}
function redact(t: string): string {
  return t
    .replace(/\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){3,7}(?:[ ]?[A-Z0-9]{1,3})?\b/g, (m) => `[IBAN …${m.replace(/\W/g, "").slice(-4)}]`)
    .replace(/\b\d{8}[ -]?[TRWAGMYFPDXBNJZSQVHLCKE]\b/g, "[DNI]")
    .replace(/\b[XYZ][ -]?\d{7}[ -]?[TRWAGMYFPDXBNJZSQVHLCKE]\b/g, "[NIE]")
    .replace(/\b\d{2}[ /]?\d{8}[ /]?\d{2}\b/g, (m) => (m.replace(/\D/g, "").length === 12 ? "[NAF]" : m))
    .replace(/\b(?:\d[ -]?){13,19}\b/g, (m) => {
      const d = m.replace(/\D/g, "");
      return d.length >= 13 && d.length <= 19 && luhn(d) ? `[tarjeta …${d.slice(-4)}]` : m;
    });
}

// ------------------------------------------------------------------ eventos (formato de claude_brain/memory.py)
function canon(v: unknown): string {
  if (Array.isArray(v)) return "[" + v.map(canon).join(",") + "]";
  if (v && typeof v === "object") {
    return "{" + Object.keys(v as object).sort().map((k) => JSON.stringify(k) + ":" + canon((v as any)[k])).join(",") + "}";
  }
  return JSON.stringify(v);
}
async function sha256(s: string): Promise<string> {
  const h = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
  return [...new Uint8Array(h)].map((b) => b.toString(16).padStart(2, "0")).join("");
}
const nowIso = () => new Date().toISOString().replace(/\.\d+Z$/, "Z");
const hex = (n: number) => [...crypto.getRandomValues(new Uint8Array(n))].map((b) => b.toString(16).padStart(2, "0")).join("");

async function push(token: string, ev: Record<string, unknown>) {
  const res = await rpc(token, "brain_push", { events: [{ ...ev, event_id: await sha256(canon(ev)) }] });
  if (res.rejected?.length) throw new RpcError("Rechazado por el servidor: " + res.rejected[0].reason);
  return res;
}

// ------------------------------------------------------------------ herramientas
const KINDS = ["fact", "decision", "correction", "preference", "note"];
const TOOLS = [
  { name: "search", title: "Buscar en la memoria",
    description: "Busca recuerdos activos (hechos, decisiones, correcciones, preferencias) por palabras clave.",
    inputSchema: { type: "object", properties: {
      query: { type: "string", description: "2-6 palabras clave" },
      scope: { type: "string", description: "Opcional: limitar a un ámbito (ver whoami)" },
      limit: { type: "integer", minimum: 1, maximum: 20, default: 8 } }, required: ["query"] },
    annotations: { readOnlyHint: true } },
  { name: "fetch", title: "Detalle de un recuerdo",
    description: "Devuelve un recuerdo completo por su id (uid de search).",
    inputSchema: { type: "object", properties: { id: { type: "string" } }, required: ["id"] },
    annotations: { readOnlyHint: true } },
  { name: "recent", title: "Recuerdos recientes",
    description: "Últimos recuerdos activos, opcionalmente de un ámbito. Útil para ponerse al día.",
    inputSchema: { type: "object", properties: { scope: { type: "string" },
      limit: { type: "integer", minimum: 1, maximum: 30, default: 10 } } },
    annotations: { readOnlyHint: true } },
  { name: "remember", title: "Guardar en la memoria",
    description: "Guarda UNA afirmación breve y verificada. Rechaza secretos; enmascara DNI/NIE/IBAN/tarjetas. " +
      "Para corregir otro recuerdo indica supersedes=<uid>.",
    inputSchema: { type: "object", properties: {
      text: { type: "string", maxLength: 1200 },
      scope: { type: "string", description: "shared | biz:la-esquina | biz:la-nina | project:<nombre>" },
      kind: { type: "string", enum: KINDS, default: "fact" },
      source: { type: "string", description: "De dónde sale: 'usuario', ruta, URL o tabla" },
      source_date: { type: "string", description: "AAAA-MM-DD del dato, si se conoce" },
      confidence: { type: "number", minimum: 0, maximum: 1, default: 0.8 },
      provisional: { type: "boolean", default: false },
      supersedes: { type: "string", description: "uid del recuerdo que corrige" },
      tags: { type: "array", items: { type: "string" } } },
      required: ["text", "scope", "source"] },
    annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: true } },
  { name: "forget", title: "Retirar un recuerdo",
    description: "Retira un recuerdo erróneo (queda en el historial). Para corregirlo es mejor remember con supersedes.",
    inputSchema: { type: "object", properties: { id: { type: "string" }, reason: { type: "string" } },
      required: ["id", "reason"] },
    annotations: { readOnlyHint: false, destructiveHint: true } },
  { name: "whoami", title: "Ámbitos accesibles",
    description: "Cliente y ámbitos de lectura/escritura de este conector.",
    inputSchema: { type: "object", properties: {} }, annotations: { readOnlyHint: true } },
];

const line = (f: any) =>
  `${f.uid} [${f.scope}] ${f.kind}${f.source_date ? " " + f.source_date : ""} c=${Number(f.confidence).toFixed(2)}` +
  `${f.provisional ? " PROVISIONAL" : ""} — ${f.text} (fuente: ${f.source}; origen: ${f.origin})`;

async function callTool(token: string, name: string, a: any): Promise<{ text: string; data?: unknown }> {
  switch (name) {
    case "search": {
      const hits = await rpc(token, "brain_search", { q: String(a.query ?? ""), scopes: a.scope ? [a.scope] : null,
        lim: Math.min(Number(a.limit ?? 8), 20) });
      const results = (hits ?? []).map((h: any) => ({ id: h.uid, title: h.text.slice(0, 90),
        url: `brain://fact/${h.uid}`, scope: h.scope, kind: h.kind, date: h.source_date, text: h.text.slice(0, 300) }));
      return { text: JSON.stringify({ results }), data: { results } };
    }
    case "fetch": {
      const f = await rpc(token, "brain_get", { uid: String(a.id ?? "") });
      if (!f) throw new RpcError("No existe o no es accesible: " + a.id);
      const doc = { id: f.uid, title: f.text.slice(0, 90), text: f.text, url: `brain://fact/${f.uid}`, metadata: f };
      return { text: JSON.stringify(doc), data: doc };
    }
    case "recent": {
      const rows = await rpc(token, "brain_recent", { scope: a.scope ?? null, lim: Math.min(Number(a.limit ?? 10), 30) });
      return { text: rows?.length ? rows.map(line).join("\n") : "Sin recuerdos.", data: { results: rows } };
    }
    case "remember": {
      let text = String(a.text ?? "").split(/\s+/).join(" ").trim();
      const source = String(a.source ?? "").trim();
      const kind = KINDS.includes(a.kind) ? a.kind : "fact";
      if (!text || text.length > 1200) throw new RpcError("El recuerdo debe ser una afirmación breve (1-1200 caracteres).");
      if (!source) throw new RpcError("Falta la fuente (source).");
      if (!a.scope) throw new RpcError("Falta el ámbito (scope).");
      if (a.source_date && !/^\d{4}-\d{2}(-\d{2})?$/.test(a.source_date)) throw new RpcError("source_date en formato AAAA-MM-DD.");
      if (SECRET.some((rx) => rx.test(text) || rx.test(source))) throw new RpcError("No se guarda: parece contener un secreto.");
      text = redact(text);
      let supersedes: string | null = null;
      if (a.supersedes) {
        const old = await rpc(token, "brain_get", { uid: String(a.supersedes) });
        if (!old) throw new RpcError("No existe el recuerdo a corregir: " + a.supersedes);
        if (old.scope !== a.scope) throw new RpcError(`La corrección debe ir en el mismo ámbito (${old.scope}).`);
        supersedes = old.uid;
      }
      const uid = "f-" + hex(6);
      const conf = Math.round(Math.min(Math.max(Number(a.confidence ?? 0.8), 0), 1) * 100) / 100;
      const ev = { op: "remember", uid, kind, text, scope: String(a.scope), source, source_date: a.source_date ?? null,
        confidence: conf, provisional: !!a.provisional, supersedes,
        tags: [...new Set((a.tags ?? []).map(String))].sort(), entities: [], at: nowIso() };
      const res = await push(token, ev);
      return { text: res.accepted ? `Guardado ${uid} [${ev.scope}]` : `Ya existía (duplicado) [${ev.scope}]`, data: { uid, ...res } };
    }
    case "forget": {
      const f = await rpc(token, "brain_get", { uid: String(a.id ?? "") });
      if (!f) throw new RpcError("No existe o no es accesible: " + a.id);
      await push(token, { op: "retract", uid: f.uid, scope: f.scope, reason: String(a.reason ?? "").slice(0, 300), at: nowIso() });
      return { text: `Retirado ${f.uid} (queda en el historial).` };
    }
    case "whoami": {
      const w = await rpc(token, "brain_whoami", {});
      return { text: `Cliente ${w.client} · lee ${w.read_scopes.join(", ")} · escribe ${w.write_scopes.join(", ")}`, data: w };
    }
  }
  throw new RpcError("Herramienta desconocida: " + name);
}

// ------------------------------------------------------------------ transporte MCP
const CORS = { "access-control-allow-origin": "*", "access-control-allow-headers": "*",
  "access-control-allow-methods": "POST, GET, OPTIONS, DELETE", "access-control-expose-headers": "mcp-session-id" };
const json = (obj: unknown, status = 200) =>
  new Response(obj === null ? null : JSON.stringify(obj), { status, headers: { ...CORS, "content-type": "application/json" } });

function tokenOf(req: Request): string {
  const h = req.headers.get("x-brain-token") ?? req.headers.get("authorization")?.replace(/^bearer\s+/i, "") ?? "";
  if (h.length >= 32) return h;
  const seg = new URL(req.url).pathname.split("/").filter(Boolean).pop() ?? "";
  return seg.length >= 32 ? decodeURIComponent(seg) : "";
}

async function handle(token: string, m: any): Promise<any | null> {
  const id = m?.id;
  const ok = (result: unknown) => ({ jsonrpc: "2.0", id, result });
  const err = (code: number, message: string) => ({ jsonrpc: "2.0", id: id ?? null, error: { code, message } });
  if (!m || m.jsonrpc !== "2.0" || typeof m.method !== "string") return err(-32600, "Solicitud no válida");
  if (id === undefined) return null; // notificación
  try {
    switch (m.method) {
      case "initialize":
        await rpc(token, "brain_whoami", {}); // valida el token al conectar
        return ok({ protocolVersion: m.params?.protocolVersion ?? "2025-06-18",
          capabilities: { tools: { listChanged: false } },
          serverInfo: { name: "claude-brain", title: "Memoria claude-brain", version: VERSION }, instructions: INSTRUCTIONS });
      case "ping": return ok({});
      case "tools/list": return ok({ tools: TOOLS });
      case "tools/call": {
        try {
          const r = await callTool(token, m.params?.name, m.params?.arguments ?? {});
          return ok({ content: [{ type: "text", text: r.text }],
            ...(r.data && typeof r.data === "object" && !Array.isArray(r.data) ? { structuredContent: r.data } : {}) });
        } catch (e) {
          if (e instanceof RpcError && e.status === 401) throw e;
          return ok({ content: [{ type: "text", text: (e as Error).message }], isError: true });
        }
      }
      case "resources/list": return ok({ resources: [] });
      case "prompts/list": return ok({ prompts: [] });
      default: return err(-32601, "Método no admitido: " + m.method);
    }
  } catch (e) {
    if (e instanceof RpcError && e.status === 401) throw e;
    return err(-32603, (e as Error).message);
  }
}

Deno.serve(async (req) => {
  if (req.method === "OPTIONS") return new Response(null, { headers: CORS });
  if (req.method !== "POST") return json({ error: "Usa POST (MCP Streamable HTTP sin estado)" }, 405);
  const token = tokenOf(req);
  if (!token) return json({ error: "Falta el token del cliente" }, 401);
  let body: any;
  try { body = await req.json(); } catch { return json({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "JSON no válido" } }, 400); }
  try {
    if (Array.isArray(body)) {
      const out = (await Promise.all(body.map((m) => handle(token, m)))).filter((x) => x !== null);
      return out.length ? json(out) : new Response(null, { status: 202, headers: CORS });
    }
    const out = await handle(token, body);
    return out === null ? new Response(null, { status: 202, headers: CORS }) : json(out);
  } catch (e) {
    return json({ error: (e as Error).message }, 401);
  }
});
