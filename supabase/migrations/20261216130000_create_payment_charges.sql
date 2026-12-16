-- Appetito OC-04: cobrancas Pix (Mercado Pago) e estornos.
-- A cobranca nasce vinculada ao pedido e ao restaurante; o valor e sempre o
-- total gravado do pedido (o nucleo nunca aceita valor do cliente). O indice
-- parcial garante no banco no maximo uma cobranca ativa por pedido, mesmo com
-- requisicoes concorrentes. Estornos sao integrais e idempotentes: existe no
-- maximo um registro de estorno por cobranca.
-- Apenas o nucleo (service_role) le/escreve; frontends nunca acessam o
-- Supabase. Migration escrita para revisao; NAO aplicar sem aprovacao do
-- Andre/Muse.

begin;

-- Estado de pagamento persistido no pedido. Pedidos antigos com pagamento
-- confirmado sao preservados como pagos; os demais iniciam pendentes.
alter table public.orders
  add column if not exists payment_status text not null default 'pending'
  check (payment_status in ('pending', 'unpaid', 'paid', 'refunded', 'failed'));

update public.orders
set payment_status = case
  when payment_confirmed_at is not null then 'paid'
  else 'pending'
end;

create table if not exists public.payment_charges (
  id uuid primary key default gen_random_uuid(),
  order_id uuid not null references public.orders (id) on delete restrict,
  restaurant_id uuid not null references public.restaurants (id) on delete restrict,
  provider text not null default 'mercado_pago'
    check (provider in ('mercado_pago')),
  external_id text null,
  status text not null default 'creating'
    check (status in (
      'creating',
      'pending',
      'paid',
      'expired',
      'cancelled',
      'failed',
      'refunded'
    )),
  amount_cents bigint not null check (amount_cents > 0),
  currency text not null default 'BRL'
    check (currency = 'BRL'),
  description text not null default 'Pedido Appetito',
  copy_paste_code text null,
  qr_code_base64 text null,
  ticket_url text null,
  expires_at timestamptz not null,
  paid_at timestamptz null,
  refunded_at timestamptz null,
  failure_reason text null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

-- No maximo uma cobranca ativa (criando/pendente) por pedido.
create unique index if not exists payment_charges_one_active_per_order_idx
  on public.payment_charges (order_id)
  where status in ('creating', 'pending');

-- Identificador do provedor e unico por provedor quando existir.
create unique index if not exists payment_charges_provider_external_unique
  on public.payment_charges (provider, external_id)
  where external_id is not null;

create index if not exists payment_charges_order_created_idx
  on public.payment_charges (order_id, created_at desc);

create index if not exists payment_charges_restaurant_status_idx
  on public.payment_charges (restaurant_id, status, created_at desc);

create table if not exists public.payment_refunds (
  id uuid primary key default gen_random_uuid(),
  order_id uuid not null references public.orders (id) on delete restrict,
  charge_id uuid not null references public.payment_charges (id) on delete restrict,
  restaurant_id uuid not null references public.restaurants (id) on delete restrict,
  provider text not null default 'mercado_pago'
    check (provider in ('mercado_pago')),
  external_id text null,
  status text not null default 'pending'
    check (status in ('pending', 'refunded', 'failed')),
  amount_cents bigint not null check (amount_cents > 0),
  currency text not null default 'BRL'
    check (currency = 'BRL'),
  idempotency_key text not null,
  failure_reason text null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  refunded_at timestamptz null
);

-- Estorno integral e idempotente: no maximo um registro por cobranca.
create unique index if not exists payment_refunds_charge_unique
  on public.payment_refunds (charge_id);

create unique index if not exists payment_refunds_provider_idempotency_unique
  on public.payment_refunds (provider, idempotency_key);

create index if not exists payment_refunds_order_created_idx
  on public.payment_refunds (order_id, created_at desc);

create index if not exists payment_refunds_restaurant_created_idx
  on public.payment_refunds (restaurant_id, created_at desc);

alter table public.payment_charges enable row level security;
alter table public.payment_refunds enable row level security;

-- Remove qualquer policy existente: acesso somente pelo nucleo (service_role).
do $$
declare
  policy_record record;
begin
  for policy_record in
    select tablename, policyname
    from pg_policies
    where schemaname = 'public'
      and tablename in ('payment_charges', 'payment_refunds')
  loop
    execute format(
      'drop policy if exists %I on public.%I',
      policy_record.policyname,
      policy_record.tablename
    );
  end loop;
end $$;

revoke all on table public.payment_charges from anon;
revoke all on table public.payment_charges from authenticated;
revoke all on table public.payment_refunds from anon;
revoke all on table public.payment_refunds from authenticated;

grant select, insert, update, delete on table public.payment_charges to service_role;
grant select, insert, update, delete on table public.payment_refunds to service_role;

commit;

-- Verificacao apos aplicar (rodar separado):
-- 1) Como anon com a chave publishable:
--    GET /rest/v1/payment_charges?select=*&limit=1
--    GET /rest/v1/payment_refunds?select=*&limit=1
--    Esperado: 401/403 permission denied.
-- 2) pg_policies sem policy em payment_charges/payment_refunds; relacl so
--    postgres e service_role.
-- 3) Com service_role, inserir duas cobrancas ativas (creating/pending) para
--    o mesmo pedido: a segunda deve falhar com unique violation.
-- 4) Com service_role, inserir dois estornos para a mesma cobranca: o segundo
--    deve falhar com unique violation.
