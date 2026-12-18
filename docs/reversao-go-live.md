# Roteiro de reversão do go-live — Appetito (pt-BR)

Objetivo: voltar com segurança cada serviço para a versão anterior se o
go-live quebrar, sem duplicar pagamento, assinatura, pedido iFood ou perder
dados. Revertemos **código/deploy**; dados financeiros e migrations aplicadas
exigem análise, não rollback cego.

## 0. Pendências que dependem do André/Muse

| Pendência | Por que depende do André/Muse | Marcador |
|---|---|---|
| Hospedagem/domínio de produção | define o comando real de rollback de cada serviço | `<HOST>`, `<COMANDO_DE_DEPLOY>`, `<PAINEL_DE_HOSPEDAGEM>` |
| Artefatos das releases anteriores | confirmar onde ficam imagens Docker, builds Next.js e instaladores Electron/releases (tags, registry, loja) | `<REGISTRY_DE_CONTAINERS>`, `<RELEASE_ANTERIOR>`, `<INSTALADOR_ANTERIOR>` |
| Acesso ao painel iFood | necessário para pausar/reconciliar pedidos e evitar reenvio de ação | `<PORTAL_IFOOD>` |
| Acesso aos painéis Mercado Pago/Stripe | reconciliação de Pix/assinaturas antes de reabrir tráfego | `<PAINEL_MERCADO_PAGO>`, `<PAINEL_STRIPE>` |
| Assinatura de instaladores desktop/totem | rollback de app instalado exige versão anterior assinada/publicada | `<CERTIFICADO_DE_ASSINATURA>` |
| Canal de alerta e responsáveis de plantão | quem aprova o rollback e recebe alertas de `MONITORING_*` | `MONITORING_*` |

Sem esses valores, os passos abaixo são executáveis com os marcadores
preenchidos pelo responsável; nenhum segredo deve ser escrito neste arquivo.

## 1. Regras de ouro

1. **Decida em 5 minutos e comunique.** Nomeie um responsável pelo rollback;
   registre horário, commit/tag atual e motivo.
2. **Pare a escrita antes de trocar versão.** Evite dois núcleos ou dois robôs
   consumindo os mesmos eventos.
3. **Rollback de código é preferível a rollback de dados.** Não drope tabela,
   não rode SQL de reversão de migration e não apague eventos/pedidos para
   "voltar". Corrija para frente com migration nova aprovada se necessário.
4. **Preserve evidências.** Guarde logs JSON (sem segredos/payloads), ids de
   eventos, pedidos e horários. Nunca copie tokens/chaves para tickets ou chat.
5. **Reconcilie antes de reabrir.** Pix confirmado, assinatura cobrada e pedido
   iFood já comandado têm efeitos fora do banco; o snapshot local pode estar
   atrás do provedor.

## 2. Ordem inicial de parada (inclui consumidores iFood)

Esta ordem evita que a versão antiga do núcleo repita uma ação iFood que a
versão nova já comandou ou que o worker antigo processe o mesmo evento.

1. **Congele novos recebimentos iFood no ingress/proxy** (pendência: comando
   do ambiente de borda `<COMANDO_DE_MANUTENCAO_DO_INGRESS>`). O iFood mantém
   eventos pendentes; não apague a fila nem faça ack manual.
2. **Pare o worker iFood do núcleo atual:** defina
   `IFOOD_POLLING_ENABLED=false` no ambiente e reinicie/pare o serviço para
   garantir que nenhum ciclo de polling rode. Alternativamente, pare o
   container do núcleo (`docker compose stop cardapio_digital`).
3. **Aguarde terminar o processamento em andamento** (sem iniciar outro
   worker). Confira nos logs JSON e em `ifood_order_actions` se há ação recente
   em voo; não interrompa no meio de um comando já enviado.
4. **Pare o robô de atendimento** se ele puder chamar o núcleo durante a troca
   (evita respostas duplicadas/erros para clientes).
5. **Troque/reverta o núcleo** com o polling iFood ainda desligado (seção 3).
6. **Reconcilie o iFood** antes de religar: consulte `<PORTAL_IFOOD>`/API e
   compare `ifood_order_actions` e `orders` (status, ações já comandadas,
   `external_events` do provedor `ifood`). **Não reenvie** ação já comandada;
   se houver divergência, trate manualmente no portal antes de religar.
7. **Religue primeiro o webhook/ingress iFood e depois o polling**
   (`IFOOD_POLLING_ENABLED=true`), um consumidor por vez. Monitore
   `GET /internal/integrations/health` (provedor `ifood`), logs JSON e os
   alertas de monitoramento.

Se o go-live quebrou apenas em um frontend (painel, cardápio, desktop,
totem) e o núcleo está saudável, não é necessário parar o iFood; ainda assim,
os passos 1–3 valem sempre que o **núcleo** for revertido.

## 3. Reversão por serviço

Antes de começar, anote a tag/commit atual (para frente) e a release anterior
aprovada. Os comandos entre `<...>` dependem da hospedagem escolhida pelo
André.

