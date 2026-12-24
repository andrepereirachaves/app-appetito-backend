# Assinatura Appetito só no Stripe — cartão/boleto recorrente + Pix mensal

Decisão de André (22/12/2026): a assinatura do restaurante é paga **só pelo
Stripe**, com Pix habilitado também para a assinatura. O Pix dos **pedidos**
do cardápio continua no Mercado Pago; são coisas diferentes.

## O limite real do Pix em conta brasileira

- A documentação geral do Stripe descreve assinatura com **Pix Automático**
  (mandato autorizado no app do banco, aviso de pré-débito de 3 dias,
  confirmação em até 7 dias): https://docs.stripe.com/billing/subscriptions/pix
  e https://docs.stripe.com/payments/pix
- Mas o suporte oficial para contas do Brasil diz que Pix é só para
  **pagamento único** — "Recurring payments not supported":
  https://support.stripe.com/questions/accepted-payment-methods-in-brazil
- Conta verificada em 22/12/2026 (somente leitura): brasileira (BR/BRL),
  ainda **não ativada para cobrar** (`charges_enabled`/`payouts_enabled`
  falsos, verificação pendente) e sem nenhum produto/preço em live.

## Desenho implementado (honesto, sem prometer débito automático no Pix)

| Forma | Como funciona |
| --- | --- |
| Cartão / boleto | Assinatura recorrente automática do Stripe Billing (`POST /subscriptions/checkout`, `payment_method: "card"` ou `"boleto"`). |
| Pix | Cobrança **mensal avulsa**: `POST /subscriptions/checkout` com `payment_method: "pix"` gera Checkout Pix de pagamento único do valor do plano. O restaurante paga o QR todo mês; o webhook confirma, renova 30 dias (empilha se pagar adiantado) e registra a fatura. Link do Checkout expira em até 24h — vencido, gerar outro. |
| Inadimplência | Fatura recorrente que falha ou Pix vencido → `past_due` com tolerância (`STRIPE_SUBSCRIPTION_GRACE_DAYS`, padrão 7) → `suspended`. Suspenso (ou inadimplente além da tolerância) recebe **402** em catálogo e criação de pedido e não salva aparência; login, status e checkout de reativação continuam abertos para pagar e voltar. |
| Webhook | Idempotente via `external_events` (evento repetido = `duplicate`). Valor/moeda conferidos contra o plano configurado; divergência nunca ativa. Pix não pago não ativa; `async_payment_succeeded` confirma depois. |
| Futuro | Se o Pix Automático abrir para a conta, ligar `STRIPE_PIX_AUTOMATICO_ENABLED=true` e incluir `pix` em `STRIPE_SUBSCRIPTION_PAYMENT_METHODS`: o checkout recorrente passa a oferecer Pix com `mandate_options` mensais e `mandate.updated` (revogação) marca inadimplência com tolerância. |

## Configuração (ambiente do núcleo, nunca no repositório)

- `STRIPE_SECRET_KEY` — chave secreta nova/rotacionada (entrada segura).
- `STRIPE_WEBHOOK_SECRET` — secret do endpoint de webhook.
- `STRIPE_SUBSCRIPTION_PLANS_JSON` — mapa código → `{name, amount_cents,
  currency: "brl", stripe_price_id}` com Price **recorrente mensal** de cada
  plano (ex.: Essencial 7700, Atendimento IA 15700, Completo 25700 —
  preços vigentes desde 24/12/2026; esta rota Stripe é só reversão,
  a assinatura vigente é pelo Mercado Pago).
- `STRIPE_SUBSCRIPTION_PAYMENT_METHODS` — padrão `card,boleto`.
- `STRIPE_SUBSCRIPTION_TRIAL_DAYS` (padrão 14), `STRIPE_SUBSCRIPTION_GRACE_DAYS`
  (padrão 7), `STRIPE_PIX_PERIOD_DAYS` (padrão 30).
- `APP_DOMAIN` — domínio público do painel (URLs de retorno do Checkout).

Sem essas variáveis, os endpoints de assinatura falham fechados (503) e
nenhuma cobrança é criada. Testes são todos mockados.

## O que o André precisa criar/fazer no Stripe (só ele)

1. **Ativar a conta**: concluir verificação no Dashboard (dados da empresa,
   identidade, conta bancária) até `charges_enabled` virar verdadeiro.
2. **Habilitar formas de pagamento** em Configurações → Formas de pagamento:
   cartão, boleto e **Pix**.
3. **Criar produtos e preços recorrentes mensais em BRL** dos planos
   (Essencial, Atendimento IA, Completo) e passar os `price_...` para o
   ambiente do núcleo (`STRIPE_SUBSCRIPTION_PLANS_JSON`) pela entrada segura.
   O Pix mensal avulso não precisa de Price próprio: usa o valor do plano.
4. **Criar o webhook** apontando para `https://<dominio-do-nucleo>/webhook/stripe`
   com os eventos: `checkout.session.completed`,
   `checkout.session.async_payment_succeeded`,
   `checkout.session.async_payment_failed`, `customer.subscription.created`,
   `customer.subscription.updated`, `customer.subscription.deleted`,
   `invoice.created`, `invoice.finalized`, `invoice.paid`,
   `invoice.payment_failed`, `invoice.payment_action_required`,
   `invoice.voided`, `invoice.marked_uncollectible` (e `mandate.updated`
   se um dia ligar o Pix Automático). Guardar o `whsec_...` no ambiente.
5. **Testar em modo teste primeiro** (chaves `sk_test_...`, Pix de sandbox
   com CPF `000.000.000-00` e "Simulate scan") antes de qualquer cobrança real.

## Hospedagem (Cloudflare gratuito, limite honesto)

O núcleo completo não cabe no plano gratuito de Workers (10 ms de CPU por
requisição): o subconjunto publicado responde 503 fora das rotas dele.
Assinatura/webhook/pedidos completos precisam do núcleo rodando de verdade
(ex.: Cloudflare Tunnel a partir da máquina do André, enquanto for gratuito)
com URL pública HTTPS para o webhook do Stripe. Nada pago foi assinado.
