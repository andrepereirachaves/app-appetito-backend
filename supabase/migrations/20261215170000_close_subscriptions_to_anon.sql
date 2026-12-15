-- Appetito security fix 1: close public.subscriptions to anon.
-- Finding (15/12/2026): anon could read subscriptions with the publishable
-- key, including Stripe customer/subscription id columns.
-- Safe default: only service_role (backend, bypasses RLS) can read/write.
-- No authenticated select policy yet: tenant_users schema/roles must be
-- confirmed before granting owner/admin read, otherwise a guessed policy
-- could reopen cross-restaurant access.

begin;

alter table public.subscriptions enable row level security;

-- Remove every existing policy on subscriptions. A permissive policy left
-- behind would keep the table readable even after revoking grants in some
-- setups, so this migration starts from deny-by-default.
do $$
declare
  policy_record record;
begin
  for policy_record in
    select policyname
    from pg_policies
    where schemaname = 'public'
      and tablename = 'subscriptions'
  loop
    execute format(
      'drop policy if exists %I on public.subscriptions',
      policy_record.policyname
    );
  end loop;
end $$;

revoke all on table public.subscriptions from anon;
revoke all on table public.subscriptions from authenticated;

grant select, insert, update, delete on table public.subscriptions to service_role;

commit;

-- Verification after applying (run separately):
-- 1) As anon with the publishable key:
--    GET /rest/v1/subscriptions?select=*&limit=1
--    Expected: 401/403 or an empty list, never a row with Stripe ids.
-- 2) Backend with service_role continues to read/write subscriptions.
-- 3) TODO: add an authenticated select policy only after confirming
--    tenant_users columns and roles, scoped to the user's restaurant.
