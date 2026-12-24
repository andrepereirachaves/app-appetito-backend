# CardapioDigital

Microserviço responsável pela integração de **WhatsApp** e **pagamentos** do sistema Appetito.

Quando um cliente envia qualquer mensagem no WhatsApp de um restaurante, este serviço identifica automaticamente o restaurante e responde com o link do cardápio digital. Também é responsável por gerar sessões de pagamento via **Stripe** e **Mercado Pago**, além de processar os webhooks de confirmação de pagamento.

---

## Índice

- [Visão Geral](#visão-geral)
- [Arquitetura](#arquitetura)
- [Pré-requisitos](#pré-requisitos)
- [Variáveis de Ambiente](#variáveis-de-ambiente)
- [Instalação e Execução](#instalação-e-execução)
  - [Desenvolvimento local (sem Docker)](#desenvolvimento-local-sem-docker)
  - [Com Docker Compose](#com-docker-compose)
- [Endpoints da API](#endpoints-da-api)
  - [Health Check](#health-check)
  - [Monitoramento (OC-18)](#monitoramento-oc-18)
  - [WhatsApp Webhook](#whatsapp-webhook)
  - [Criar Pagamento](#criar-pagamento)
  - [Pix via Mercado Pago](#pix-via-mercado-pago)
  - [Webhook Stripe](#webhook-stripe)
  - [Webhook Mercado Pago](#webhook-mercado-pago)
- [Fluxo de Funcionamento](#fluxo-de-funcionamento)
  - [Fluxo WhatsApp](#fluxo-whatsapp)
  - [Fluxo de Pagamento](#fluxo-de-pagamento)
- [Provedores de Pagamento](#provedores-de-pagamento)
  - [Stripe](#stripe)
  - [Mercado Pago](#mercado-pago)
- [Integração WhatsApp (Z-API)](#integração-whatsapp-z-api)
- [Estrutura do Projeto](#estrutura-do-projeto)
- [Dependências](#dependências)

---

## Visão Geral

| Atributo         | Valor                          |
|------------------|-------------------------------|
| Porta padrão     | `8003`                        |
| Framework        | FastAPI + Uvicorn             |
| Banco de dados   | Supabase (via Service Role Key)|
| WhatsApp         | Z-API / Evolution API         |
| Pagamentos       | Stripe e Mercado Pago         |
| Python           | 3.11+                         |

---

## Arquitetura

```
┌─────────────────────────────────────────────────────────────┐
│                       CardapioDigital                       │
│                         (porta 8003)                        │
│                                                             │
│  ┌──────────┐   ┌──────────────┐   ┌─────────────────────┐ │
│  │ router.py│   │ payments.py  │   │    whatsapp.py      │ │
│  │          │──▶│              │   │                     │ │
│  │ Endpoints│   │ Stripe       │   │ Envia link do       │ │
│  │ REST     │   │ Mercado Pago │   │ cardápio via Z-API  │ │
│  └──────────┘   └──────────────┘   └─────────────────────┘ │
│        │                                      │             │
│        ▼                                      ▼             │
│  ┌──────────┐                        ┌────────────────────┐ │
│  │database.py│                       │    Z-API           │ │
│  │ Supabase  │                       │  (WhatsApp API)    │ │
│  │ Admin SDK │                       └────────────────────┘ │
│  └──────────┘                                               │
└─────────────────────────────────────────────────────────────┘
```

O serviço é acessado pelo frontend Next.js através do proxy reverso configurado em `/api/proxy/services/cardapiodigital`.

---

## Pré-requisitos

- Python 3.11 ou superior
- Uma conta no [Supabase](https://supabase.com) com o projeto Appetito configurado
- Uma instância no [Z-API](https://z-api.io) para envio de mensagens WhatsApp
- Conta no [Stripe](https://stripe.com) e/ou [Mercado Pago](https://mercadopago.com.br) para pagamentos

---

## Variáveis de Ambiente

Copie o arquivo de exemplo e preencha com suas credenciais reais:

```bash
cp .env.example .env
```

| Variável                      | Obrigatório | Descrição                                                                 |
|-------------------------------|:-----------:|---------------------------------------------------------------------------|
| `SUPABASE_URL`                | ✅           | URL do projeto Supabase (ex: `https://xxxx.supabase.co`)                 |
| `SUPABASE_SERVICE_ROLE_KEY`   | ✅           | Chave de service role do Supabase (acesso admin, **nunca exponha no frontend**) |
| `WHATSAPP_API_URL`            | ✅           | URL base da Z-API (ex: `https://api.z-api.io`)                           |
| `WHATSAPP_INSTANCE_ID`        | ✅           | ID da instância Z-API do restaurante                                     |
| `WHATSAPP_INSTANCE_TOKEN`     | ✅           | Token da instância Z-API                                                 |
| `STRIPE_SECRET_KEY`           | ⚠️          | Chave secreta do Stripe (obrigatório se usar Stripe)                     |
| `STRIPE_WEBHOOK_SECRET`       | ⚠️          | Secret para verificar webhooks do Stripe (`whsec_...`)                   |
| `STRIPE_SUBSCRIPTION_PLANS_JSON` | ⚠️        | Catálogo JSON de planos SaaS e Stripe Price IDs recorrentes              |
| `STRIPE_SUBSCRIPTION_TRIAL_DAYS` | ❌        | Dias de teste das novas assinaturas (padrão: 14)                         |
| `STRIPE_SUBSCRIPTION_GRACE_DAYS` | ❌        | Tolerância de inadimplência antes da suspensão (padrão: 7)              |
| `MERCADO_PAGO_ACCESS_TOKEN`   | ⚠️          | Access token do Mercado Pago (obrigatório se usar MP/Pix; teste ou produção conforme a credencial da conta, nunca no código) |
| `MERCADO_PAGO_WEBHOOK_SECRET` | ⚠️          | Secret para verificar webhooks do Mercado Pago (sem ele o webhook rejeita) |
| `PIX_PROVIDER`                | ❌           | Provedor da interface de pagamento Pix (vazio = `mercado_pago`; valor desconhecido falha fechado) |
| `PIX_CHARGE_EXPIRATION_SECONDS` | ❌         | Expiração da cobrança Pix em segundos (vazio = 900; faixa aceita: 60 a 86400) |
| `PIX_WEBHOOK_URL`             | ⚠️ (Pix)     | URL pública do backend usada como `notification_url` na cobrança Pix (ex.: `https://api.seu-dominio.com.br/webhook/mercadopago`), nunca fixa no código |
| `PORT`                        | ❌           | Porta do servidor (padrão: `8003`)                                       |
| `APP_ENV`                     | ❌           | `development` (padrão) ou `production`. Em `production`, origem `*` no CORS é ignorada |
| `LOG_LEVEL`                   | ❌           | Nível dos logs estruturados em JSON no stdout (`DEBUG`, `INFO` padrão, `WARNING`, `ERROR`, `CRITICAL`) |
| `APP_DOMAIN`                  | ❌           | Domínio público do frontend (padrão: `http://localhost:3000`)            |
| `ALLOWED_ORIGINS`             | ❌           | Origens permitidas no CORS, separadas por vírgula; em produção use a lista explícita de domínios (sem `*`) |
| `SUPABASE_ANON_KEY`           | ✅ (auth)    | Chave publishable usada só pelo núcleo para mediar o Supabase Auth; sem ela `/auth/*` falha fechado (503) |
| `PASSWORD_RESET_REDIRECT_URL` | ❌           | URL do painel que recebe o link de recuperação de senha                  |
| `WHATSAPP_WEBHOOK_SECRET`     | ✅ (webhook) | Segredo do webhook de WhatsApp; sem ele o webhook rejeita (401)          |
| `META_WEBHOOK_SECRET`         | ✅ (webhook) | Segredo `X-Hub-Signature-256` da Meta; sem ele o webhook rejeita         |
| `META_VERIFY_TOKEN`           | ✅ (webhook) | Token do handshake GET da Meta                                           |
| `TELEGRAM_WEBHOOK_SECRET`     | ✅ (webhook) | Segredo `X-Telegram-Bot-Api-Secret-Token`; sem ele o webhook rejeita      |
| `TELEGRAM_BOT_TOKEN`          | ❌           | Token do bot do Telegram                                                 |
| `UBEREATS_WEBHOOK_SECRET`     | ✅ (webhook) | Segredo do webhook Uber Eats; sem ele o webhook rejeita                  |
| `IFOOD_CLIENT_ID`             | ⚠️           | Client ID da aplicação centralizada iFood; usado somente pelo núcleo   |
| `IFOOD_CLIENT_SECRET`         | ⚠️           | Client Secret da aplicação iFood e chave de assinatura do webhook       |
| `IFOOD_POLLING_ENABLED`       | ❌           | Liga o polling de eventos iFood a cada 30 segundos (padrão: `false`)   |
| `ROBO_API_URL`                | ❌           | URL interna do robô de atendimento (padrão: `http://localhost:8002`)     |
| `ROBO_API_KEY`                | ❌           | Chave interna compartilhada com o robô (`X-Internal-Api-Key`)            |
| `INTEGRATIONS_HEALTH_API_KEY` | ❌           | Chave interna opcional de `GET /internal/integrations/health` (`X-Internal-Api-Key`); sem ela o endpoint só aceita JWT de admin do restaurante |
| `ABANDONED_CART_API_KEY`      | ❌           | Chave interna do endpoint de carrinho abandonado; sem ela falha fechado (503) |
| `ABANDONED_CART_RATE_LIMIT_*` | ❌           | Limites do lembrete de carrinho abandonado (janela, por telefone, por restaurante) |
| `ORDER_TRACKING_SECRET`       | ✅ (tracking) | Segredo HMAC do token de acompanhamento do pedido; sem ele o token é nulo e a leitura falha fechado (503) |
| `ORDER_TRACKING_TOKEN_TTL_SECONDS` | ❌      | Validade do token de acompanhamento em segundos (padrão: 604800)         |
| `MAX_BODY_SIZE_BYTES`         | ❌           | Tamanho máximo do corpo da requisição (padrão: 1048576)                  |
| `RATE_LIMIT_REQUESTS`         | ❌           | Requisições permitidas por IP na janela do rate limit (padrão: 600)      |
| `RATE_LIMIT_WINDOW_SECONDS`   | ❌           | Janela do rate limit em segundos (padrão: 60)                            |
| `RATE_LIMIT_SENSITIVE_REQUESTS` | ❌         | Limite por IP na janela para login/cadastro/reset, pedido, Pix e cupom (padrão: 60) |
| `TRUST_PROXY_HEADERS`         | ❌           | `true` só atrás de proxy confiável que sobrescreve `X-Forwarded-For`; padrão desligado (header forjável) |
| `MONITORING_ENABLED`          | ❌           | Liga/desliga o monitoramento mínimo (OC-18). Vazio = liga somente se houver canal de alerta configurado; `false` desliga; sem canal válido nada é coletado nem enviado |
| `MONITORING_INTERVAL_SECONDS` | ❌           | Intervalo do worker de monitoramento em segundos (padrão: 300; mínimo 10) |
| `MONITORING_CORE_HEALTH_URL`  | ❌           | URL pública opcional de `GET /health` do núcleo para verificação HTTP adicional (sem valor fixo no código) |
| `MONITORING_EVENT_STALE_MINUTES` | ❌        | Minutos em `recebido` para considerar evento externo preso (padrão: 15)  |
| `MONITORING_EVENT_ERROR_WINDOW_MINUTES` | ❌ | Janela em minutos para eventos externos em `erro` (padrão: 1440 = 24h) |
| `MONITORING_SUBSCRIPTION_EXPIRING_DAYS` | ❌ | Dias antes do fim do período para alertar assinatura vencendo (padrão: 3) |
| `MONITORING_PIX_EXPIRING_MINUTES` | ❌      | Minutos antes da expiração para alertar Pix pendente sem confirmação (padrão: 15) |
| `MONITORING_HTTP_TIMEOUT_SECONDS` | ❌      | Timeout de HTTP/SMTP do monitoramento em segundos (padrão: 10)           |
| `MONITORING_ALERT_WEBHOOK_URL` | ❌         | Canal webhook genérico que recebe `POST` JSON com o alerta consolidado; sem URL não há canal webhook |
| `MONITORING_ALERT_WEBHOOK_TOKEN` | ❌       | Opcional; enviado como `Authorization: Bearer <token>` no webhook de alerta |
| `MONITORING_ALERT_EMAIL_TO`   | ❌           | Canal e-mail: destinatários separados por vírgula                         |
| `MONITORING_SMTP_HOST`        | ❌           | Host SMTP do canal e-mail (obrigatório junto de `MONITORING_ALERT_EMAIL_TO` e `MONITORING_SMTP_FROM`) |
| `MONITORING_SMTP_PORT`        | ❌           | Porta SMTP (padrão: 587)                                                 |
| `MONITORING_SMTP_USERNAME`    | ❌           | Usuário SMTP, quando exigido pelo servidor                             |
| `MONITORING_SMTP_PASSWORD`    | ❌           | Senha SMTP obtida do ambiente/cofre; nunca no repositório               |
| `MONITORING_SMTP_FROM`        | ❌           | Remetente dos alertas por e-mail                                         |
| `MONITORING_SMTP_STARTTLS`    | ❌           | `true` (padrão) usa STARTTLS; `false` para relay local sem TLS          |

> ⚠️ Pelo menos um provedor de pagamento deve estar configurado.

---

## Instalação e Execução

### Desenvolvimento local (sem Docker)

```bash
# 1. Crie e ative um ambiente virtual
python -m venv venv
source venv/bin/activate       # Linux/macOS
venv\Scripts\activate          # Windows

# 2. Instale as dependências
pip install -r requirements.txt

# 3. Configure as variáveis de ambiente
cp .env.example .env
# Edite o .env com suas credenciais

# 4. Inicie o servidor com hot reload
uvicorn main:app --host 0.0.0.0 --port 8003 --reload
```

O serviço estará disponível em: `http://localhost:8003`

Documentação interativa (Swagger): `http://localhost:8003/docs`

### Com Docker Compose

```bash
# Configure o .env antes de subir
cp .env.example .env

# Subir o serviço
docker compose up --build

# Subir em background
docker compose up -d --build

# Ver logs
docker compose logs -f

# Parar
docker compose down
```

### Produção (Docker)

- O `Dockerfile` roda como usuário não-root (`app`), sem `--reload` e com `HEALTHCHECK` em `GET /health`.
- `docker compose up -d --build` usa o `CMD` da imagem (sem modo dev e sem volume com hot reload).
- `GET /health` é público, não exige autenticação e responde apenas `{"status":"ok","service":"cardapiodigital"}`.
- Defina `APP_ENV=production`, `ALLOWED_ORIGINS` com os domínios reais (sem `*`) e `LOG_LEVEL` conforme o ambiente.
- Os logs são JSON estruturado no stdout (`ts`, `level`, `logger`, `message`, `exception`), sem payloads nem segredos.
- Segredos entram somente por variáveis de ambiente (ou cofre do provedor); nunca no repositório.

---

## Endpoints da API

### Health Check

```http
GET /health
```

**Resposta:**
```json
{
  "status": "ok",
  "service": "cardapiodigital"
}
```

---

### Saúde das Integrações (interno)

```http
GET /internal/integrations/health
```

Protegido por autenticação de admin do restaurante (`Authorization: Bearer <jwt>`,
com membership em `users.restaurant_id` e `role = admin`) ou pela chave interna
`X-Internal-Api-Key` igual a `INTEGRATIONS_HEALTH_API_KEY`. Sem autenticação
retorna `401`; autenticado sem papel admin retorna `403`.

Retorna, por provedor (`pix`, `mercado_pago`, `stripe`, `fiscal`, `ifood`,
`whatsapp`, `meta`, `telegram`, `ubereats`), o último evento recebido, o último
erro e a contagem por status (`recebido`, `processado`, `erro`, `ignorado`) nas
últimas 24h. O payload bruto dos eventos nunca é exposto. Com JWT de admin, o
resumo é filtrado pelo restaurante do admin; com a chave interna, é global.
Eventos externos são registrados pelo núcleo em `public.external_events`
(migration `20261216120000_create_external_events.sql`, aplicada só após
aprovação). Se a tabela ainda não existir, o webhook continua processando e
registra o aviso em log estruturado.

---

### Monitoramento (OC-18)

Monitoramento mínimo do núcleo, rodando em worker de fundo no backend. Fica
**desligado sem configuração**: sem `MONITORING_ENABLED` (ou com ele `false`) e
sem um canal de alerta válido (`MONITORING_ALERT_WEBHOOK_URL` ou
`MONITORING_ALERT_EMAIL_TO` + SMTP), nada é coletado nem enviado. Nenhum
endereço, token ou chave fica fixo no código. Nesta sprint **não há fiscal**.

Cobertura do ciclo (`monitoring.py`):

- saúde do núcleo: consulta leve ao banco e, se `MONITORING_CORE_HEALTH_URL`
  estiver definida, `GET` esperando `200` com `{"status":"ok"}`;
- eventos externos em `erro` (janela configurável) ou presos em `recebido`
  (mais antigos que `MONITORING_EVENT_STALE_MINUTES`) para Mercado Pago,
  Stripe, iFood e Meta, lendo `public.external_events` sem expor payload bruto;
- assinaturas vencendo/vencidas (`trialing`/`active` com
  `current_period_end` ou `trial_end` dentro da janela) e inadimplentes
  (`past_due`/`suspended`) em `public.restaurant_subscriptions`;
- cobranças Pix pendentes/criando expirando sem confirmação em
  `public.payment_charges` (`expires_at` dentro de
  `MONITORING_PIX_EXPIRING_MINUTES`).

Os achados são consolidados em um único alerta JSON por ciclo e enviados por
webhook genérico e/ou e-mail (SMTP), sem segredos e sem payload de evento.
Falha de um canal não impede o outro e falha do worker não derruba a API. O
monitoramento somente lê tabelas existentes: **nenhuma migration nova** foi
escrita ou aplicada pela OC-18.

Documentação operacional (pt-BR):

- [Backup e restauração](docs/backup-e-restauracao.md)
- [Reversão do go-live](docs/reversao-go-live.md)

---

### WhatsApp Webhook

```http
POST /webhook/whatsapp
```

Recebe webhooks do WhatsApp via Z-API ou Evolution API. O serviço identifica automaticamente qual restaurante está vinculado ao número receptor e responde ao cliente com o link do cardápio digital.

**Formato Z-API:**
```json
{
  "phone": "5511999999999",
  "text": "Oi",
  "instancePhone": "5511888888888",
  "instanceId": "abc123"
}
```

**Formato Evolution API:**
```json
{
  "data": {
    "key": { "from": "5511999999999@s.whatsapp.net" },
    "message": { "conversation": "Olá" },
    "instance": { "phone": "5511888888888" }
  }
}
```

**Resposta de sucesso:**
```json
{
  "status": "sent",
  "to": "5511999999999",
  "restaurant": "Pizzaria do João"
}
```

**Resposta quando restaurante não encontrado:**
```json
{
  "status": "ignored",
  "reason": "restaurant not found"
}
```

---

### Criar Pagamento

```http
POST /payments/create
```

Cria uma sessão de pagamento via Stripe (Checkout Session) ou Mercado Pago (Preference).

> O valor cobrado é sempre o total já gravado no pedido, recalculado no servidor. O campo `amount_cents` continua aceito apenas por compatibilidade com clientes antigos e é ignorado; campos extras de valor/desconto/taxa são rejeitados.

**Body:**
```json
{
  "provider": "stripe",
  "order_id": "uuid-do-pedido",
  "amount_cents": 4990,
  "description": "Pedido Appetito",
  "customer_email": "cliente@email.com",
  "customer_name": "João Silva"
}
```

| Campo            | Tipo     | Obrigatório | Descrição                                      |
|------------------|----------|:-----------:|------------------------------------------------|
| `provider`       | `string` | ✅           | `"stripe"` ou `"mercadopago"`                 |
| `order_id`       | `string` | ✅           | UUID do pedido no Supabase                    |
| `amount_cents`   | `int`    | ❌           | Legado: aceito e ignorado; vale o total do pedido |
| `description`    | `string` | ❌           | Descrição do item no checkout                 |
| `customer_email` | `string` | ❌           | Email do cliente para recibo                  |
| `customer_name`  | `string` | ❌           | Nome do cliente (usado no Mercado Pago)       |

**Resposta Stripe:**
```json
{
  "provider": "stripe",
  "session_id": "cs_test_...",
  "checkout_url": "https://checkout.stripe.com/...",
  "status": "pending"
}
```

**Resposta Mercado Pago:**
```json
{
  "provider": "mercadopago",
  "preference_id": "123456789-abc...",
  "init_point": "https://www.mercadopago.com.br/checkout/v1/redirect?pref_id=...",
  "sandbox_init_point": "https://sandbox.mercadopago.com.br/...",
  "status": "pending"
}
```

---

### Pix via Mercado Pago

```http
POST /payments/pix
```

Cria uma cobrança Pix para um pedido existente. Exige o header `X-Order-Tracking-Token` emitido em `POST /orders/create` (mesma prova de posse de `GET /orders/{order_id}`). O valor sempre vem do total gravado do pedido; o body aceita somente `order_id` e, opcionalmente, `restaurant_id` como conferência de vínculo — qualquer campo de valor, desconto ou taxa é rejeitado (`422`). Pedido pago, cancelado, não pagável ou de outro restaurante não gera cobrança.

**Resposta (campos da cobrança):**
```json
{
  "charge_id": "uuid-da-cobranca",
  "order_id": "uuid-do-pedido",
  "status": "pending",
  "amount_cents": 8750,
  "currency": "BRL",
  "copy_paste_code": "000201...",
  "qr_code_base64": "...",
  "ticket_url": null,
  "expires_at": "2026-12-16T15:30:00Z",
  "paid_at": null,
  "refunded_at": null,
  "created_at": "2026-12-16T15:15:00Z",
  "updated_at": "2026-12-16T15:15:00Z"
}
```

Uma cobrança pendente ativa é devolvida sem criar outra. Depois de expirada (`status: "expired"`), uma nova cobrança pode ser gerada para o mesmo pedido ainda não pago, sem duplicar cobrança ativa. A expiração é configurável por `PIX_CHARGE_EXPIRATION_SECONDS`.

```http
GET /payments/pix/{order_id}
```

Consulta o status da cobrança como reserva quando o webhook atrasa. Exige o mesmo `X-Order-Tracking-Token` de `GET /orders/{order_id}`; token ausente/errado responde `401` genérico sem acessar o banco nem expor dados de outro pedido. Quando a cobrança local ainda está pendente, o núcleo consulta o provedor e só marca o pedido como pago com confirmação e valor/moeda conferidos.

```http
POST /payments/pix/refund
```

Estorno integral e idempotente de uma cobrança Pix paga. Requer JWT de admin do restaurante (`Authorization: Bearer ...`); o body aceita somente `charge_id` (valor de estorno nunca vem do cliente, e estorno parcial é rejeitado). O estorno é registrado em `payment_refunds` vinculado ao pedido e à cobrança original, e o `payment_status` do pedido passa a `"refunded"`. Repetir a chamada devolve o estorno já registrado sem chamar o provedor novamente.

> Migration da OC-04: `supabase/migrations/20261216130000_create_payment_charges.sql` (`payment_charges` e `payment_refunds`). Escrita para revisão; **não aplicada**. RLS fechado e acesso somente por `service_role` (o núcleo). Aplique somente após aprovação do André/Muse.

---

### Webhook Stripe

```http
POST /webhook/stripe
```

Endpoint para receber eventos do Stripe. Deve ser configurado no [Dashboard do Stripe](https://dashboard.stripe.com/webhooks).

Ao receber o evento `payment_intent.succeeded`, o pedido correspondente é atualizado no Supabase:
- `payment_status` → `"paid"`
- `status` → `"preparing"`

> A verificação da assinatura é feita automaticamente via `STRIPE_WEBHOOK_SECRET`.

### Assinatura recorrente do SaaS (OC-10)

O Stripe é usado para a mensalidade do Appetito; cobranças Pix de pedidos
continuam no Mercado Pago. O núcleo oferece `GET /subscriptions/plans`,
`POST /subscriptions/checkout`, `GET /subscriptions/status`,
`POST /subscriptions/change-plan` e `POST /subscriptions/cancel`. Os endpoints
de conta exigem JWT de admin e membership em `users.restaurant_id`. Checkout é
hospedado pelo Stripe; o Appetito não recebe nem encaminha dados de cartão.

Configure `STRIPE_SUBSCRIPTION_PLANS_JSON` no ambiente do núcleo. O valor é um
objeto JSON indexado por código do plano; cada entrada contém `name`,
`amount_cents`, `currency` (`brl`) e `stripe_price_id` de um Price recorrente
mensal já criado no Stripe. O código não fixa nomes nem preços. Os valores em
validação são Essencial (R$ 77, 250 pedidos/mês no texto do plano),
Atendimento IA (R$ 157) e Completo (R$ 257) — decisão de André em
24/12/2026; a assinatura vigente é pelo Mercado Pago, ver
`docs/assinatura-mercado-pago.md` —,
sem comissão por pedido; cadastre os respectivos Prices e mantenha esse mapa
no ambiente/cofre, nunca no repositório. `STRIPE_SUBSCRIPTION_TRIAL_DAYS` e
`STRIPE_SUBSCRIPTION_GRACE_DAYS` controlam o teste e a tolerância antes da
suspensão automática.

O mesmo `POST /webhook/stripe` processa pagamentos de pedidos e eventos de
assinatura por meio do envelope idempotente de `external_events`. Configure no
Stripe os eventos `checkout.session.completed`, `customer.subscription.*` e
`invoice.created`, `invoice.finalized`, `invoice.paid`,
`invoice.payment_failed`, `invoice.payment_action_required`, `invoice.voided`
e `invoice.marked_uncollectible`. Assinaturas e faturas ficam vinculadas ao
restaurante; moeda e valor da fatura são conferidos antes de atualizar o
estado para ativo. Inadimplência muda o estado para `past_due`; um worker do
núcleo suspende após a tolerância, e uma fatura paga válida reativa a conta.
Troca de plano e cancelamento no fim do período registram data e efeito na
tabela de histórico.

Use somente credenciais rotacionadas, configuradas em `STRIPE_SECRET_KEY` e
`STRIPE_WEBHOOK_SECRET`; credenciais que tenham viajado em arquivos anteriores
não devem ser reutilizadas. A migration
`20261217120000_create_stripe_subscriptions.sql` está escrita para revisão e
não foi aplicada.

---

### Webhook Mercado Pago

```http
POST /webhook/mercadopago
```

Endpoint para receber notificações IPN do Mercado Pago (Preference e cobrança Pix). O núcleo valida a assinatura oficial `x-signature` (`MERCADO_PAGO_WEBHOOK_SECRET`, falha fechado) antes de qualquer acesso ao banco, registra o evento bruto no envelope da OC-03 (`public.external_events`) e processa de forma idempotente: a mesma notificação repetida não duplica efeito nem marca o pedido como pago duas vezes. Divergência de valor/moeda ou pagamento não aprovado não marca o pedido como pago e fica registrada como `ignorado` com motivo seguro em `mensagem_erro`; falha de processamento fica como `erro` e responde `500` genérico. Só há atualização para `payment_status="paid"` / `status="preparing"` após confirmação do provedor e conferência de valor e moeda contra o total gravado.

**Passo a passo de configuração do webhook no Mercado Pago (sem valores no repositório):**

1. No painel de desenvolvedor do Mercado Pago, abra sua aplicação e a seção **Webhooks / Notificações**.
2. Cadastre a URL pública deste backend apontando para `https://<host-publico-do-backend>/webhook/mercadopago` (a mesma URL configurada em `PIX_WEBHOOK_URL`, usada como `notification_url` na cobrança Pix). Não use URL fixa no código.
3. Habilite os eventos de pagamento (`payment` / `payment.updated` / `payment.created` ou o tópico `payment`) necessários para Pix.
4. Copie o secret de assinatura exibido pelo Mercado Pago para `MERCADO_PAGO_WEBHOOK_SECRET` e o access token da aplicação para `MERCADO_PAGO_ACCESS_TOKEN`, somente no ambiente/cofre de segredos.
5. Use credenciais de teste da aplicação para validar em ambiente de teste e credenciais de produção para produção; o ambiente é escolhido pela credencial configurada, não por branch de código. O recebedor é a conta dona dessa credencial (decisão de configuração do André/Muse), nunca fixado no código.
6. Envie uma notificação de teste pelo painel do Mercado Pago e confira em `GET /internal/integrations/health` o evento do provedor `mercado_pago` como `processado` (ou `ignorado` com motivo em caso de divergência). O payload bruto não é exposto nesse endpoint.

### iFood centralizado (OC-08)

O núcleo autentica a aplicação centralizada com `IFOOD_CLIENT_ID` e
`IFOOD_CLIENT_SECRET`, mantém o token em cache e renova antes do vencimento.
O polling fica desligado por padrão; para habilitá-lo, configure
`IFOOD_POLLING_ENABLED=true`. Quando ligado, busca eventos a cada 30 segundos,
registra o envelope em `external_events` e envia acknowledgment após a
persistência. Falhas da integração não interrompem a criação de pedidos
próprios. O vínculo `merchant_id` e o modo (`centralized` ou `local`) são
configurados por restaurante pelo núcleo; as ações ficam bloqueadas para o
núcleo quando o modo for `local`.

O endpoint `POST /webhook/ifood` está preparado, mas não deve ser cadastrado
no portal nesta fase. Após existir endpoint público HTTPS e aprovação para
homologação: (1) definir a URL pública `/webhook/ifood` no aplicativo
centralizado; (2) manter a validação `X-IFood-Signature` habilitada com o
Client Secret guardado no ambiente do núcleo; (3) validar uma entrega de
teste e confirmar o registro idempotente; (4) iniciar homologação no portal.
Polling permanece o caminho oficial até essa ativação. A migration
`20261217100000_ifood_centralized_orders.sql` é revisável e não deve ser
aplicada sem aprovação do André/Muse.

### Aparência por canal (layouts, temas e cores da marca)

A configuração é feita só no painel/desktop; cardápio e totem leem e
aplicam. Endpoints: `GET /appearance`, `PUT /appearance/{channel}` e
`POST /appearance/apply-all` (admin do restaurante, JWT do núcleo) e
`GET /public/appearance/{slug}` (público, só campos visuais). Canais:
`cardapio`, `aplicacao`, `totem`; layout de vitrine `layout-01..10`
para cardápio/totem, layouts de painel para a aplicação, 10 temas e
cores customizadas por componente (`primary_color`, `background_color`,
`surface_color`, `text_color`, `header_color`, `accent_color`, hex
`#RRGGBB`) por cima do tema preset. A migration
`20261222000000_create_restaurant_appearance.sql` está escrita e não
aplicada; sem ela, a leitura devolve o padrão com `persisted=false` e a
escrita responde 503, sem fingir salvamento.

---

## Fluxo de Funcionamento

### Fluxo WhatsApp

```
Cliente envia mensagem no WhatsApp
         │
         ▼
Z-API dispara webhook → POST /webhook/whatsapp
         │
         ▼
Extrai o telefone do remetente e do destinatário
         │
         ▼
Busca o restaurante no Supabase pelo número WhatsApp configurado
  (campo config_json.whatsapp ou config_json.integrations.zapi_phone)
         │
         ▼
Encontrou restaurante?
  ├── NÃO → Retorna { status: "ignored" }
  └── SIM → Envia mensagem com link do cardápio via Z-API
              Ex: https://app.appetito.com.br/{slug}
```

### Fluxo de Pagamento

```
Frontend chama POST /payments/create com provider, order_id e amount
         │
         ▼
Stripe? → Cria Checkout Session → retorna checkout_url
         │
Mercado Pago? → Cria Preference → retorna init_point
         │
         ▼
Cliente é redirecionado para a página de pagamento
         │
         ▼
Pagamento aprovado? → Provedor envia webhook
         │
         ▼
POST /webhook/stripe ou /webhook/mercadopago
         │
         ▼
Atualiza pedido no Supabase: payment_status=paid, status=preparing
```

---

## Provedores de Pagamento

### Stripe

O serviço usa **Stripe Checkout Session** (não PaymentIntent diretamente), que redireciona o cliente para uma página de pagamento hospedada pelo Stripe.

- **Moeda:** BRL (Real Brasileiro)
- **Sucesso:** redireciona para `{APP_DOMAIN}/tracking/{order_id}?payment=success`
- **Cancelamento:** redireciona para `{APP_DOMAIN}/{slug}/checkout?payment=cancelled`
- **Webhook:** deve ser registrado no Dashboard do Stripe apontando para `/webhook/stripe`

**Configuração do webhook no Stripe CLI (desenvolvimento local):**
```bash
stripe listen --forward-to localhost:8003/webhook/stripe
```

### Mercado Pago

O serviço cria uma **Preference** do Mercado Pago (checkout legado, retornando `init_point`) e também cobranças **Pix** pela interface própria do núcleo (`payment_provider.py`), com o adaptador `mercado_pago_provider.py` isolando os detalhes do provedor. As operações da interface são: criar cobrança Pix para o pedido, consultar cobrança, estornar e interpretar webhook (validação oficial de assinatura).

- **Moeda:** BRL (Real Brasileiro)
- **Referência:** o `order_id` é enviado como `external_reference` para identificar o pedido no webhook
- **Webhook:** endpoint `POST /webhook/mercadopago`; na cobrança Pix a URL pública vem de `PIX_WEBHOOK_URL`. O webhook legado de Preference continua usando a configuração existente.
- **Expiração Pix:** `PIX_CHARGE_EXPIRATION_SECONDS` (padrão: 900 segundos)
- **Credencial:** `MERCADO_PAGO_ACCESS_TOKEN` e `MERCADO_PAGO_WEBHOOK_SECRET` somente por variável de ambiente; teste x produção definido pela credencial configurada, sem chaves reais no código/testes/logs/commits. A conta recebedora é decisão de configuração do André/Muse, não do código.
- **Migration:** `20261216130000_create_payment_charges.sql` escrita e não aplicada; RLS fechado, acesso somente pelo núcleo (`service_role`).

---

## Integração WhatsApp (Z-API)

O serviço suporta dois formatos de webhook:

| Formato         | Campo do remetente                              | Campo do texto           |
|-----------------|------------------------------------------------|--------------------------|
| **Z-API**       | `body.phone`                                   | `body.text`              |
| **Evolution API** | `body.data.message.from` (remove `@s.whatsapp.net`) | `body.data.message.conversation` |

O número do **restaurante** (destinatário) é identificado via:
- Z-API: `body.instancePhone`
- Evolution API: `body.data.instance.phone`

A mensagem enviada ao cliente segue este padrão:
```
Olá! 🍽️

Aqui está o cardápio digital do *[Nome do Restaurante]*:
https://app.appetito.com.br/[slug]

Escolha seus produtos, faça o pedido e pague online com cartão ou PIX.
Em caso de dúvidas, fale diretamente com o restaurante.
```

---

## Estrutura do Projeto

```
CardapioDigital/
├── main.py            # Entrypoint FastAPI — configura app, CORS e inclui o router
├── router.py          # Todos os endpoints REST (webhook WhatsApp, pagamentos)
├── external_events.py # Registro único/idempotência de eventos externos (external_events)
├── logging_config.py  # Logs estruturados em JSON (sem payload/segredos)
├── payments.py        # Integração com Stripe e Mercado Pago
├── payment_provider.py # Interface de provedor de pagamento (Pix) e fábrica por ambiente
├── mercado_pago_provider.py # Adaptador Mercado Pago da interface Pix
├── pix_payments.py    # Serviço de cobrança/consulta/estorno Pix
├── order_payments.py  # Regras compartilhadas de pedido pagável/pago
├── whatsapp.py        # Envio de mensagens via Z-API
├── database.py        # Cliente Supabase (Service Role para acesso admin)
├── requirements.txt   # Dependências Python
├── Dockerfile         # Imagem Docker (Python 3.11-slim)
├── docker-compose.yml # Configuração Docker Compose para execução isolada
├── .env.example       # Template de variáveis de ambiente
└── README.md          # Esta documentação
```

---

## Dependências

| Biblioteca         | Versão mínima | Uso                                          |
|--------------------|:-------------:|----------------------------------------------|
| `fastapi`          | 0.115.0       | Framework web assíncrono                     |
| `uvicorn[standard]`| 0.32.0        | Servidor ASGI de produção                   |
| `supabase`         | 2.6.0         | SDK oficial do Supabase                     |
| `python-dotenv`    | 1.0.1         | Carregamento de variáveis do arquivo `.env`  |
| `stripe`           | 11.0.0        | SDK oficial do Stripe                        |
| `httpx`            | 0.28.0        | Cliente HTTP assíncrono (Mercado Pago, Z-API)|
| `pydantic`         | 2.10.0        | Validação e serialização de dados            |
