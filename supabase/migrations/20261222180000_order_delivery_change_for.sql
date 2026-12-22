-- Produção funcional (22/12/2026): endereço de entrega e troco do
-- pedido do cardápio. O núcleo já grava delivery_* e change_for;
-- enquanto esta migration não for aplicada, o troco segue nas notas
-- do pedido (fallback estreito no código) e nada quebra.
-- NÃO aplicar sem aprovação separada do André.

begin;

alter table public.orders
  add column if not exists delivery_address text null,
  add column if not exists delivery_number text null,
  add column if not exists delivery_complement text null,
  add column if not exists delivery_neighborhood text null,
  add column if not exists delivery_city text null,
  add column if not exists delivery_state text null,
  add column if not exists delivery_zipcode text null,
  add column if not exists change_for numeric(12, 2) null
    check (change_for is null or change_for >= 0);

commit;
