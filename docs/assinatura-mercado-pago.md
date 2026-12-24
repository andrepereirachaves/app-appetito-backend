# Assinatura Appetito pelo Mercado Pago

Decisão de André (22/12/2026): a assinatura do restaurante é paga pelo
**Mercado Pago**, não pelo Stripe. O Pix dos **pedidos** do cardápio já
era Mercado Pago; agora a assinatura também. O código Stripe fica como
rota de reversão (`SUBSCRIPTION_PROVIDER=stripe`) e para o histórico;
nenhuma cobrança nova nasce no Stripe com o padrão atual.

Preços vigentes (decisão de André em 24/12/2026): **Essencial
R$ 77,00/mês** (250 pedidos/mês no texto do plano), **Atendimento IA
R$ 157,00/mês** e **Completo R$ 257,00/mês**, sem comissão por pedido.
Os três planos novos foram criados e estão ativos na conta do Mercado
Pago (ids no catálogo abaixo); ninguém foi cobrado. Os planos antigos
de R$ 59/R$ 119/R$ 179 continuam ativos na conta, sem assinantes
conhecidos, e não devem ser usados em checkout novo. Não há
enforcement de limite de pedidos por plano no núcleo: os 250 pedidos
do Essencial são texto/configuração comercial, sem contador nem
bloqueio no código.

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
conta (Essencial R$ 77, Atendimento IA R$ 157, Completo R$ 257) entram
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
  (Essencial 7700, Atendimento IA 15700, Completo 25700). Sem ele,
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
   Aplicada e conferida no banco vivo em 22/12/2026. Sem ela o webhook
   de assinatura responderia erro e o Mercado Pago reentregaria.
2. **Conta ativada para cobrar** no Mercado Pago (empresa, identidade,
   banco, endereço). Em 23/12/2026 a conta vendia, mas reportava
   `address_pending` no faturamento: o titular resolve no painel antes
   do teste real; isso não bloqueou a criação dos planos.
3. **Núcleo completo público em HTTPS** (a rota não existe no
   subconjunto gratuito publicado, que responde 503 nela). No gratuito:
   Cloudflare Tunnel da máquina do André apontando para o núcleo local.
   Antes de configurar o painel, conferir
   `GET https://<url-publica>/health` = 200 com
   `mercado_pago_subscription_configured` e
   `mercado_pago_plan_catalog_configured` em `true` (são só booleanos,
   nenhum valor vaza); `mercado_pago_webhook_configured` só vira `true`
   depois do passo 5, porque a assinatura secreta nasce ao salvar o
   webhook no painel. Se algum dos dois primeiros vier `false`, a
   variável correspondente não chegou ao processo: resolver antes.
4. **Ambiente do núcleo** (só nomes; valores só no cofre/ambiente,
   nunca no repositório nem no chat):
   `SUBSCRIPTION_PROVIDER` (vazio), `MERCADO_PAGO_ACCESS_TOKEN`,
   `MERCADO_PAGO_WEBHOOK_SECRET` (gerado no passo 5),
   `MERCADO_PAGO_SUBSCRIPTION_PLANS_JSON` (catálogo abaixo),
   `APP_DOMAIN` (painel público, retorno do checkout),
   `PIX_WEBHOOK_URL` e `MERCADO_PAGO_SUBSCRIPTION_WEBHOOK_URL` (ambas
   `https://<url-publica>/webhook/mercadopago`), além das variáveis do
   núcleo já existentes (`SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`,
   `SUPABASE_ANON_KEY` etc.). Catálogo, com os
   `mercado_pago_plan_id` dos três planos já criados na conta
   (conferência de valor/moeda/frequência, não vínculo):

   ```json
   {"essencial":{"name":"Essencial","amount_cents":7700,"currency":"brl","mercado_pago_plan_id":"b55177066e76458a8cc25f022ebebc3d"},"atendimento-ia":{"name":"Atendimento IA","amount_cents":15700,"currency":"brl","mercado_pago_plan_id":"959fee71e10341178fa6c6a61a5bf140"},"completo":{"name":"Completo","amount_cents":25700,"currency":"brl","mercado_pago_plan_id":"5dacf0cd5a2c4554a53bf8fb3ba93f0c"}}
   ```

5. **Webhook no painel do Mercado Pago**, na mesma aplicação dona da
   credencial de produção (`saas_appetito_grid`): Suas integrações →
   aplicação → **Webhooks > Configurar notificações** → URL de produção
   `https://<url-publica>/webhook/mercadopago` → marcar os eventos
   **Pagamentos** (`payment`) e **Planos e assinaturas**
   (`subscription_preapproval` e `subscription_authorized_payment`) →
   **Salvar**, o que gera a assinatura secreta → revelar a assinatura e
   guardar como `MERCADO_PAGO_WEBHOOK_SECRET` no ambiente do núcleo
   (entrada segura) → reiniciar o núcleo → reconferir o `/health` do
   passo 3. Não usar a URL do Worker gratuito: ela responde 503 e só
   geraria reentregas falhando. A validação é o x-signature oficial
   (HMAC-SHA256 do manifest `id:<data.id>;request-id:<x-request-id>;ts:<ts>;`,
   `data.id` da query em minúsculas, parte ausente fora do manifest) e
   falha fechada sem o secret.
6. **Teste pequeno, sem cobrar restaurante real**, nesta ordem:
   (a) simulação de notificação pelo painel e conferência em
   `GET /internal/integrations/health` (provedor `mercado_pago`);
   (b) restaurante de teste próprio, checkout do Essencial com o
   próprio cartão/conta e cancelamento em seguida, conferindo
   autorização, primeira fatura e webhook repetido (duplicado não
   duplica efeito); (c) Pix avulso do mesmo restaurante de teste,
   conferindo QR, confirmação por webhook e renovação de 30 dias;
   (d) troca de plano e cancelamento. Só depois cobrar restaurante de
   verdade. Plano criado na conta não cobra ninguém; assinatura só
   nasce quando um pagador autoriza.

## O que sai depois (não neste passo)

- Painel: textos "Stripe" → "Mercado Pago", opção Pix no checkout de
  planos, chave de fatura genérica (`invoice_id` já vai na resposta).
- Remover código/colunas Stripe e `stripe` do `requirements.txt` só
  depois de um ciclo real pago no Mercado Pago e sem assinatura
  Stripe vigente; `POST /payments/create` de pedido ainda aceita
  Stripe e é decisão separada.
