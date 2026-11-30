-- v3: API para el conector MCP remoto (Claude Chat/Web/Desktop/móvil/Cowork/Code, ChatGPT, Codex…).
-- Idempotente. Solo lectura adicional (recientes y detalle) sobre ámbitos legibles por el token.

create or replace function public.brain_recent(scope text default null, lim int default 10)
returns jsonb language plpgsql security definer set search_path = brain, pg_temp as $$
declare c brain.clients := brain.current_client();
begin
    return coalesce((
        select jsonb_agg(r) from (
            select f.uid, f.scope, f.kind, f.text, f.source, f.source_date, f.confidence, f.provisional, f.origin,
                   f.recorded_at
              from brain.facts f
             where f.status = 'active' and brain.scope_ok(f.scope, c.read_scopes)
               and (brain_recent.scope is null or f.scope = brain_recent.scope)
             order by f.recorded_at desc
             limit least(greatest(lim, 1), 50)) r), '[]');
end $$;

create or replace function public.brain_get(uid text)
returns jsonb language plpgsql security definer set search_path = brain, pg_temp as $$
declare c brain.clients := brain.current_client();
begin
    return (select to_jsonb(r) from (
        select f.uid, f.scope, f.kind, f.text, f.source, f.source_date, f.confidence, f.provisional, f.origin,
               f.status, f.supersedes, f.recorded_at, f.verified_at
          from brain.facts f
         where f.uid = brain_get.uid and brain.scope_ok(f.scope, c.read_scopes)) r);
end $$;

revoke all on function public.brain_recent(text, int), public.brain_get(text) from public;
do $$ begin
    if exists (select 1 from pg_roles where rolname = 'anon') then
        execute 'revoke all on function public.brain_recent(text, int), public.brain_get(text) from authenticated';
        execute 'grant execute on function public.brain_recent(text, int), public.brain_get(text) to anon';
    end if;
    -- Función del activador de RLS automático de Supabase: solo la ejecuta el propio activador.
    if exists (select 1 from pg_proc where proname = 'rls_auto_enable' and pronamespace = 'public'::regnamespace) then
        execute 'revoke all on function public.rls_auto_enable() from public';
        if exists (select 1 from pg_roles where rolname = 'anon') then
            execute 'revoke all on function public.rls_auto_enable() from anon, authenticated';
        end if;
    end if;
end $$;

-- Administración (solo rol postgres/servicio): alta directa de un agente (conector MCP, ChatGPT, Codex…).
-- Devuelve el token UNA vez; en la BD solo queda su SHA-256. Revocar:
--   update brain.clients set revoked_at = now() where name = '<nombre>';
create or replace function brain.new_client(client_name text, read_scopes text[], write_scopes text[])
returns text language plpgsql security definer set search_path = brain, extensions, pg_temp as $$
declare tok text := translate(encode(extensions.gen_random_bytes(32), 'base64'), '+/=', '-_');
begin
    if exists (select 1 from brain.clients where name = client_name and revoked_at is null) then
        raise exception 'Ya existe un cliente activo con ese nombre: %', client_name;
    end if;
    insert into brain.clients(name, token_sha256, read_scopes, write_scopes)
    values (client_name, encode(extensions.digest(tok, 'sha256'), 'hex'), read_scopes, write_scopes);
    return tok;
end $$;
revoke all on function brain.new_client(text, text[], text[]) from public;
do $$ begin
    if exists (select 1 from pg_roles where rolname = 'anon') then
        execute 'revoke all on function brain.new_client(text, text[], text[]) from anon, authenticated';
    end if;
end $$;

-- search_path fijo en las auxiliares (aviso 0011 del linter de Supabase); todas usan nombres cualificados.
alter function brain.fold(text) set search_path = pg_catalog, pg_temp;
alter function brain.forbid_change() set search_path = pg_catalog, pg_temp;
alter function brain.looks_secret(text) set search_path = pg_catalog, pg_temp;
alter function brain.scope_ok(text, text[]) set search_path = pg_catalog, pg_temp;
alter function brain.text_hash(text) set search_path = pg_catalog, pg_temp;

-- Búsqueda: además del texto tal cual, se indexan sus palabras separadas por signos ("next.js" → next, js).
-- (brain.project se redefine en schema.sql; aquí se recalcula lo ya proyectado.)
update brain.facts set tsv = to_tsvector('simple', brain.fold(text || ' ' || regexp_replace(text, '[^[:alnum:]]+', ' ', 'g')));
