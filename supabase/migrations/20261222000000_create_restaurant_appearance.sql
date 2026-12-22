-- Aparência por canal (layouts + temas + cores da marca).
-- Migration escrita para revisão; NÃO aplicada. Aplicar somente com
-- aprovação separada do André e verificar RLS/grants depois.
-- restaurants é a fonte oficial; uma linha por restaurante/canal.

begin;

create table if not exists public.restaurant_appearance (
  restaurant_id uuid not null references public.restaurants (id) on delete cascade,
  channel text not null check (channel in ('cardapio', 'aplicacao', 'totem')),
  layout_id text not null check (char_length(layout_id) between 1 and 32),
  theme_id text not null check (char_length(theme_id) between 1 and 32),
  custom jsonb not null default '{}'::jsonb,
  updated_by uuid null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  primary key (restaurant_id, channel)
);

alter table public.restaurant_appearance enable row level security;

revoke all on table public.restaurant_appearance from anon;
revoke all on table public.restaurant_appearance from authenticated;
grant select, insert, update, delete on table public.restaurant_appearance to service_role;

commit;

-- Verificação pós-aplicação: RLS habilitado, sem policies, grants somente
-- para service_role; anon/authenticated sem acesso. Leitura pública do
-- visual passa pelo núcleo (GET /public/appearance/{slug}), nunca direto.
