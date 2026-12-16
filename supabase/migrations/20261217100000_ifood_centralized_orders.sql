-- OC-08: vínculo seguro entre restaurantes Appetito e lojas iFood.
-- Migration escrita para revisão; não aplicar antes da aprovação do André/Muse.

begin;

create table if not exists public.ifood_restaurant_settings (
  restaurant_id uuid primary key references public.restaurants (id) on delete cascade,
  merchant_id text not null unique check (length(trim(merchant_id)) between 1 and 120),
  order_mode text not null default 'centralized'
    check (order_mode in ('centralized', 'local')),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table if not exists public.ifood_order_actions (
  id uuid primary key default gen_random_uuid(),
  restaurant_id uuid not null references public.restaurants (id) on delete cascade,
  external_order_id text not null,
  action text not null check (action in ('confirm', 'cancel', 'ready', 'dispatch')),
  reason_code text null,
  status text not null default 'requesting'
    check (status in ('requesting', 'sent', 'failed')),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (restaurant_id, external_order_id, action)
);

alter table public.ifood_restaurant_settings enable row level security;
alter table public.ifood_order_actions enable row level security;
revoke all on table public.ifood_restaurant_settings from anon;
revoke all on table public.ifood_restaurant_settings from authenticated;
grant select, insert, update, delete on table public.ifood_restaurant_settings to service_role;
revoke all on table public.ifood_order_actions from anon;
revoke all on table public.ifood_order_actions from authenticated;
grant select, insert, update, delete on table public.ifood_order_actions to service_role;

alter table public.orders
  add column if not exists external_order_id text null,
  add column if not exists ifood_payload jsonb null,
  add column if not exists ifood_amounts_match boolean null,
  add column if not exists ifood_customer jsonb null,
  add column if not exists ifood_address jsonb null,
  add column if not exists ifood_payment jsonb null,
  add column if not exists ifood_card_brand text null,
  add column if not exists ifood_change_for numeric null,
  add column if not exists ifood_delivery_by text null;

alter table public.order_items
  add column if not exists ifood_payload jsonb null;

create unique index if not exists orders_ifood_external_unique
  on public.orders (restaurant_id, external_order_id)
  where order_source = 'ifood' and external_order_id is not null;

create index if not exists ifood_settings_merchant_idx
  on public.ifood_restaurant_settings (merchant_id);

commit;

-- Verificação após aplicar: ifood_restaurant_settings sem policies e sem grants
-- para anon/authenticated; somente service_role possui acesso à tabela.
