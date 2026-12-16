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
  - [WhatsApp Webhook](#whatsapp-webhook)
  - [Criar Pagamento](#criar-pagamento)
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
| `MERCADO_PAGO_ACCESS_TOKEN`   | ⚠️          | Access token do Mercado Pago (obrigatório se usar MP)                    |
| `MERCADO_PAGO_WEBHOOK_SECRET` | ⚠️          | Secret para verificar webhooks do Mercado Pago                           |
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
| `amount_cents`   | `int`    | ✅           | Valor em centavos (ex: `4990` = R$ 49,90)     |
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

### Webhook Stripe

```http
POST /webhook/stripe
```

Endpoint para receber eventos do Stripe. Deve ser configurado no [Dashboard do Stripe](https://dashboard.stripe.com/webhooks).

Ao receber o evento `payment_intent.succeeded`, o pedido correspondente é atualizado no Supabase:
- `payment_status` → `"paid"`
- `status` → `"preparing"`

> A verificação da assinatura é feita automaticamente via `STRIPE_WEBHOOK_SECRET`.

---

### Webhook Mercado Pago

```http
POST /webhook/mercadopago
```

Endpoint para receber notificações IPN do Mercado Pago. Deve ser configurado como `notification_url` na preference.

Ao receber uma notificação de pagamento aprovado (`status: "approved"`), o pedido é atualizado no Supabase da mesma forma que o webhook do Stripe.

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

O serviço cria uma **Preference** do Mercado Pago, retornando o `init_point` para redirecionar o cliente.

- **Moeda:** BRL (Real Brasileiro)
- **Referência:** o `order_id` é enviado como `external_reference` para identificar o pedido no webhook
- **Webhook:** a URL de notificação é automaticamente configurada como `{APP_DOMAIN}/api/proxy/services/cardapiodigital/webhook/mercadopago`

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