### 3.1 Núcleo (`app-appetito-backend` — FastAPI/Docker)

- **Sinais para reverter:** `GET /health` fora do ar, erro 5xx generalizado,
  webhook quebrando, migration incompatível com o código atual, alerta crítico
  de núcleo/banco.
- **Passos:**
  1. Execute a ordem inicial de parada (seção 2), incluindo
     `IFOOD_POLLING_ENABLED=false` e parada do worker/container.
  2. No diretório de deploy do backend, checkout da release anterior e suba a
     imagem correspondente (nunca `latest` sem tag):
     ```bash
     git fetch --tags
     git checkout <TAG_OU_COMMIT_ANTERIOR>
     docker compose build cardapio_digital
     docker compose up -d cardapio_digital
     ```
     Em hospedagem gerenciada, use `<COMANDO_DE_DEPLOY_DO_NUCLEO>` apontando
     para `<RELEASE_ANTERIOR>`.
  3. Confirme que as variáveis de ambiente continuam as mesmas do ambiente
     atual (valores no cofre; **não** copie `.env` para o repositório). Se a
     release antiga não conhecer uma variável nova, ela simplesmente a ignora.
  4. Valide: `GET /health` = `{"status":"ok","service":"cardapiodigital"}`,
     logs JSON sem stacktrace de schema, login admin pelo backend, leitura de
     pedidos e `GET /internal/integrations/health`.
  5. Reconcilie iFood e só então religue webhook/polling na ordem da seção 2.
  6. Monitore por pelo menos 15 minutos com `LOG_LEVEL=INFO` e alertas ativos.
- **Nunca faça:** rodar SQL para desfazer migration já aplicada, apagar
  `external_events` ou `payment_charges`, ou subir a versão antiga contra banco
  restaurado sem reconciliar pagamentos/assinaturas.

### 3.2 Painel (`app-appetito-frontend` — Next.js)

- **Sinais para reverter:** tela branca/erro de build, login ou gestão de
  pedidos/cardápio quebrados, chamadas ao backend em formato incompatível.
- **Passos:**
  1. No `<PAINEL_DE_HOSPEDAGEM>` ou registry, selecione o deploy/build da
     release anterior aprovada (`<RELEASE_ANTERIOR>`) e faça **rollback
     imediato** (promote/rollback), mantendo o domínio e as variáveis públicas
     apenas com URL do backend (nenhuma chave Supabase no frontend).
  2. Se o deploy for manual: checkout do commit anterior no repositório do
     painel, build conforme README do repositório e publique com
     `<COMANDO_DE_DEPLOY_DO_PAINEL>`.
  3. Valide login, listagem de pedidos, edição de cardápio/produtos, criação
     de pedido de teste sem pagamento real e chamadas somente ao backend.
  4. Limpe cache/CDN do domínio do painel se a release anterior não carregar.
- **Compatibilidade:** o núcleo deve aceitar o painel anterior; se ambos
  mudaram no mesmo go-live, reverta primeiro o painel e valide antes de mexer
  no núcleo.

### 3.3 Cardápio (`app-appetito-cardapio-frontend` — Next.js por slug)

- **Sinais para reverter:** cardápio público fora do ar, slug não carrega,
  carrinho/checkout quebrado, imagens/rotas públicas com erro.
- **Passos:**
  1. Faça rollback do deploy/build anterior no `<PAINEL_DE_HOSPEDAGEM>` ou
     publique o commit anterior com `<COMANDO_DE_DEPLOY_DO_CARDAPIO>`.
  2. Valide por slug: abertura do cardápio, listagem de produtos/categorias,
     montagem de carrinho e criação de pedido **sem pagamento real**; confirme
     que o frontend chama somente o backend e nunca o Supabase.
  3. Se o cardápio antigo depender de rota antiga do backend, verifique
     `GET /health` e os endpoints do núcleo antes de reabrir o tráfego.
- **Atenção:** pedidos já criados no núcleo não são revertidos pelo rollback
  do cardápio; apenas a interface volta.

### 3.4 Robô WhatsApp (`app-appetito-robo-ia-atendimento`)

- **Sinais para reverter:** respostas erradas/duplicadas, loop de mensagens,
  indisponibilidade, erro de integração com o núcleo.
- **Passos:**
  1. Pare o container/deploy atual do robô (`<COMANDO_DE_PARADA_DO_ROBO>`) ou
     desligue o webhook no provedor de WhatsApp se configurado, para não
     consumir novas mensagens durante a troca.
  2. Faça deploy da release anterior `<RELEASE_ANTERIOR>` no repositório do
     robô (checkout + build + `<COMANDO_DE_DEPLOY_DO_ROBO>`), mantendo
     `ROBO_API_URL` e `ROBO_API_KEY` obtidos do cofre (nunca no código).
  3. Verifique se o núcleo continua respondendo e se o fluxo de fallback para
     link do cardápio funciona quando o robô está indisponível.
  4. Envie uma mensagem de teste em número controlado e confirme ausência de
     duplicidade nos logs; só então reabilite o webhook/tráfego.
