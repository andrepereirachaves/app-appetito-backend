-- Appetito security fix 6 (passo A): fecha as 10 tabelas com policy
-- app.tenant_id quebrada para anon e authenticated.
-- Achado (15/12/2026): order_events, cashback, financial_transactions,
-- purchases, payments, fiscal_documents, ai_decisions, audio_transcriptions,
-- chatbot_messages e audit_logs tinham uma policy ALL para public usando
-- current_setting('app.tenant_id') sem missing_ok (erro 42704 via Data API)
-- e grants completos para anon/authenticated. O modelo tenant nao esta em
-- uso (tenant_users e roles vazias); o modelo vivo e restaurants +
-- users.restaurant_id. Nada no backend/frontend usa essas tabelas via
-- Data API hoje; o backend acessa com service_role, que ignora RLS.
-- Padrao seguro, igual ao de subscriptions: so service_role le/escreve.
-- Reabrir tabela por tabela depois, com policy de membership testada,
-- apos decidir tenants x restaurants e popular membership/papeis (passo B).

begin;

do $$
declare
  target_table text;
  policy_record record;
begin
  foreach target_table in array array[
    'order_events',
    'cashback',
    'financial_transactions',
    'purchases',
    'payments',
    'fiscal_documents',
    'ai_decisions',
    'audio_transcriptions',
    'chatbot_messages',
    'audit_logs'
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
--    nas 10 tabelas. Esperado: 401 permission denied, nunca 400/42704 nem linha.
-- 2) pg_policies sem policy nas 10 tabelas; relacl so postgres e service_role.
-- 3) Backend com service_role continua lendo/escrevendo.
