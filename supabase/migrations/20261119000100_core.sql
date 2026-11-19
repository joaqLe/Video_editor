-- Fase 1: tablas núcleo (perfiles, archivos, shorts, análisis y jobs).
-- Pensado para Supabase: usa auth.users, auth.uid(), Storage y Realtime.

create extension if not exists pgcrypto;

-- ------------------------------------------------------------------ util
create or replace function public.set_updated_at()
returns trigger language plpgsql as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

-- ------------------------------------------------------------------ perfiles
create table if not exists public.profiles (
  id uuid primary key references auth.users (id) on delete cascade,
  display_name text,
  mode text not null default 'quality' check (mode in ('fast', 'quality')),
  allow_uncensored boolean not null default false,
  timezone text not null default 'America/Santiago',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create trigger profiles_updated_at before update on public.profiles
  for each row execute function public.set_updated_at();

-- Crea el perfil automáticamente al registrarse un usuario.
create or replace function public.handle_new_user()
returns trigger language plpgsql security definer set search_path = public as $$
begin
  insert into public.profiles (id, display_name)
  values (new.id, coalesce(new.raw_user_meta_data ->> 'name', split_part(new.email, '@', 1)))
  on conflict (id) do nothing;
  return new;
end;
$$;
drop trigger if exists on_auth_user_created on auth.users;
create trigger on_auth_user_created after insert on auth.users
  for each row execute function public.handle_new_user();

-- ------------------------------------------------------------------ archivos
create table if not exists public.media_assets (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  kind text not null check (kind in
    ('source', 'proxy', 'audio', 'keyframe', 'subtitles', 'render',
     'voice_sample', 'recording', 'music', 'thumbnail')),
  storage_key text not null unique,
  mime_type text not null,
  duration double precision,
  width integer,
  height integer,
  metadata jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now()
);
create index if not exists media_assets_user_idx on public.media_assets (user_id, kind);

-- ------------------------------------------------------------------ shorts
create table if not exists public.shorts (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  source_asset_id uuid not null references public.media_assets (id) on delete restrict,
  prompt text not null default '',
  status text not null default 'draft'
    check (status in ('draft', 'processing', 'ready', 'failed')),
  options jsonb not null default '{}'::jsonb,
  media_info jsonb,
  proxy_asset_id uuid references public.media_assets (id) on delete set null,
  audio_asset_id uuid references public.media_assets (id) on delete set null,
  selection jsonb,
  render_asset_id uuid references public.media_assets (id) on delete set null,
  version integer not null default 1,
  error text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index if not exists shorts_user_idx on public.shorts (user_id, created_at desc);
create trigger shorts_updated_at before update on public.shorts
  for each row execute function public.set_updated_at();

-- ------------------------------------------------------------------ análisis
-- Un análisis por video fuente: se reutiliza en cada nueva versión del Short.
create table if not exists public.analyses (
  asset_id uuid primary key references public.media_assets (id) on delete cascade,
  data jsonb not null,
  created_at timestamptz not null default now()
);

-- ------------------------------------------------------------------ jobs
create table if not exists public.jobs (
  id uuid primary key default gen_random_uuid(),
  short_id uuid not null references public.shorts (id) on delete cascade,
  user_id uuid not null references auth.users (id) on delete cascade,
  stage text,
  status text not null default 'queued'
    check (status in ('queued', 'running', 'succeeded', 'failed')),
  progress integer not null default 0 check (progress between 0 and 100),
  message text not null default '',
  error text,
  attempts integer not null default 0,
  rq_job_id text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index if not exists jobs_short_idx on public.jobs (short_id, created_at);
create trigger jobs_updated_at before update on public.jobs
  for each row execute function public.set_updated_at();

-- ------------------------------------------------------------------ RLS
-- El navegador solo lee/edita lo suyo. El worker usa la conexión de servicio.
alter table public.profiles enable row level security;
alter table public.media_assets enable row level security;
alter table public.shorts enable row level security;
alter table public.analyses enable row level security;
alter table public.jobs enable row level security;

create policy "perfil propio" on public.profiles
  for all to authenticated using (id = auth.uid()) with check (id = auth.uid());
create policy "assets propios" on public.media_assets
  for all to authenticated using (user_id = auth.uid()) with check (user_id = auth.uid());
create policy "shorts propios" on public.shorts
  for all to authenticated using (user_id = auth.uid()) with check (user_id = auth.uid());
create policy "jobs propios (lectura)" on public.jobs
  for select to authenticated using (user_id = auth.uid());
create policy "análisis de assets propios (lectura)" on public.analyses
  for select to authenticated using (
    exists (select 1 from public.media_assets a where a.id = asset_id and a.user_id = auth.uid())
  );

-- ------------------------------------------------------------------ Realtime
-- La pantalla "Procesando" escucha cambios en jobs y shorts.
do $$
begin
  if exists (select 1 from pg_publication where pubname = 'supabase_realtime') then
    alter publication supabase_realtime add table public.jobs, public.shorts;
  end if;
end;
$$;

-- ------------------------------------------------------------------ Storage
-- Buckets privados; se accede con URL firmada.
do $$
begin
  if exists (select 1 from information_schema.schemata where schema_name = 'storage') then
    insert into storage.buckets (id, name, public)
    values ('sources', 'sources', false), ('renders', 'renders', false),
           ('work', 'work', false), ('voices', 'voices', false),
           ('music', 'music', false), ('thumbnails', 'thumbnails', false)
    on conflict (id) do nothing;
  end if;
end;
$$;