- **Nunca faça:** reenviar em massa mensagens/links para clientes durante o
  rollback nem colocar token do WhatsApp no repositório.

### 3.5 Desktop (`app-appetito-desktop` — Electron)

- **Sinais para reverter:** atualização automática quebrou instalação,
  login/pedidos inoperantes, crash no cliente.
- **Passos:**
  1. Pare a publicação da release problemática no canal de distribuição/
     auto-update (`<CANAL_DE_RELEASE_DESKTOP>`), se existir.
  2. Republique ou aponte o canal de update para a versão anterior assinada
     `<INSTALADOR_ANTERIOR>`; se o auto-update não permitir downgrade, publique
     uma versão com número maior contendo o código anterior (roll-forward).
  3. Comunique os operadores/lojistas com o instalador anterior e instrução de
     reinstalação manual quando necessário; preserve dados locais do usuário.
  4. Valide instalação em máquina de teste: login, abertura do cardápio,
     criação de pedido de teste sem pagamento real e chamadas somente ao
     backend.
- **Atenção:** PCs já atualizados não voltam sozinhos; o rollback do servidor
  precisa manter compatibilidade com o desktop atual até a migração dos
  clientes.

### 3.6 Totem (`app-appetito-toten` — Electron)

- **Sinais para reverter:** totem travando/offline, pedidos não chegam ao
  núcleo, atualização automática com defeito.
- **Passos:**
  1. Pare o canal de distribuição/update do totem (`<CANAL_DE_RELEASE_TOTEM>`).
  2. Publique/aponte a versão anterior assinada `<INSTALADOR_ANTERIOR>` ou
     faça roll-forward com o código anterior; se possível, isole o totem em
     modo de manutenção para não receber pedidos de clientes.
  3. Reinstale/atualize os totens físicos com procedimento de campo; valide
     login, cardápio, carrinho e criação de pedido de teste sem pagamento.
  4. Confirme que o totem fala somente com o backend (sem Supabase direto) e
     que pedidos criados antes do rollback continuam visíveis no painel.
- **Atenção:** pedidos já criados no totem não são apagados pelo rollback de
  software; não zere banco nem fila local do dispositivo sem orientação.

## 4. O que nunca reverter sem pensar

| Item | Por que é perigoso | O que fazer em vez disso |
|---|---|---|
| **Migration já aplicada** | código antigo pode não entender coluna/tabela nova; rodar SQL de down pode apagar dados e quebrar grants/RLS | manter schema atual, reverter só o código se compatível ou corrigir para frente com nova migration revisada e aprovada pelo André/Muse; nunca dropar tabela/coluna em rollback emergencial |
| **Pagamento Pix confirmado** | dinheiro já entrou; marcar pedido como não pago/remover cobrança gera divergência financeira e possível dupla cobrança | conferir em `<PAINEL_MERCADO_PAGO>`/`payment_charges`/`orders`; manter `payment_status=paid`; para divergência, tratar estorno/ajuste pelo fluxo próprio com idempotência; não apagar `external_events`/`payment_charges`/`payment_refunds` |
| **Assinatura cobrada** | Stripe é fonte de verdade do faturamento; reverter status local e reprocessar webhook pode cobrar duas vezes ou suspender cliente errado | reconciliar `restaurant_subscriptions`, `subscription_invoices` e painel Stripe; não reenviar cobrança/cancelamento; corrigir somente leitura/estado local com base no provedor; monitorar alertas de assinatura |
| **Pedido iFood já comandado** | ação enviada ao iFood (aceite/cancelamento/status) tem efeito externo; repetir pode duplicar/contradizer a operação | consultar `<PORTAL_IFOOD>` e `ifood_order_actions`; não reenviar ação já registrada; seguir a ordem de parada da seção 2 antes de religar polling/webhook; divergências tratar manualmente |
| **Banco restaurado de backup antigo** | perde pedidos/pagamentos/eventos posteriores ao dump | somente com incidente declarado, escritas congeladas, reconciliação financeira/iFood e aprovação do responsável (`docs/backup-e-restauracao.md`) |

## 5. Checklist de encerramento do rollback

- [ ] Causa resumida e release/tag anterior registradas no incidente.
- [ ] Todos os serviços afetados saudáveis (`GET /health`, login admin,
      cardápio por slug, pedido de teste sem pagamento real).
- [ ] iFood: webhook/ingress e polling religados na ordem, sem ação duplicada;
      `GET /internal/integrations/health` provedor `ifood` sem erro/preso.
- [ ] Pix/assinaturas reconciliados com os provedores; nenhum estado
      financeiro alterado por engano.
- [ ] Monitoramento (`MONITORING_*`) ativo e sem alerta crítico novo.
- [ ] Logs preservados (sem segredos) e pendências do André/Muse atualizadas.
- [ ] Nenhum segredo, dump ou `.env` adicionado ao Git.
