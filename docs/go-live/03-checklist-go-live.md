# OC-20 — Checklist final de go-live do Appetito (pt-BR)

Estado em 21/12/2026, prazo de produção 22/12/2026. Regra: item sem
evidência citada entra como pendente, nunca como pronto. Donos:
**André** (decisão/externo), **Muse** (código/docs/PR), **Terceiro**
(aprovação externa). Quem mergeia na `main` é o André.

## Ordem de merges dos PRs abertos

Respeitar dependência e empilhamento; conferir a base de cada PR
antes de mergear (PR empilhado mergeia depois do PR de baixo).

| # | PR | Branch | Por que nesta ordem |
|---|---|---|---|
| 1 | Painel #11 e Cardápio #6 (OC-19 termos/privacidade) | `feat/termos-privacidade-v2` | Independentes; mas só "no ar" depois de preencher `[PENDENTE]` e revisão jurídica |
| 2 | Desktop #2 e Totem #2 (OC-08B iFood distribuído) | `feat/ifood-distribuido-local-v2` | Base do iFood local; mockado, homologação continua pendente após o merge |
| 3 | Desktop #3 e Totem #3 (OC-14 instaladores) | `feat/instaladores-ci-v2` | Antes da OC-15, que está empilhada sobre ela; workflows do Actions commitados pelo André a partir de `~/workspace/proactivity/oc14-oc15-workflows/` |
| 4 | Desktop #4 e Totem #4 (OC-15 assinatura) | `feat/assinatura-codigo-v2` | Empilhada sobre a OC-14; pipeline condicional, sem comprar certificado |
| 5 | OC-17 ciclo completo (frontends/robô) | a confirmar quando os PRs abrirem | Rodando em paralelo em 21/12/2026; o resultado define o que entra na demo |
| 6 | OC-16 backend | — | **Bloqueada** aguardando confirmação explícita do André; `merchant_id`, pinagem de `requirements.txt` e revisão do núcleo não feitos |
| 7 | OC-20 (estes documentos) | `docs/go-live-demo-v2` | Por último: descreve o estado final dos merges acima |

