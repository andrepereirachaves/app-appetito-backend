-- Appetito security fix 8: fecha fiscal_items, kitchen_orders,
-- menu_item_options e webhook_events para anon e authenticated.
-- Achado (15/12/2026, diagnostico Auth/operacionais): as 4 tabelas tinham
-- RLS ligado e 0 policies, mas grants completos para anon/authenticated.
-- RLS nega tudo hoje; o grant completo e armadilha para a proxima policy.
-- webhook_events e so backend (idempotencia de webhook via service_role).
-- Padrao seguro, igual as 17 tabelas ja fechadas: so service_role le/escreve.
-- Reabrir kitchen_orders/menu_item_options com policy de membership quando
-- KDS/opcoes entrarem via Data API.

begin;

do $$
declare
  target_table text;
  policy_record record;
begin
  foreach target_table in array array[
    'fiscal_items',
    'kitchen_orders',
    'menu_item_options',
    'webhook_events'
  ]
  loop
    execute format(
      'alter table public.%I enable row level security',
      target_table
    );

    for policy_record in
      select policyname
      from pg_policies
      where schemaname = 'public'
        and tablename = target_table
    loop
      execute format(
        'drop policy if exists %I on public.%I',
        policy_record.policyname,
        target_table
      );
    end loop;

    execute format(
      'revoke all on table public.%I from anon',
      target_table
    );
    execute format(
      'revoke all on table public.%I from authenticated',
      target_table
    );
    execute format(
      'grant select, insert, update, delete on table public.%I to service_role',
      target_table
    );
  end loop;
end $$;

commit;

-- Verificacao apos aplicar (rodar separado):
-- 1) Como anon com a chave publishable, GET /rest/v1/<tabela>?select=*&limit=0
--    nas 4 tabelas. Esperado: 401 permission denied.
-- 2) relacl so postgres e service_role nas 4 tabelas.
