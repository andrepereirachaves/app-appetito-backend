# OC-20 — Roteiro de ensaio de go-live do Appetito (pt-BR)

Ensaio executado pelo André como cliente real, em ordem, antes de
convidar qualquer restaurante fundador. Prazo da sprint: produção em
22/12/2026. Este roteiro é honesto sobre o estado real em 21/12/2026:
passo que depende de credencial, homologação ou merge pendente está
marcado como **CONDICIONAL** e, se não for executado com evidência,
o resultado do ensaio é "não provado" — nunca "pronto".

## Estado real na largada (21/12/2026)

| Frente | Estado | Evidência / ressalva |
|---|---|---|
| OC-18 backup/monitoramento | Mergeada (backend PR #12) | `docs/backup-e-restauracao.md` e `docs/reversao-go-live.md` neste repositório; monitoramento desligado sem configuração |
| OC-16 frontends (segurança/headers) | Mergeada (cardápio PR #5, painel PR #10) | Next 15.5.31, E2E verdes à época |
| OC-16 backend | **Bloqueada** | `merchant_id` no status iFood, pinagem de `requirements.txt` e revisão do núcleo **não feitos**; aguardando confirmação explícita do André |
| OC-08B iFood distribuído | PR aberto (desktop #2, totem #2, `feat/ifood-distribuido-local-v2`) | Testado **mockado**; homologação iFood pendente |
| OC-19 termos/privacidade | PR aberto (painel #11, cardápio #6, `feat/termos-privacidade-v2`) | Campos `[PENDENTE]` e revisão jurídica pendentes; E2E não rodado por rede |
| OC-14 instaladores | PR aberto parcial (desktop #3, totem #3, `feat/instaladores-ci-v2`) | Build Linux local OK; workflow do GitHub Actions **não enviado** (sem permissão `workflows`); Windows/Mac **não provados** |
| OC-15 assinatura de código | PR aberto parcial empilhado sobre OC-14 (desktop #4, totem #4, `feat/assinatura-codigo-v2`) | Pipeline condicional, nada comprado; assinatura real **não exercitada** |
| OC-17 ciclo completo | Rodando em paralelo (frontends/robô) | Reaproveitar o que ela automatizar; conferir o resultado antes do ensaio |
| Fiscal (OC-06/OC-07) | **Fora** até a sprint de 28/12/2026 | Sem nota/NFC-e; PDV não fiscal. Não entra neste ensaio |
| Externo do André | Pendente | Domínio HTTPS, conta recebedora do Pix, credenciais novas Mercado Pago/Stripe, Price IDs, homologação iFood, rotação de chaves expostas |

Pré-condição do texto original da OC-20 (só começar depois dos merges
de OC-16, OC-17, OC-18, OC-19 e com OC-08B/OC-14 mergeadas ou
declaradas fora) **não está cumprida** em 21/12/2026. Por isso este
ensaio tem duas fases: **Fase A** (o que dá para provar hoje, sem
dinheiro real e sem homologação) e **Fase B** (produção parcial
honesta, só depois dos merges e do externo). Não pule a Fase A para
"economizar tempo": ela é o que separa demo de promessa.

## Regras do ensaio

- Arquitetura: painel, cardápio, desktop e totem falam só com o
  núcleo (`app-appetito-backend`); nenhum frontend conecta direto no
  Supabase. Se algum passo exigir furar isso, pare e anote.
- Valor de pedido é recalculado no servidor; pagamento nunca é
  marcado como pago pelo frontend.
- Nenhum segredo em anotação, print ou chat: anote tela, horário e
  IDs (pedido, assinatura), nunca chave/token.
- iFood: por loja, só um consumidor comanda as ações do pedido por
  vez. Centralizado e distribuído são testados **separados**, nunca
  comandando a mesma loja ao mesmo tempo.
- Pix dos pedidos = Mercado Pago; assinatura dos planos = Stripe.
  Credenciais novas de produção; as chaves que viajaram no zip de
  15/12/2026 não vão para produção.

## Dinheiro real: quais passos gastam e o teto

| Passo | Gasta? | Valor sugerido |
|---|---|---|
| 7. Pix real (Mercado Pago) | Sim | 1 pedido de R$ 1,00 a R$ 5,00 |
| 11. Assinatura Stripe | Sim | 1 mês do plano mais barato exibido no painel (preço final: preencher pelo André) |
| Demais passos | Não | — |

**Teto sugerido do ensaio inteiro: R$ 70,00** (Pix pequeno + um mês
do plano mais barato, se o preço exibido couber; se não couber,
ajuste o teto antes de começar e anote o novo teto). Ao final,
passo 12: estornar o Pix e cancelar a assinatura, conferindo os
dois nos painéis dos provedores. Sem credenciais novas e sem conta
recebedora do Pix confirmada, os passos 7 e 11 **não rodam** — ficam
"não provados" e a demo não pode mostrar Pix/assinatura reais.

## Fase A — provar hoje, sem dinheiro real

### 1. Cadastro do restaurante
- **Fazer:** cadastrar um restaurante de ensaio (nome identificável,
  ex.: "Ensaio Go-Live") pelo fluxo público.
- **Esperado:** conta criada, restaurante criado em `restaurants`
  (fonte oficial; `tenants` é resíduo congelado, sem escrita nova).
- **Espera máxima:** 1 min.
- **Se falhar, anotar:** tela, horário, mensagem de erro literal.

### 2. Confirmação de e-mail
- **Fazer:** abrir o e-mail de confirmação e confirmar.
- **Esperado:** confirmação real exigida (`mailer_autoconfirm=false`);
  sem confirmar, login não entra.
- **Espera máxima:** 5 min para o e-mail chegar.
- **Se falhar, anotar:** horário do cadastro, se caiu em spam, tela.

### 3. Login e onboarding
- **Fazer:** login pelo painel; completar o onboarding até o
  restaurante ficar operável.
- **Esperado:** sessão mediada pelo núcleo (Supabase Auth por trás);
  membership em `users.restaurant_id`.
- **Espera máxima:** 30 s por tela.
- **Se falhar, anotar:** tela, horário, usuário (sem senha).

### 4. Categoria e produto com preço
- **Fazer:** criar 1 categoria e 2 produtos com preço (um deles com
  o preço do Pix de ensaio, R$ 1,00–R$ 5,00).
- **Esperado:** produtos em `products`/`categories` (vencem
  `menu_items`/`menu_categories`), visíveis no painel.
- **Se falhar, anotar:** tela, nome do produto, horário.

### 5. Cardápio público pelo slug
- **Fazer:** abrir o cardápio pelo slug em janela anônima (sem login).
- **Esperado:** categoria e produtos aparecem; leitura pública só
  pelas views `public_*` de colunas seguras, sem dado interno.
- **Se falhar, anotar:** slug usado, tela, horário.

### 6. Pedido com valor recalculado no servidor
- **Fazer:** montar pedido no cardápio; se possível, adulterar o
  preço no navegador (devtools) antes de enviar.
- **Esperado:** total final é o recalculado pelo núcleo, ignorando
  preço adulterado; pedido aparece no painel com ID.
- **Se falhar, anotar:** ID do pedido, valores enviado × gravado.
  Divergência aqui é bug bloqueante: pare o ensaio e reporte.

### 8. Painel/cozinha: pedido até concluído
- **Fazer:** avançar o pedido do passo 6 no painel/cozinha até
  concluído, na ordem de status prevista.
- **Esperado:** cada transição reflete no acompanhamento do cliente
  (tracking_token), sem pular etapa nem duplicar.
- **Espera máxima:** 10 s por transição refletir.
- **Se falhar, anotar:** ID do pedido, status de origem/destino, tela.

### 9. Robô de WhatsApp (CONDICIONAL ao resultado da OC-17)
- **Fazer:** mandar mensagem de cliente real para o número do robô;
  pedir o cardápio; seguir até o link de pedido.
- **Esperado:** responde com o catálogo real do restaurante de
  ensaio e manda o link **uma vez só** (sem duplicar em reenvio).
- **Espera máxima:** 30 s por resposta.
- **Se falhar, anotar:** horário, texto enviado/recebido (sem dados
  pessoais de terceiros). Se a OC-17 marcar o robô como manual ou
  pendente, este passo sai da demo — não force.

### 10. Desktop e totem (CONDICIONAL aos merges OC-14/OC-15)
- **Fazer:** instalar o build disponível e abrir: desktop abre o
  painel; totem em tela cheia com saída por senha.
- **Esperado hoje:** build **Linux** local provado na OC-14.
  Windows e Mac **não provados** (workflow do Actions não enviado;
  arquivos em `~/workspace/proactivity/oc14-oc15-workflows/` para o
  André commitar). Instalador **não assinado**: SmartScreen/Gatekeeper
  podem alertar — isso é o comportamento esperado, não bug do ensaio.
- **Se falhar, anotar:** sistema operacional e versão, tela do alerta,
  checksum SHA-256 do instalador usado.

## Fase B — produção parcial (só com merges + externo prontos)

Só entrar aqui com: PRs da ordem de merges do checklist
(`03-checklist-go-live.md`) mergeados pelo André, domínio HTTPS no
ar, variáveis de produção configuradas (só pelo nome, ver checklist),
credenciais novas de Mercado Pago/Stripe e Price IDs conferidos.

### 7. Pix real de valor pequeno (Mercado Pago) — GASTA DINHEIRO
- **Fazer:** pedido do produto de ensaio; pagar o Pix por QR Code;
  repetir gerando nova cobrança e pagando por copia-e-cola; deixar
  uma terceira cobrança expirar sem pagar.
- **Esperado:** QR Code e copia-e-cola funcionam; pagamento confirma
  pelo provedor (webhook validado e idempotente), nunca pelo
  frontend; cobrança expirada não marca pedido como pago e permite
  nova cobrança.
- **Espera máxima:** 2 min para a confirmação refletir no painel.
- **Se falhar, anotar:** ID do pedido, ID da cobrança, horário,
  status no painel do Mercado Pago (sem colar chave).

### 11. Assinatura de plano (Stripe) — GASTA DINHEIRO
- **Fazer:** assinar o plano mais barato pelo painel; voltar do
  checkout do Stripe; abrir a fatura no painel.
- **Esperado:** retorno **reconsulta** o status no núcleo (não
  confia só no redirect); fatura visível; preço cobrado = preço
  exibido = Price ID configurado.
- **Espera máxima:** 2 min para status/fatura refletirem.
- **Se falhar, anotar:** ID da assinatura, Price ID, horário.

### 12. Estorno e cancelamento (fecha o ensaio)
- **Fazer:** estornar o Pix do passo 7 e cancelar a assinatura do
  passo 11.
- **Esperado:** estorno confirmado no Mercado Pago e refletido no
  pedido; assinatura cancelada no Stripe e refletida no painel,
  sem cobrança do mês seguinte.
- **Anotar:** IDs e horários dos dois; total gasto líquido do ensaio
  (meta: R$ 0 após estorno, fora taxas do provedor se houver).

## iFood — centralizado e distribuído, separados (CONDICIONAL)

Homologação iFood está pendente e o modo distribuído (OC-08B) só foi
testado mockado. Sem homologação e sem credenciais do aplicativo,
estes passos são **ensaio mockado/sandbox** e o resultado é "não
provado em produção" — a demo diz isso com todas as letras.

1. **Centralizado (núcleo em nuvem):** webhook só ligado com endpoint
   público HTTPS pronto (hoje desativado nos dois aplicativos, como
   esperado nesta fase). Pedido de teste entra, é confirmado e
   concluído pelo núcleo, uma ação de cada vez, sem duplicar
   confirmação/cancelamento.
2. **Distribuído (desktop/totem local):** polling local, webhook
   desligado. Mesmo fluxo, comandado só pelo aplicativo local.
3. **Troca de modo:** desligar um consumidor antes de ligar o outro
   na mesma loja; provar que em nenhum momento os dois comandam a
   mesma loja. Anotar horário da troca e IDs dos pedidos.
4. **`merchant_id`:** a OC-16 backend (bloqueada) inclui
   `merchant_id` no status iFood; enquanto não mergear, conferir
   manualmente a qual loja cada status pertence e anotar a limitação.

## Adendo iFood fim de ano (e-mail iFood Developer, 18/12/2026)

As praças funcionam normalmente em 24, 25 e 31/12/2026 e 01/01/2027;
restaurante do piloto opera nesses dias com o que subir no dia 22.

1. **Horários especiais e pausas (risco principal):** conferir se a
   integração envia horários especiais aderentes ao definido pelo
   restaurante para 24, 25, 31/12 e 01/01, nos dois modos. Revisar
   qualquer automação que consulte/altere pausas: ela **não pode
   sobrescrever** configuração feita direto no iFood. Se houver
   automação assim, o ensaio prova que ela respeita a pausa manual
   ou ela fica **desligada** no go-live. A parametrização é do
   restaurante e nem sempre a integradora enxerga o que foi
   configurado no Gestor de Pedidos.
2. **Logística:** Sob Demanda com operação completa nos dias
   festivos; Entrega Dedicada até 22h em 24 e 31/12 e normal
   (07h às 03h) em 25/12 e 01/01. Só entra no ensaio se a solução
   exibir/usar dados de logística; se não exibir, marcar
   "não se aplica" e não prometer na demo. *(Estado hoje: não
   confirmado que o Appetito exiba — preencher pelo André.)*
3. **Repasse:** antecipação semanal com liquidações em 23 e 30/12;
   diária com pagamentos de 24–25/12 em 28/12 e de 31/12–01/01 em
   04/01. Só conferir se o painel mostrar previsão de repasse; se
   não mostrar, "não se aplica" e nenhuma data é prometida.
   *(Estado hoje: não confirmado — preencher pelo André.)*
4. **Cardápio e estoque:** pausar um item pela integração e conferir
   que sai de venda no iFood; reativar e conferir a volta. Reforçar
   com o piloto a atualização de estoque/disponibilidade pela
   própria integração antes dos dias festivos. *(Sem homologação,
   este passo é mockado: não provado.)*

## Se o ensaio quebrar: reversão

Não improvise rollback. Siga `docs/reversao-go-live.md` (OC-18):
decidir em 5 minutos com responsável nomeado, parar escrita antes de
trocar versão (incluindo consumidores iFood, um por vez), reverter
código/deploy — nunca apagar dados nem rodar SQL de reversão de
migration — e reconciliar Pix, assinatura e pedidos iFood nos
painéis dos provedores antes de reabrir. Backup e restauração:
`docs/backup-e-restauracao.md` (OC-18), com destino externo
criptografado, frequência/retenção e canal de alerta ainda pendentes
de decisão do André.

## Registro do ensaio

Para cada passo: data/hora, quem executou, resultado
(passou / falhou / não provado + motivo), evidência (ID, tela,
horário). Bug encontrado vira reporte separado com reprodução —
este roteiro não autoriza corrigir regra de negócio, schema,
migration nem configuração de produção durante o ensaio.