Já mergeadas e fora desta fila: OC-18 (backend PR #12) e OC-16
frontends (cardápio PR #5, painel PR #10). Fiscal (OC-06/OC-07)
fora até a sprint de 28/12/2026; PDV não fiscal.

## Checklist

| Item | Dono | Estado | Evidência / ressalva |
|---|---|---|---|
| Domínio e HTTPS do núcleo, painel e cardápio | André | Pendente do André | Sem domínio, webhook iFood centralizado não liga e Fase B do ensaio não roda |
| Variáveis de produção configuradas (só pelo nome): `ABANDONED_CART_API_KEY`, `ORDER_TRACKING_SECRET`, `SUPABASE_ANON_KEY`, `PASSWORD_RESET_REDIRECT_URL`, `SESSION_SECRET`, `NEXT_PUBLIC_API_URL` | André | Pendente do André | Nomes conhecidos desde 15/12/2026; valores nunca em documento/chat |
| Tabela `carts_abandoned` criada | Muse/André | Pendente | Pendência registrada em 15/12/2026; confirmar antes de ligar carrinho abandonado |
| Credenciais novas e rotacionadas de Stripe, Supabase e Mercado Pago | André | Pendente do André | Chaves do zip de 15/12/2026 não vão para produção; revogar PAT do Supabase colado no chat |
| Conta recebedora do Pix confirmada (André ou restaurante piloto) | André | Pendente do André | Sem isso, passo 7 do ensaio não roda |
| Planos do Mercado Pago criados e conferidos contra preços do painel | Muse/André | Planos criados e ativos; catálogo no `.env` do núcleo pendente | Preços vigentes desde 24/12/2026: Essencial R$ 77 (250 pedidos/mês no texto, sem enforcement) / Atendimento IA R$ 157 / Completo R$ 257; planos antigos 59/119/179 seguem ativos sem assinantes conhecidos; ninguém cobrado |
| Webhook iFood centralizado ligado só com endpoint HTTPS público | André/Muse | Pendente de terceiro + André | Hoje desativado nos dois aplicativos (esperado); homologação iFood pendente |
| Webhook do distribuído desligado; polling local; um consumidor por loja | Muse | Pronto em código mockado | OC-08B PR desktop #2 / totem #2; não provado com iFood real |
| `merchant_id` no status iFood, pinagem `requirements.txt`, revisão do núcleo | Muse | **Bloqueado** | OC-16 backend aguardando confirmação explícita do André |
| Backup e monitoramento OC-18 ligados; restauração testada | André/Muse | Parcial | Mergeado (PR #12) e desligado sem configuração; destino externo criptografado, custódia da chave, frequência/retenção, canal de alerta e plano Supabase pendentes de decisão; restauração não evidenciada |
| Instaladores OC-14 publicados Windows/Linux/Mac | André/Muse | Parcial | Build Linux local OK; workflow Actions não enviado (permissão `workflows`), arquivos em `~/workspace/proactivity/oc14-oc15-workflows/`; Windows/Mac não provados |
| Assinatura OC-15 ou aviso de instalador não assinado | André | Parcial | Pipeline condicional (PR #4/#4 empilhados); nada comprado; aviso + checksum SHA-256 + instalação guiada é o plano honesto para 22/12 |
| Termos e privacidade OC-19 no ar | André | Pendente do André | PR painel #11 / cardápio #6; campos `[PENDENTE]`, revisão jurídica e E2E (não rodado por rede) pendentes |
| Ensaio Fase A executado e registrado | André | Pendente | `01-roteiro-ensaio-go-live.md` |
| Ensaio Fase B (Pix/assinatura reais, teto R$ 70, estorno/cancelamento) | André | Pendente do André | Só com credenciais novas, Price IDs e domínio |
| Suporte: canal, horário e quem responde no piloto | André | Pendente do André | Preencher antes da primeira demo |
| Reversão (rollback) | André/Muse | Pronto como roteiro | `docs/reversao-go-live.md` (OC-18): parar escrita/consumidores iFood, reverter código/deploy, reconciliar Pix/assinatura/iFood antes de reabrir; marcadores de hospedagem a preencher |
| Quem decide subir ou adiar | André | Pronto | André decide e mergeia; Muse recomenda com evidência |
| Fiscal/NFC-e | André | Fora do go-live | Sprint de 28/12/2026; PDV não fiscal; não prometer |

## Adendo iFood fim de ano no checklist

Fonte: e-mail do iFood Developer de 18/12/2026. Praças normais em
24, 25 e 31/12/2026 e 01/01/2027.

| Item | Dono | Estado | Evidência / ressalva |
|---|---|---|---|
| Horários especiais 24/25/31/12 e 01/01 enviados pela integração, nos dois modos | Muse/André | Não provado | Sem homologação; conferir no ensaio mockado e de novo com iFood real |
| Automação de pausa não sobrescreve configuração manual do restaurante | Muse | Não provado | Se existir e não provar respeito à pausa manual, fica desligada no go-live |
| Frase honesta de horário/pausa na demo e no piloto | Muse | Pronto | `02-roteiro-demo-15-minutos.md` |
| Logística: Sob Demanda completa; Entrega Dedicada até 22h em 24/31/12, normal 07h–03h em 25/12 e 01/01 | André | Não se aplica / a confirmar | Só se a solução exibir logística; exibição não confirmada — preencher pelo André |
| Repasse: semanal 23 e 30/12; diária 24–25/12 em 28/12 e 31/12–01/01 em 04/01 | André | Não se aplica / a confirmar | Só se o painel mostrar previsão; não prometer data sem exibição conferida |
| Pausar/reativar item pela integração e conferir no iFood | André/Muse | Não provado | Mockado sem homologação; reforçar estoque/disponibilidade com o piloto antes de 24/12 |

## Produção parcial honesta (o que pode subir em 22/12)

Sobe o que o ensaio provar: cadastro, confirmação de e-mail, login,
onboarding, cardápio por slug, pedido com valor recalculado no
servidor e painel/cozinha até concluído — e, somente com o externo
pronto e Fase B aprovada, Pix real e assinatura Stripe. Desktop/
totem entram como build Linux provado e instalador não assinado com
checksum e instalação guiada; Windows/Mac só depois de provados.
iFood entra como integração construída aguardando homologação, com
um consumidor por loja. Fiscal não entra.

## Campos que só o André pode preencher

1. Domínio de produção e onde cada serviço roda (núcleo, painel,
   cardápio, robô) — destrava HTTPS e webhook iFood centralizado.
2. Conta recebedora do Pix (dele ou do restaurante piloto) e
   credenciais novas do Mercado Pago.
3. Credenciais novas do Stripe, Price IDs e decisão de preço do
   Mercado Pago (não mais Stripe) e catálogo de planos no `.env` do núcleo.
4. Rotação das chaves expostas (Stripe/Supabase do zip de
   15/12/2026) e revogação do PAT do Supabase.
5. Valores das variáveis de produção (só no ambiente/cofre, nunca
   neste documento) e criação da tabela `carts_abandoned`.
6. Homologação iFood: andamento, credenciais dos aplicativos
   centralizado/distribuído e loja de teste.
7. Commit dos workflows em `~/workspace/proactivity/oc14-oc15-workflows/`
   e decisão de assinatura de código (comprar certificado ou subir
   não assinado com aviso).
8. Campos `[PENDENTE]` de termos/privacidade e revisão jurídica.
9. Backup: destino externo criptografado, custódia da chave,
   frequência/retenção, canal de alerta e plano do Supabase.
10. Canal e horário de suporte do piloto; confirmação se o painel
    exibe logística/repasse do iFood (itens "não se aplica").
11. Confirmação explícita para destravar a OC-16 backend.
