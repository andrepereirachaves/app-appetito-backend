# Assinatura Appetito pelo Mercado Pago

Decisão de André (22/12/2026): a assinatura do restaurante é paga pelo
**Mercado Pago**, não pelo Stripe. O Pix dos **pedidos** do cardápio já
era Mercado Pago; agora a assinatura também. O código Stripe fica como
rota de reversão (`SUBSCRIPTION_PROVIDER=stripe`) e para o histórico;
nenhuma cobrança nova nasce no Stripe com o padrão atual.

## Desenho implementado

| Forma | Como funciona |
| --- | --- |
| Cartão / saldo | Assinatura recorrente do Mercado Pago: `POST /subscriptions/checkout` cria `POST /preapproval` com `status: pending` (sem plano associado), valor do catálogo do servidor, `external_reference` com restaurante+plano e devolve o `init_point` como `checkout_url`. O restaurante autoriza no checkout hospedado. |
| Pix | O checkout hospedado de Assinaturas no Brasil oferece cartão de crédito e saldo em conta; Pix Automático não é oferecido em Assinaturas (doc oficial de meios de pagamento por país). Pix da assinatura é **mensal avulso**: `payment_method: "pix"` gera cobrança Pix do Mercado Pago (QR/copia-e-cola/`ticket_url`), o webhook confirma, renova 30 dias (empilha se pagar adiantado) e registra a fatura. Sem débito automático, sem prometer isso. |
| Troca de plano | `PUT /preapproval/{id}` muda o valor recorrente; vale da **próxima cobrança**, sem rateio. O plano local só muda quando a fatura do novo valor é paga. |
| Cancelamento | `PUT /preapproval/{id}` com `status: cancelled` cancela já no Mercado Pago; o acesso local vai até o fim do período pago e o worker encerra. |
| Inadimplência | Fatura recusada (`subscription_authorized_payment` em `recycling`/rejeitada) ou Pix vencido → `past_due` com tolerância (`SUBSCRIPTION_GRACE_DAYS`, padrão 7) → `suspended` (402 em catálogo/pedido; login, status e checkout de reativação abertos). |
| Webhook | Mesmo `POST /webhook/mercadopago` do Pix de pedidos: x-signature conferida, evento deduplicado em `external_events`, recurso **relido na API** (`GET /preapproval/{id}`, `GET /authorized_payments/{id}`, `GET /v1/payments/{id}`) e valor/moeda conferidos contra o plano antes de ativar. Autorizar a assinatura sem pagar não ativa (exceto período de teste). |

### Por que sem plano associado

Com `preapproval_plan_id`, a API exige `card_token_id` — tokenização do
cartão no painel (MercadoPago.js + chave pública) — e não há checkout
hospedado vinculado ao restaurante; o link do plano é genérico e o
vínculo dependeria do e-mail do pagador. Os três planos criados na
conta (Essencial R$ 59, Atendimento IA R$ 119, Completo R$ 179) entram
como **conferência**: se o `mercado_pago_plan_id` estiver no catálogo,
o núcleo valida valor/moeda/frequência do plano da conta antes do
checkout. Usar os planos como vínculo é uma etapa futura do painel
(formulário de cartão), não um pré-requisito para cobrar.

## Configuração (ambiente do núcleo, nunca no repositório)

- `SUBSCRIPTION_PROVIDER` — vazio = `mercado_pago`; `stripe` reverte.
- `MERCADO_PAGO_ACCESS_TOKEN` — mesma credencial do Pix de pedidos
  (conta recebedora é a dona da credencial).
- `MERCADO_PAGO_WEBHOOK_SECRET` — secret x-signature já usado.
- `MERCADO_PAGO_SUBSCRIPTION_PLANS_JSON` — mapa código →
  `{name, amount_cents, currency: "brl", mercado_pago_plan_id?}`
  (Essencial 5900, Atendimento IA 11900, Completo 17900). Sem ele,
  nomes/valores vêm de `STRIPE_SUBSCRIPTION_PLANS_JSON`.
- `SUBSCRIPTION_TRIAL_DAYS` (14), `SUBSCRIPTION_GRACE_DAYS` (7),
  `SUBSCRIPTION_PIX_PERIOD_DAYS` (30),
  `SUBSCRIPTION_PIX_EXPIRATION_SECONDS` (86400).
- `APP_DOMAIN` — retorno do checkout hospedado.
- `PIX_WEBHOOK_URL` / `MERCADO_PAGO_SUBSCRIPTION_WEBHOOK_URL` — URL
  pública do núcleo para notificações.

Sem token/catálogo, os endpoints falham fechados (503) e nenhuma
cobrança é criada. Testes são todos mockados.

## Ordem de implantação (só André aprova/executa o externo)

1. **Migration** `20261222190000_subscription_provider_mercado_pago.sql`
   (colunas `provider_*`, backfill Stripe, ids Stripe anuláveis).
   Aplicar **antes** de configurar token/catálogo: sem ela o webhook
   de assinatura responde erro e o Mercado Pago reentrega.
2. **Conta ativada para cobrar** no Mercado Pago (empresa, identidade,
   banco) — sem isso a API recusa criar assinatura.
3. **Webhook da aplicação** apontando para
   `https://<dominio-do-nucleo>/webhook/mercadopago` com os tópicos
   `subscription_preapproval`, `subscription_authorized_payment` e
   `payment`, na mesma aplicação dona da credencial.
4. **Catálogo no ambiente** com os três planos e, se quiser a
   conferência, os `mercado_pago_plan_id` dos planos criados.
5. **Testar com credencial de teste / valor pequeno** antes de cobrar
   restaurante de verdade: checkout, autorização, primeira fatura,
   Pix avulso, troca de plano, cancelamento e webhook repetido.

## O que sai depois (não neste passo)

- Painel: textos "Stripe" → "Mercado Pago", opção Pix no checkout de
  planos, chave de fatura genérica (`invoice_id` já vai na resposta).
- Remover código/colunas Stripe e `stripe` do `requirements.txt` só
  depois de um ciclo real pago no Mercado Pago e sem assinatura
  Stripe vigente; `POST /payments/create` de pedido ainda aceita
  Stripe e é decisão separada.
