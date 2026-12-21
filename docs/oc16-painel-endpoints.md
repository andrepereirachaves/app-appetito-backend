# OC-16 — Telas do painel sem endpoint no núcleo (21/12/2026)

Levantamento somente leitura do `app-appetito-frontend` (main com OC-17
mergeada; OC-19 ainda em PR) contra as rotas reais do núcleo. Correção no
painel é tarefa separada; este documento é o mapa para ela.

## Achado principal: prefixo `/api/v1` inexistente

O proxy do painel (`src/app/api/proxy/[...path]/route.ts`) encaminha tudo
para `${BACKEND_URL}/api/v1/<path>`, mas o núcleo **não tem prefixo
`/api/v1`** — as rotas são `/auth/*`, `/subscriptions/*`,
`/internal/ifood/*`, `/orders/create`, `/catalog/{slug}` etc. Ou seja, hoje
até as chamadas cujo caminho existe no núcleo chegam com prefixo errado e
retornam 404 no ambiente real (os E2E mockam `/api/proxy/*` no navegador e
não exercitam esse salto). Correção recomendada, na tarefa do painel:
proxy encaminhar para `${BACKEND_URL}/<path>` sem `/api/v1`, mantendo o
encaminhamento de JWT só para `internal/ifood/*` e `subscriptions/*` (e
adicionando `auth/consents`, ver abaixo). Não criamos alias `/api/v1` no
núcleo para não duplicar a superfície pública/webhooks.

## Chamadas com endpoint real no núcleo (só falta o prefixo acima)

| Painel chama | Endpoint real no núcleo | Observação |
|---|---|---|
| `/api/proxy/subscriptions/plans`, `/status`, `/{checkout,change-plan,cancel}` | `GET /subscriptions/plans`, `GET /subscriptions/status`, `POST /subscriptions/{checkout,change-plan,cancel}` | Status já devolve `invoices[]` reais; a tela de faturas com `MOCK_INVOICES` (achado da OC-17) deve consumir esse campo — não falta endpoint. |
| `/api/proxy/internal/ifood/status`, `/settings`, `/cancellation-reasons/{id}`, `/orders/{id}/{action}` | Mesmos caminhos sem o prefixo do proxy | Status agora devolve também `merchant_id` (OC-16). |
| `/api/proxy/auth/me` | `GET /auth/me` | Exige Bearer; o proxy hoje só encaminha JWT para ifood/subscriptions. |
| `/api/proxy/coupons/public/validate` | `POST /coupons/validate` | Nome diferente; resposta genérica para cupom inválido desde a OC-16. |
| `/api/proxy/orders/public/checkout`, `/orders/checkout` | `POST /orders/create` | Total sempre recalculado no servidor; preço/`subttotal` do cliente são ignorados. Conferir o formato do payload na tarefa do painel. |
| `/api/proxy/orders/{id}/tracking` | `GET /orders/{id}` | Exige `X-Order-Tracking-Token`; sem token não expõe o pedido. |
| `/api/proxy/services/cardapiodigital/payments/create` | `POST /payments/create` (legado) | Preferir `POST /payments/pix` com tracking token. |
| `/api/proxy/services/cardapiodigital/abandoned-cart/remind` | `POST /abandoned-cart/remind` | Exige `X-Internal-Api-Key` de serviço interno, não sessão do painel; não expor essa chave ao navegador. |
| `/api/proxy/services/potencializador/analyze` | — (microsserviço fora do núcleo) | Fora do escopo do núcleo; confirmar se o serviço existe. |

## Novo nesta OC-16

| Necessidade | Endpoint | Estado |
|---|---|---|
| Registrar aceite de termos/privacidade (OC-19 guardava só na sessão) | `POST /auth/consents` (JWT; corpo `document_type`, `document_version`, `source`) | Código pronto e testado com mock; depende da migration `20261221120000_create_legal_consents.sql`, escrita e **não aplicada** (aprovação separada). Sem a migration, responde 503 genérico. Painel precisa chamar após cadastro/onboarding e o proxy precisa encaminhar o JWT para `auth/consents`. |

## Sem endpoint no núcleo — pendente, uma a uma

Estas telas chamam rotas que o núcleo não oferece. Não inventamos rota
nova nesta tarefa; cada grupo é uma frente de produto (mesas, PDV/caixa,
estoque e fiscal já eram conhecidos como não prontos para venda).

| Grupo chamado pelo painel | Telas (exemplos) | Estado |
|---|---|---|
| `/api/proxy/orders`, `/orders/{id}/status`, `/orders/{id}/courier` (lista e gestão de pedidos) | dashboard, KDS, pedidos | Pendente: núcleo só cria pedido e lê um pedido com tracking token. Listagem/gestão autenticada por restaurante é a maior lacuna. |
| `/api/proxy/catalog/products*`, `/catalog/categories*`, `/catalog/images`, `/catalog/import`, `/catalog/upload-image`, `complex-data`, `bulk/update` | menu/manager, bulk, images, booster, modais de catálogo | Pendente: núcleo só expõe catálogo público `GET /catalog/{slug}`. CRUD autenticado não existe. |
| `/api/proxy/tables*`, `/tables/{id}/{bill,close}` | dine-in/management e settings | Pendente (mesas/comandas não prontas). |
| `/api/proxy/cashier/{current,open,transaction,{id}/close}` | cashier, settings/cashier | Pendente (PDV/caixa não fiscal ainda sem núcleo). |
| `/api/proxy/delivery/couriers*`, `/delivery/courier-login`, `/delivery/courier/orders*` | delivery, courier | Pendente. |
| `/api/proxy/customers*`, `/customers/{id}/orders` | customers, settings/customers | Pendente. |
| `/api/proxy/coupons`, `/coupons/{id}` (CRUD) | sales/coupons | Pendente; só a validação pública existe. |
| `/api/proxy/finance/summary` | finance, advanced/finance, performance, analytics | Pendente. |
| `/api/proxy/settings/restaurant*`, `/settings/staff*`, `/restaurants/settings`, `/admin/settings` | settings/*, establishment, personal, general | Pendente; onboarding cria restaurante, mas não há leitura/edição de configurações nem equipe. |
| `/api/proxy/bot/settings` | bot/settings, bot/messages, feedback, calling | Pendente no núcleo (robô é serviço separado). |
| Telas fiscais (`advanced/fiscal`, `settings/fiscal`) | fiscal | Fora de escopo até a sprint de 28/12/2026; não prometer emissão. |

## Conclusão

- Resolvido no núcleo: `merchant_id` no status iFood, faturas já estavam
  em `/subscriptions/status`, consentimento ganhou endpoint + migration
  aguardando aplicação.
- Correção pequena e prioritária no painel: remover o prefixo `/api/v1`
  do proxy e encaminhar JWT também para `auth/me` e `auth/consents`.
- O restante é construção de endpoints autenticados por restaurante
  (pedidos, catálogo, configurações primeiro), tarefa própria com
  autorização por `users.restaurant_id` em cada rota.
