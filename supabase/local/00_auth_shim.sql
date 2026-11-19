-- Solo para desarrollo SIN Supabase (Postgres simple vía docker-compose).
-- Imita lo mínimo de Supabase que usan las migraciones: esquema auth,
-- auth.users, auth.uid() y los roles anon/authenticated.
-- NO ejecutar en un proyecto de Supabase real.

create schema if not exists auth;

create table if not exists auth.users (
  id uuid primary key,
  email text unique,
  raw_user_meta_data jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now()
);

create or replace function auth.uid() returns uuid
language sql stable as $$
  select nullif(current_setting('request.jwt.claim.sub', true), '')::uuid
$$;

do $$
begin
  if not exists (select 1 from pg_roles where rolname = 'anon') then
    create role anon nologin;
  end if;
  if not exists (select 1 from pg_roles where rolname = 'authenticated') then
    create role authenticated nologin;
  end if;
end;
$$;
