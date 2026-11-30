-- claude-brain · almacén remoto compartido (Supabase/Postgres ≥ 15)
--
-- Pensado para un proyecto Supabase DEDICADO, separado del de producción.
-- * brain.events: diario de eventos inmutable (append-only), idempotente por event_id.
-- * brain.facts / brain.entities: proyección para búsquedas remotas (se reconstruye desde events).
-- * Acceso solo por funciones RPC (SECURITY DEFINER) con un token por cliente en la cabecera
--   `x-brain-token`; en la base solo se guarda su SHA-256. Tablas sin acceso directo (RLS sin políticas).
-- * Permisos por cliente: read_scopes / write_scopes (p. ej. un token por proyecto o entorno).
-- Idempotente: se puede aplicar varias veces.

create extension if not exists pgcrypto with schema extensions;

create schema if not exists brain;
revoke all on schema brain from public;

create table if not exists brain.clients (
    id            uuid primary key default gen_random_uuid(),
    name          text not null unique check (name ~ '^[a-z0-9][a-z0-9._:-]{1,62}$'),
    token_sha256  text not null unique check (token_sha256 ~ '^[0-9a-f]{64}$'),
    read_scopes   text[] not null,
    write_scopes  text[] not null,
    is_admin      boolean not null default false,
    created_at    timestamptz not null default now(),
    last_seen_at  timestamptz,
    revoked_at    timestamptz
);

-- Códigos de alta de un solo uso: el administrador crea el código (solo se guarda su hash) con los
-- ámbitos permitidos; el cliente se da de alta con su propio token, que nunca sale de su equipo
-- (o del proxy de Claude Code Cloud).
create table if not exists brain.enrollments (
    code_sha256   text primary key check (code_sha256 ~ '^[0-9a-f]{64}$'),
    client_name   text not null,
    read_scopes   text[] not null,
    write_scopes  text[] not null,
    expires_at    timestamptz not null,
    used_at       timestamptz,
    created_at    timestamptz not null default now()
);

create table if not exists brain.events (
    seq          bigserial primary key,
    event_id     text not null unique check (event_id ~ '^[0-9a-f]{64}$'),
    op           text not null check (op in ('remember', 'reconfirm', 'verify', 'retract', 'entity', 'relate')),
    scope        text not null check (scope ~ '^[a-z0-9:._-]{1,80}$'),
    uid          text,
    payload      jsonb not null,
    origin       text not null,
    client_id    uuid not null references brain.clients(id),
    event_at     timestamptz not null,
    received_at  timestamptz not null default now()
);
create index if not exists events_scope_seq on brain.events(scope, seq);
create index if not exists events_uid on brain.events(uid);

create table if not exists brain.facts (
    uid          text primary key,
    scope        text not null,
    kind         text not null,
    text         text not null,
    source       text not null,
    source_date  text,
    confidence   real not null,
    provisional  boolean not null default false,
    status       text not null default 'active',
    supersedes   text,
    hash         text not null,
    origin       text not null,
    recorded_at  timestamptz not null,
    verified_at  timestamptz,
    tsv          tsvector
);
create index if not exists facts_scope on brain.facts(scope, status);
create index if not exists facts_hash on brain.facts(scope, hash);
create index if not exists facts_tsv on brain.facts using gin(tsv);

create table if not exists brain.entities (
    scope   text not null,
    type    text not null,
    name    text not null,
    norm    text not null,
    aliases jsonb not null default '[]',
    primary key (scope, type, norm)
);

alter table brain.clients     enable row level security;
alter table brain.enrollments enable row level security;
alter table brain.events      enable row level security;
alter table brain.facts       enable row level security;
alter table brain.entities    enable row level security;
revoke all on all tables in schema brain from public;
do $$ begin
    if exists (select 1 from pg_roles where rolname = 'anon') then
        execute 'revoke all on all tables in schema brain from anon, authenticated';
        execute 'revoke all on schema brain from anon, authenticated';
    end if;
end $$;

-- ------------------------------------------------------------------ utilidades

create or replace function brain.fold(t text) returns text
language sql immutable parallel safe as $$
    select translate(lower(coalesce(t, '')), 'áàäâãéèëêíìïîóòöôõúùüûçñ', 'aaaaaeeeeiiiiooooouuuucn')
$$;

-- Huella de texto: misma normalización que el cliente (minúsculas, sin acentos, solo [a-z0-9ñ]).
create or replace function brain.text_hash(t text) returns text
language sql immutable parallel safe as $$
    select encode(extensions.digest(btrim(regexp_replace(brain.fold(t), '[^a-z0-9]+', ' ', 'g')), 'sha256'), 'hex')
