-- Appetito: leitura publica do cardapio via views de colunas seguras.
-- Aprovado por Andre em 15/12/2026. RLS e por linha, nao por coluna:
-- policy publica na base exporia restaurants.document e config_json
-- (delivery_fee, min_order_value e config de WhatsApp). As views abaixo
-- sao security definer de proposito, filtram ativo/nao apagado e projetam
-- so coluna segura. Visitante le as views; anon perde todo acesso a base.

begin;

create or replace view public.public_restaurants as
select
  id,
  name,
  slug,
  phone,
  case
    when config_json->>'delivery_fee' ~ '^[0-9]+(\.[0-9]+)?$'
    then (config_json->>'delivery_fee')::numeric
  end as delivery_fee,
  case
    when config_json->>'min_order_value' ~ '^[0-9]+(\.[0-9]+)?$'
    then (config_json->>'min_order_value')::numeric
  end as min_order_value
from public.restaurants
where active = true and deleted_at is null;

create or replace view public.public_categories as
select c.id, c.restaurant_id, c.name, c.description, c."order", c.parent_id
from public.categories c
join public.restaurants r on r.id = c.restaurant_id
where c.deleted_at is null and r.active = true and r.deleted_at is null;

create or replace view public.public_products as
select
  p.id, p.restaurant_id, p.category_id, p.name, p.description, p.price,
  p.promotional_price, p.image_url, p."order", p.product_type
from public.products p
join public.restaurants r on r.id = p.restaurant_id
where p.active = true and p.deleted_at is null
  and r.active = true and r.deleted_at is null;

create or replace view public.public_product_option_groups as
select g.id, g.product_id, g.name, g.min_selections, g.max_selections
from public.product_option_groups g
join public.public_products p on p.id = g.product_id
where g.deleted_at is null;

create or replace view public.public_product_options as
select o.id, o.group_id, o.name, o.price_addition
from public.product_options o
join public.public_product_option_groups g on g.id = o.group_id
where o.deleted_at is null;

create or replace view public.public_menu_item_sizes as
select s.id, s.product_id, s.size_name, s.price, s.max_flavors
from public.menu_item_sizes s
join public.public_products p on p.id = s.product_id
where s.deleted_at is null;

create or replace view public.public_product_availability as
select a.id, a.product_id, a.day_of_week, a.start_time, a.end_time
from public.product_availability a
join public.public_products p on p.id = a.product_id
where a.deleted_at is null;

grant select on
  public.public_restaurants,
  public.public_categories,
  public.public_products,
  public.public_product_option_groups,
  public.public_product_options,
  public.public_menu_item_sizes,
  public.public_product_availability
to anon, authenticated;

-- Visitante nao acessa tabela base nenhuma; pedido nasce pelo backend.
do $$
declare
  target_table text;
begin
  for target_table in
    select c.relname
    from pg_class c
    join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = 'public' and c.relkind = 'r'
  loop
    execute format('revoke all on table public.%I from anon', target_table);
  end loop;
end $$;

-- Tabela nova nao nasce aberta para anon; quem precisar concede explicito.
alter default privileges in schema public revoke all on tables from anon;

commit;

-- Verificacao apos aplicar:
-- 1) Anon le public_restaurants/public_products do teste-burger.
-- 2) Anon recebe 401 em restaurants/products base.
-- 3) Nenhuma view expoe document nem config_json.
