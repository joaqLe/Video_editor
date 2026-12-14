-- Fase 2: varios videos por Short (con crédito a cada creador), guion y narración con IA.

alter table public.shorts
  add column if not exists sources jsonb not null default '[]'::jsonb,
  add column if not exists script jsonb,
  add column if not exists narration jsonb;

comment on column public.shorts.sources is
  'Videos fuente: [{asset_id, credit:{creator,url,platform,own}, media_info, proxy_asset_id, audio_asset_id}]';
comment on column public.shorts.script is
  'Guion de la narración: {lines:[{start,end,text,emotion}], title, description, hashtags}';
comment on column public.shorts.narration is
  'Voz generada: {asset_id, provider, voice, duration, words:[{start,end,text}], tempo}';

alter table public.media_assets drop constraint if exists media_assets_kind_check;
alter table public.media_assets add constraint media_assets_kind_check check (kind in
  ('source', 'proxy', 'audio', 'keyframe', 'subtitles', 'narration', 'render',
   'voice_sample', 'recording', 'music', 'thumbnail'));
