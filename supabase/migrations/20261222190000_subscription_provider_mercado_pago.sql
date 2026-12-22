-- Troca da assinatura SaaS Stripe -> Mercado Pago (decisão 22/12/2026).
-- Colunas genéricas provider_* ao lado das stripe_* (histórico e rota
-- de reversão preservados; nenhuma coluna Stripe é apagada aqui).
-- Migration escrita para revisão; NÃO aplicar sem aprovação do André.
-- Aplicar ANTES de configurar MERCADO_PAGO_ACCESS_TOKEN/catálogo no
-- núcleo: sem ela, webhook de assinatura falha e o Mercado Pago
-- reentrega (nenhuma ativação é perdida em silêncio).

begin;

alter table public.restaurant_subscriptions
  add column if not exists provider text null
    check (provider in ('stripe', 'mercado_pago')),
  add column if not exists provider_customer_id text null,
  add column if not exists provider_subscription_id text null,
  add column if not exists provider_status text null;

alter table public.subscription_invoices
  add column if not exists provider text null
    check (provider in ('stripe', 'mercado_pago')),
  add column if not exists provider_invoice_id text null,
  add column if not exists provider_subscription_id text null;

alter table public.subscription_changes
  add column if not exists provider text null
    check (provider in ('stripe', 'mercado_pago')),
  add column if not exists provider_subscription_id text null;

-- Backfill do que já existe como Stripe.
update public.restaurant_subscriptions
set provider = 'stripe',
    provider_customer_id = stripe_customer_id,
    provider_subscription_id = stripe_subscription_id,
    provider_status = stripe_status
where provider is null
  and (stripe_subscription_id is not null or stripe_customer_id is not null);

update public.subscription_invoices
set provider = 'stripe',
    provider_invoice_id = stripe_invoice_id,
    provider_subscription_id = stripe_subscription_id
where provider is null;

update public.subscription_changes
set provider = 'stripe',
    provider_subscription_id = stripe_subscription_id
where provider is null;

-- Fatura/troca do Mercado Pago não tem id Stripe.
alter table public.subscription_invoices
  alter column stripe_invoice_id drop not null;
alter table public.subscription_changes
  alter column stripe_subscription_id drop not null;

-- Unicidade dos ids genéricos (nulos não colidem no Postgres); é o
-- alvo do upsert on_conflict do núcleo.
create unique index if not exists restaurant_subscriptions_provider_sub_unique
  on public.restaurant_subscriptions (provider_subscription_id);
create unique index if not exists subscription_invoices_provider_invoice_unique
  on public.subscription_invoices (provider_invoice_id);
create index if not exists subscription_invoices_provider_sub_idx
  on public.subscription_invoices (provider_subscription_id);
create index if not exists subscription_changes_provider_sub_idx
  on public.subscription_changes (provider_subscription_id);

commit;

-- Verificação pós-aplicação (rodar separado):
-- 1) RLS continua ligado e grants só service_role nas três tabelas
--    (esta migration não mexe em policies/grants).
-- 2) Linhas antigas com provider='stripe' e provider_* = stripe_*.
-- 3) Inserir fatura com stripe_invoice_id nulo e provider_invoice_id
--    preenchido funciona; repetir o mesmo provider_invoice_id falha.
