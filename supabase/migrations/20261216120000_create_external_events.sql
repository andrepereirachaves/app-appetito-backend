-- Appetito OC-03: base unica de eventos externos recebidos.
-- Criada para Pix, Mercado Pago, Stripe, fiscal, iFood, WhatsApp, Meta e
-- Telegram. O nucleo (service_role) e o unico que le/escreve; frontends
-- nunca acessam o Supabase. A idempotencia e garantida no banco pelo indice
-- unico (provedor, identificador_externo). A tabela legada webhook_events
-- nao e usada por esta camada.
-- Migration escrita para revisao; NAO aplicar sem aprovacao do Andre/Muse.

begin;

create table if not exists public.external_events (
  id uuid primary key default gen_random_uuid(),
  provedor text not null
    check (provedor in (
      'pix',
      'mercado_pago',
      'stripe',
      'fiscal',
      'ifood',
      'whatsapp',
      'meta',
      'telegram',
      'ubereats'
    )),
  tipo_evento text not null default '',
  identificador_externo text not null,
  restaurant_id uuid null references public.restaurants (id) on delete set null,
  payload jsonb not null default '{}'::jsonb,
  status text not null default 'recebido'
    check (status in ('recebido', 'processado', 'erro', 'ignorado')),
  mensagem_erro text null,
  tentativas integer not null default 0 check (tentativas >= 0),
  recebido_em timestamptz not null default now(),
  processado_em timestamptz null,
  criado_em timestamptz not null default now(),
  atualizado_em timestamptz not null default now()
);

create unique index if not exists external_events_provedor_external_unique
  on public.external_events (provedor, identificador_externo);

create index if not exists external_events_provedor_status_recebido_idx
  on public.external_events (provedor, status, recebido_em desc);

create index if not exists external_events_provedor_recebido_idx
  on public.external_events (provedor, recebido_em desc);

create index if not exists external_events_status_recebido_idx
  on public.external_events (status, recebido_em desc);

create index if not exists external_events_restaurant_recebido_idx
  on public.external_events (restaurant_id, recebido_em desc);

alter table public.external_events enable row level security;

-- Remove qualquer policy existente: acesso somente pelo nucleo (service_role).
do $$
declare
  policy_record record;
begin
  for policy_record in
    select policyname
    from pg_policies
    where schemaname = 'public'
      and tablename = 'external_events'
  loop
    execute format(
      'drop policy if exists %I on public.external_events',
      policy_record.policyname
    );
  end loop;
end $$;

revoke all on table public.external_events from anon;
revoke all on table public.external_events from authenticated;

grant select, insert, update, delete on table public.external_events to service_role;

commit;

-- Verificacao apos aplicar (rodar separado):
-- 1) Como anon com a chave publishable:
--    GET /rest/v1/external_events?select=*&limit=1
--    Esperado: 401/403 permission denied.
-- 2) pg_policies sem policy em external_events; relacl so postgres e
--    service_role.
-- 3) Com service_role, inserir dois eventos com o mesmo
--    (provedor, identificador_externo): o segundo deve falhar com unique
--    violation (idempotencia garantida no banco).
