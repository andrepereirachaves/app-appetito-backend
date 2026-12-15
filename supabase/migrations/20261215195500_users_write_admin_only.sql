-- Appetito security fix 9: escrita em public.users so para admin do
-- restaurante. Achado (15/12/2026): a policy "Users update team" era ALL
-- para qualquer membro, sem trava de papel; garcom podia se promover a
-- admin, inserir ou apagar colegas do mesmo restaurante via Data API.
-- Novo desenho:
--   select: qualquer membro ve a equipe do proprio restaurante
--   insert/update/delete: so admin do mesmo restaurante
--   admin nao apaga a si mesmo nem muda o proprio papel (anti-lockout)
-- Backend com service_role nao muda.

begin;

create or replace function public.get_auth_role()
returns text
language sql
stable
security definer
set search_path = public
as $$
  select role from public.users where id = auth.uid()
$$;

revoke all on function public.get_auth_role() from public;
grant execute on function public.get_auth_role() to anon, authenticated, service_role;

drop policy if exists "Users update team" on public.users;
drop policy if exists "Users view team" on public.users;

create policy "Team can view team"
  on public.users
  for select
  to public
  using (restaurant_id = get_auth_restaurant_id());

create policy "Admin inserts team"
  on public.users
  for insert
  to public
  with check (
    restaurant_id = get_auth_restaurant_id()
    and get_auth_role() = 'admin'
  );

create policy "Admin updates team"
  on public.users
  for update
  to public
  using (
    restaurant_id = get_auth_restaurant_id()
    and get_auth_role() = 'admin'
  )
  with check (
    restaurant_id = get_auth_restaurant_id()
    and get_auth_role() = 'admin'
    and (id <> auth.uid() or role = 'admin')
  );

create policy "Admin deletes team"
  on public.users
  for delete
  to public
  using (
    restaurant_id = get_auth_restaurant_id()
    and get_auth_role() = 'admin'
    and id <> auth.uid()
  );

commit;

-- Verificacao apos aplicar:
-- 1) pg_policies de users: select de membro, escrita so admin, service_role.
-- 2) Teste transacional com rollback: membro comum nao se promove;
--    admin consegue editar membro.