$$;

create or replace function brain.looks_secret(t text) returns boolean
language sql immutable parallel safe as $$
    select t ~ '-----BEGIN [A-Z ]*PRIVATE KEY-----'
        or t ~ '(sk-ant-[A-Za-z0-9_-]{10,}|sk_live_[A-Za-z0-9]{10,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[abprs]-[A-Za-z0-9-]{10,})'
        or t ~ 'eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}'
        or t ~* '(password|passwd|contrase(ñ|n)a|secret|api[_-]?key)\s*[:=]\s*\S{6,}'
$$;

-- Permisos por ámbito; admite comodín final ('project:*' = todos los proyectos, actuales y futuros).
create or replace function brain.scope_ok(sc text, allowed text[]) returns boolean
language sql immutable parallel safe as $$
    select sc is not null and sc <> 'private' and exists (
        select 1 from unnest(allowed) a
         where a = sc or (right(a, 1) = '*' and left(sc, length(a) - 1) = left(a, length(a) - 1)))
$$;

create or replace function brain.current_client() returns brain.clients
language plpgsql security definer set search_path = brain, pg_temp as $$
declare
    tok text := nullif(current_setting('request.headers', true), '')::json ->> 'x-brain-token';
    c   brain.clients;
begin
    if tok is null or length(tok) < 32 then
        raise exception 'brain: falta el token del cliente' using errcode = '28000';
    end if;
    select * into c from brain.clients
     where token_sha256 = encode(extensions.digest(tok, 'sha256'), 'hex') and revoked_at is null;
    if c.id is null then
        raise exception 'brain: token no válido o revocado' using errcode = '28000';
    end if;
    update brain.clients set last_seen_at = now() where id = c.id;
    return c;
end $$;

-- Inmutabilidad del diario.
create or replace function brain.forbid_change() returns trigger
language plpgsql as $$
begin
    if current_setting('brain.allow_purge', true) = 'on' then
        return coalesce(new, old);
    end if;
    raise exception 'brain.events es inmutable';
end $$;
drop trigger if exists events_immutable on brain.events;
create trigger events_immutable before update or delete on brain.events
    for each row execute function brain.forbid_change();

-- ------------------------------------------------------------------ proyección

create or replace function brain.project(e brain.events) returns void
language plpgsql security definer set search_path = brain, pg_temp as $$
declare
    p jsonb := e.payload;
    canonical text;
begin
    if e.op = 'remember' then
        insert into brain.facts(uid, scope, kind, text, source, source_date, confidence, provisional, status,
                                supersedes, hash, origin, recorded_at, verified_at, tsv)
        values (e.uid, e.scope, p->>'kind', p->>'text', p->>'source', p->>'source_date',
                coalesce((p->>'confidence')::real, 0.8), coalesce((p->>'provisional')::boolean, false), 'active',
                p->>'supersedes', brain.text_hash(p->>'text'), e.origin, e.event_at, e.event_at,
                to_tsvector('simple', brain.fold((p->>'text') || ' ' || coalesce(p->>'tags', '') || ' ' ||
                            regexp_replace(p->>'text', '[^[:alnum:]]+', ' ', 'g'))))
        on conflict (uid) do nothing;
        if p->>'supersedes' is not null then
            update brain.facts set status = 'superseded'
             where uid = p->>'supersedes' and scope = e.scope and status = 'active';
        end if;
        -- Deduplicación determinista: entre recuerdos activos idénticos del mismo ámbito se conserva
        -- el más antiguo (recorded_at, uid); el resto pasa a 'merged'. Converge en todos los equipos.
        select uid into canonical from brain.facts
         where scope = e.scope and hash = brain.text_hash(p->>'text') and status = 'active'
         order by recorded_at, uid limit 1;
        update brain.facts set status = 'merged'
         where scope = e.scope and hash = brain.text_hash(p->>'text') and status = 'active' and uid <> canonical;
    elsif e.op in ('reconfirm', 'verify') then
        update brain.facts set verified_at = greatest(verified_at, e.event_at),
                               confidence = greatest(confidence, coalesce((p->>'confidence')::real, 0))
         where uid = e.uid and scope = e.scope;
    elsif e.op = 'retract' then
        update brain.facts set status = 'retracted' where uid = e.uid and scope = e.scope;
    elsif e.op = 'entity' then
        insert into brain.entities(scope, type, name, norm, aliases)
        values (e.scope, p->>'type', p->>'name', brain.fold(p->>'name'), coalesce(p->'aliases', '[]'))
        on conflict (scope, type, norm) do update
            set aliases = (select coalesce(jsonb_agg(distinct a), '[]') from jsonb_array_elements(
                           brain.entities.aliases || excluded.aliases) a);
    end if;
