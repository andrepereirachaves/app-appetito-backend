-- Appetito security fix 7 (passo B): fecha as tabelas congeladas do modelo
-- tenant apos a decisao de 15/12/2026 de que restaurants e a fonte oficial.
-- tenants, tenant_users, roles, menu_items, menu_categories, stock e
-- stock_items sao residuo do modelo abandonado: nada no backend/frontend
-- usa essas tabelas, mas anon e authenticated ainda tinham grants completos.
-- Padrao seguro, igual ao de subscriptions e das 10 tabelas do passo A:
-- so service_role le/escreve. As tabelas nao sao apagadas; arquivar/remover
-- depois, com confirmacao. Config que so existe em tenants (whatsapp_config,
-- settings_ia, onboarding) migra para restaurants quando a feature entrar.

begin;

do $$
declare
  target_table text;
  policy_record record;
begin
  foreach target_table in array array[
    'tenants',
    'tenant_users',
    'roles',
    'menu_items',
    'menu_categories',
    'stock',
    'stock_items'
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
--    nas 7 tabelas. Esperado: 401 permission denied.
-- 2) pg_policies sem policy nas 7 tabelas; relacl so postgres e service_role.
