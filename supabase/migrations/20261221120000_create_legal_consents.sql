-- OC-16/OC-19: registro definitivo de consentimento de termos/privacidade.
-- Migration escrita para revisão; NÃO aplicada. Aplicar somente com
-- aprovação separada do André/Muse e verificar RLS/grants depois.

begin;

create table if not exists public.legal_consents (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null,
  restaurant_id uuid null references public.restaurants (id) on delete set null,
  document_type text not null check (document_type in ('terms', 'privacy')),
  document_version text not null check (char_length(document_version) between 1 and 32),
  source text not null default 'panel'
    check (source in ('register', 'onboarding', 'panel')),
  accepted_at timestamptz not null default now(),
  created_at timestamptz not null default now(),
  unique (user_id, document_type, document_version)
);

create index if not exists legal_consents_restaurant_idx
  on public.legal_consents (restaurant_id, document_type, accepted_at desc);

alter table public.legal_consents enable row level security;

revoke all on table public.legal_consents from anon;
revoke all on table public.legal_consents from authenticated;
grant select, insert, update, delete on table public.legal_consents to service_role;

commit;

-- Verificação pós-aplicação: RLS habilitado, sem policies, grants somente
-- para service_role; anon/authenticated sem acesso.