end $$;

-- ------------------------------------------------------------------ API (RPC)

create or replace function public.brain_whoami() returns jsonb
language plpgsql security definer set search_path = brain, pg_temp as $$
declare c brain.clients := brain.current_client();
begin
    return jsonb_build_object('client', c.name, 'read_scopes', c.read_scopes, 'write_scopes', c.write_scopes,
                              'head', (select coalesce(max(seq), 0) from brain.events
                                        where brain.scope_ok(scope, c.read_scopes)));
end $$;

create or replace function public.brain_enroll(code text) returns jsonb
language plpgsql security definer set search_path = brain, pg_temp as $$
declare
    tok text := nullif(current_setting('request.headers', true), '')::json ->> 'x-brain-token';
    en  brain.enrollments;
begin
    if tok is null or length(tok) < 32 then
        raise exception 'brain: el token del cliente debe tener al menos 32 caracteres' using errcode = '28000';
    end if;
    select * into en from brain.enrollments
     where code_sha256 = encode(extensions.digest(code, 'sha256'), 'hex') for update;
    if en.code_sha256 is null or en.used_at is not null or en.expires_at < now() then
        raise exception 'brain: código de alta no válido, usado o caducado' using errcode = '28000';
    end if;
    insert into brain.clients(name, token_sha256, read_scopes, write_scopes)
    values (en.client_name, encode(extensions.digest(tok, 'sha256'), 'hex'), en.read_scopes, en.write_scopes);
    update brain.enrollments set used_at = now() where code_sha256 = en.code_sha256;
    return jsonb_build_object('client', en.client_name, 'read_scopes', en.read_scopes, 'write_scopes', en.write_scopes);
end $$;

create or replace function public.brain_push(events jsonb) returns jsonb
language plpgsql security definer set search_path = brain, pg_temp as $$
declare
    c        brain.clients := brain.current_client();
    ev       jsonb;
    r_ev     brain.events;
    accepted int := 0;
    dup      int := 0;
    rejected jsonb := '[]';
    reason   text;
    fact_scope text;
begin
    if jsonb_typeof(events) <> 'array' or jsonb_array_length(events) > 500 then
        raise exception 'brain: se esperan entre 1 y 500 eventos';
    end if;
    for ev in select * from jsonb_array_elements(events) loop
        reason := null;
        if coalesce(ev->>'event_id', '') !~ '^[0-9a-f]{64}$' then
            reason := 'event_id no válido';
        elsif not brain.scope_ok(ev->>'scope', c.write_scopes) then
            reason := 'sin permiso de escritura en ' || coalesce(ev->>'scope', '?');
        elsif ev->>'op' not in ('remember', 'reconfirm', 'verify', 'retract', 'entity', 'relate') then
            reason := 'operación no admitida';
        elsif brain.looks_secret(ev::text) then
            reason := 'contiene un posible secreto';
        elsif length(ev::text) > 8000 then
            reason := 'evento demasiado grande';
        elsif ev->>'op' in ('reconfirm', 'verify', 'retract') then
            select scope into fact_scope from brain.facts where uid = ev->>'uid';
            if fact_scope is not null and fact_scope <> ev->>'scope' then
                reason := 'el recuerdo pertenece a otro ámbito';
            end if;
        end if;
        if reason is not null then
            rejected := rejected || jsonb_build_object('event_id', ev->>'event_id', 'reason', reason);
            continue;
        end if;
        insert into brain.events(event_id, op, scope, uid, payload, origin, client_id, event_at)
        values (ev->>'event_id', ev->>'op', ev->>'scope', ev->>'uid', ev - 'event_id',
                coalesce(ev->>'origin', c.name), c.id, coalesce((ev->>'at')::timestamptz, now()))
        on conflict (event_id) do nothing
        returning * into r_ev;
        if r_ev.seq is null then
            dup := dup + 1;
        else
            accepted := accepted + 1;
            perform brain.project(r_ev);
        end if;
        r_ev := null;
    end loop;
    return jsonb_build_object('accepted', accepted, 'duplicate', dup, 'rejected', rejected);
end $$;

create or replace function public.brain_pull(since bigint default 0, lim int default 500) returns jsonb
language plpgsql security definer set search_path = brain, pg_temp as $$
declare
    c    brain.clients := brain.current_client();
    evs  jsonb;
    last bigint;
