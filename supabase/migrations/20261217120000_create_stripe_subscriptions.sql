-- OC-10: estado de assinatura SaaS e histórico financeiro Stripe.
-- Migration escrita para revisão; não aplicar sem aprovação do André/Muse.

begin;

alter table public.restaurants
  add column if not exists subscription_status text not null default 'pending'
    check (subscription_status in (
      'pending', 'trialing', 'active', 'past_due', 'suspended', 'canceled', 'incomplete'
    )),
  add column if not exists subscription_plan_code text null,
  add column if not exists subscription_past_due_since timestamptz null;

create table if not exists public.restaurant_subscriptions (
  restaurant_id uuid primary key references public.restaurants (id) on delete cascade,
  stripe_customer_id text null unique,
  stripe_subscription_id text null unique,
  plan_code text null,
  status text not null default 'pending'
    check (status in (
      'pending', 'trialing', 'active', 'past_due', 'suspended', 'canceled', 'incomplete'
    )),
  stripe_status text null,
  current_period_start timestamptz null,
  current_period_end timestamptz null,
  trial_end timestamptz null,
  past_due_since timestamptz null,
  cancel_at_period_end boolean not null default false,
  cancellation_requested_at timestamptz null,
  cancellation_effective_at timestamptz null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table if not exists public.subscription_invoices (
  id uuid primary key default gen_random_uuid(),
  stripe_invoice_id text not null unique,
  restaurant_id uuid not null references public.restaurants (id) on delete cascade,
  stripe_subscription_id text null,
  amount_due bigint not null default 0 check (amount_due >= 0),
  amount_paid bigint not null default 0 check (amount_paid >= 0),
  currency text not null default 'brl',
  status text not null check (status in (
    'draft', 'open', 'paid', 'past_due', 'void', 'uncollectible', 'unverified'
  )),
  billing_reason text null,
  due_at timestamptz null,
  paid_at timestamptz null,
  hosted_invoice_url text null,
  period_start timestamptz null,
  period_end timestamptz null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table if not exists public.subscription_changes (
  id uuid primary key default gen_random_uuid(),
  restaurant_id uuid not null references public.restaurants (id) on delete cascade,
  stripe_subscription_id text not null,
  change_type text not null check (change_type in ('plan_change', 'cancellation')),
  from_plan_code text null,
  to_plan_code text null,
  status text not null check (status in ('applied', 'scheduled', 'completed', 'failed')),
  requested_at timestamptz not null default now(),
  effective_at timestamptz null,
  created_at timestamptz not null default now()
);

create index if not exists restaurant_subscriptions_status_due_idx
  on public.restaurant_subscriptions (status, past_due_since);
create index if not exists subscription_invoices_restaurant_created_idx
  on public.subscription_invoices (restaurant_id, created_at desc);
create index if not exists subscription_changes_restaurant_created_idx
  on public.subscription_changes (restaurant_id, created_at desc);

alter table public.restaurant_subscriptions enable row level security;
alter table public.subscription_invoices enable row level security;
alter table public.subscription_changes enable row level security;

revoke all on table public.restaurant_subscriptions from anon;
revoke all on table public.restaurant_subscriptions from authenticated;
revoke all on table public.subscription_invoices from anon;
revoke all on table public.subscription_invoices from authenticated;
revoke all on table public.subscription_changes from anon;
revoke all on table public.subscription_changes from authenticated;

grant select, insert, update, delete on table public.restaurant_subscriptions to service_role;
grant select, insert, update, delete on table public.subscription_invoices to service_role;
grant select, insert, update, delete on table public.subscription_changes to service_role;

commit;

-- Verificação pós-aplicação: RLS habilitado, sem policies e grants somente
-- para service_role nas três tabelas de assinatura.