begin
    with page as (
        select e.* from brain.events e
         where e.seq > since and brain.scope_ok(e.scope, c.read_scopes)
         order by e.seq limit least(greatest(lim, 1), 1000)
    )
    select coalesce(jsonb_agg(p.payload || jsonb_build_object('event_id', p.event_id, 'seq', p.seq,
                                                              'origin', p.origin, 'client', cl.name)
                              order by p.seq), '[]'),
           max(p.seq)
      into evs, last
      from page p join brain.clients cl on cl.id = p.client_id;
    return jsonb_build_object('events', evs, 'next', coalesce(last, since),
        'more', exists (select 1 from brain.events e where e.seq > coalesce(last, since)
                                                     and brain.scope_ok(e.scope, c.read_scopes)));
end $$;

-- Búsqueda remota compacta (para clientes sin caché local): solo recuerdos activos de ámbitos legibles.
create or replace function public.brain_search(q text, scopes text[] default null, lim int default 8)
returns jsonb language plpgsql security definer set search_path = brain, pg_temp as $$
declare
    c brain.clients := brain.current_client();
    base text := plainto_tsquery('simple', brain.fold(q))::text;
    -- Prefijos (proveedor → proveedores) y coincidencia parcial (OR); las que cumplen todas las palabras van primero.
    pre text := regexp_replace(base, '''([^'']+)''', '''\1'':*', 'g');
    q_and tsquery := nullif(pre, '')::tsquery;
    q_or tsquery := nullif(replace(pre, ' & ', ' | '), '')::tsquery;
begin
    if q_or is null then
        return '[]'::jsonb;
    end if;
    return coalesce((select jsonb_agg(r) from (
        select f.uid, f.scope, f.kind, f.text, f.source, f.source_date, f.confidence, f.provisional, f.origin,
               round(((ts_rank(f.tsv, q_or) + case when f.tsv @@ q_and then 1 else 0 end) * f.confidence)::numeric, 4) as score
          from brain.facts f
         where f.status = 'active' and f.tsv @@ q_or and brain.scope_ok(f.scope, c.read_scopes)
           and (scopes is null or f.scope = any(scopes))
         order by (f.tsv @@ q_and) desc, ts_rank(f.tsv, q_or) * f.confidence desc, f.recorded_at desc
         limit least(greatest(lim, 1), 50)) r), '[]');
end $$;

-- Altas (solo administración: SQL con rol de servicio, nunca desde clientes).
create or replace function brain.create_enrollment(code text, client_name text, read_scopes text[],
                                                   write_scopes text[], valid interval default '24 hours')
returns void language sql security definer set search_path = brain, pg_temp as $$
    insert into brain.enrollments(code_sha256, client_name, read_scopes, write_scopes, expires_at)
    values (encode(extensions.digest(code, 'sha256'), 'hex'), client_name, read_scopes, write_scopes, now() + valid)
$$;

-- Diagnóstico sin exponer secretos: solo indica si llega el token y su rango de longitud.
create or replace function public.brain_ping() returns jsonb
language sql stable security definer set search_path = brain, pg_temp as $$
    select jsonb_build_object('token_present', h ? 'x-brain-token',
           'token_len_ok', length(coalesce(h->>'x-brain-token', '')) >= 32,
           'token_len_bucket', case when not (h ? 'x-brain-token') then 'none'
                                    when length(h->>'x-brain-token') < 16 then '<16'
                                    when length(h->>'x-brain-token') < 32 then '16-31' else '>=32' end,
           'has_bearer_prefix', coalesce(h->>'x-brain-token', '') ilike 'bearer %')
      from (select coalesce(nullif(current_setting('request.headers', true), '')::jsonb, '{}'::jsonb) h) s
$$;

revoke all on function brain.create_enrollment(text, text, text[], text[], interval) from public;
revoke all on function brain.project(brain.events) from public;
revoke all on function brain.current_client() from public;
revoke all on function public.brain_whoami(), public.brain_enroll(text), public.brain_push(jsonb),
                public.brain_pull(bigint, int), public.brain_search(text, text[], int), public.brain_ping() from public;
do $$ begin
    if exists (select 1 from pg_roles where rolname = 'anon') then
        -- Supabase concede por defecto EXECUTE a anon/authenticated: se cierra todo salvo la API.
        execute 'revoke all on function brain.create_enrollment(text, text, text[], text[], interval),
                 brain.project(brain.events), brain.current_client() from anon, authenticated';
        execute 'revoke all on function public.brain_whoami(), public.brain_enroll(text), public.brain_push(jsonb),
                 public.brain_pull(bigint, int), public.brain_search(text, text[], int), public.brain_ping() from authenticated';
        execute 'grant execute on function public.brain_whoami(), public.brain_enroll(text), public.brain_push(jsonb),
                 public.brain_pull(bigint, int), public.brain_search(text, text[], int), public.brain_ping() to anon';
    end if;
end $$;
