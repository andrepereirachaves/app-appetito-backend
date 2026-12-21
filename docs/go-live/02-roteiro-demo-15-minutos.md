# OC-20 — Roteiro de demo de 15 minutos para restaurante fundador (pt-BR)

Demo só com o que estiver funcionando em produção no dia, provado no
ensaio (`01-roteiro-ensaio-go-live.md`). Item não provado não entra
como se funcionasse: entra com a frase honesta indicada, ou sai da
demo. Estado de referência: 21/12/2026 (ver tabela no roteiro de
ensaio). Antes de cada demo, confira a lista "não prometer" contra
o estado do dia — merge novo muda a lista, promessa velha não volta.

Preparação (antes do relógio): restaurante de demonstração com
categoria e produtos reais do segmento do restaurante visitado,
cardápio aberto no celular, painel aberto no notebook, pedido de
teste pronto para avançar. Nunca demonstrar com credencial, chave
ou dado de outro restaurante na tela.

## Minuto a minuto

| Min | Bloco | O que mostrar / dizer |
|---|---|---|
| 0–2 | Problema | "Pedido por WhatsApp solto, cardápio desatualizado e Pix conferido na mão." Perguntar como ele recebe pedidos hoje e anotar a resposta — é o gancho do fechamento. |
| 2–5 | Cardápio e pedido | Abrir o cardápio pelo slug no celular dele, montar um pedido junto. Mostrar que o total é calculado pelo sistema, não digitado. |
| 5–7 | Pix | **Só se o passo 7 do ensaio passou com Pix real.** Mostrar QR Code/copia-e-cola e a confirmação caindo no painel. Se não passou: frase honesta abaixo, sem simular pagamento. |
| 7–10 | Painel/cozinha | O pedido da demo aparece no painel; avançar até concluído mostrando o acompanhamento do cliente. |
| 10–11 | iFood | **Só o que estiver homologado.** Hoje: frase honesta abaixo. Nunca mostrar mock como se fosse pedido real do iFood. |
| 11–12 | Robô de WhatsApp | **Só se a OC-17 provou.** Mensagem ao vivo pedindo o cardápio; link chega uma vez só. Se não provou: frase honesta. |
| 12–13 | Desktop/totem | Desktop abrindo o painel e totem em tela cheia com saída por senha, **no sistema em que foi provado** (hoje: build Linux local; Windows/Mac não provados, instalador não assinado). Se o restaurante usa Windows, dizer isso antes de ele perguntar. |
| 13–14 | Planos | Preços de fundador exibidos no painel, sem comissão por pedido. Assinatura pelo Stripe só é mostrada se o passo 11 do ensaio passou. |
| 14–15 | Fechamento | Piloto de 14 dias (abaixo), próximo passo concreto com data, e o que o piloto **não** inclui (lista abaixo, resumida em voz alta). |

## Frases honestas (usar em vez de esconder o item)

- **Fiscal:** "Nota fiscal e NFC-e ainda não estão no Appetito.
  Entram numa sprint que começa em 28/12/2026; até lá o PDV é não
  fiscal e você emite como emite hoje. Não vou te vender isso como
  pronto."
- **iFood:** "A integração com o iFood está construída nos dois
  modelos — centralizado na nuvem e distribuído no aplicativo local
  — mas a homologação do iFood ainda está pendente. Enquanto ela
  não sai, não prometo pedido do iFood caindo aqui dentro."
- **Pix/assinatura sem credencial provada:** "Pix pelo Mercado Pago
  e assinatura pelo Stripe estão no código, mas ainda não foram
  provados com as credenciais de produção. No piloto, só ligamos
  depois de um teste real de valor pequeno, com você vendo."
- **Instalador:** "O instalador ainda não é assinado, então o
  Windows/Mac pode mostrar um aviso na instalação. A gente instala
  junto, conferindo o checksum, e a assinatura entra quando houver
  receita para o certificado — sem custo escondido para você."
- **Windows/Mac:** "Hoje o build provado é o Linux. Windows e Mac
  estão no pipeline, mas ainda não foram provados; se a sua máquina
  é Windows, o piloto começa pelo painel no navegador."
- **Horário especial/pausa no iFood (fim de ano):** "Horário
  especial e pausa de fim de ano são parametrização sua, e nem
  sempre a integradora enxerga o que foi configurado no Gestor de
  Pedidos. Configure pelo fluxo integrado sempre que disponível —
  eu não prometo que o Appetito enxerga tudo o que está no iFood.
  As praças funcionam normalmente em 24, 25 e 31/12 e 01/01, com
  Entrega Dedicada até 22h em 24 e 31/12."
- **Tela manual/pendente da OC-17:** nomear a tela e dizer
  "isso aqui ainda é manual/pendente" em vez de pular rápido.

## O que NÃO prometer (enquanto estiver pendente)

1. Emissão fiscal/NFC-e (sprint de 28/12/2026; PDV não fiscal).
2. iFood homologado ou pedido iFood real nos dois modos (OC-08B
   mockado; homologação pendente; `merchant_id` depende da OC-16
   backend, bloqueada).
3. Instalador Windows/Mac provado ou assinado (OC-14 parcial sem
   workflow no Actions; OC-15 condicional, nada comprado).
4. Pix real e assinatura Stripe reais sem credenciais novas e
   ensaio com dinheiro pequeno concluído e estornado/cancelado.
5. Mesas/comandas, PDV/caixa e estoque como prontos para vender.
6. Data de repasse do iFood ou horário de logística exibidos pelo
   Appetito, se o painel não mostrar (marcar "não se aplica").
7. Termos/privacidade como revisados juridicamente enquanto houver
   campo `[PENDENTE]` da OC-19.
8. Qualquer tela que a OC-17 marcar como manual ou pendente.

## Piloto de 14 dias e preço de fundador

- Piloto de 14 dias no restaurante, com o escopo **provado no
  ensaio** e a lista de não-promessas acima por escrito.
- Orientação de fim de ano entra no piloto: horário especial e
  pausa pelo fluxo integrado, estoque/disponibilidade atualizados
  pela integração antes de 24/12, e a frase honesta sobre o que a
  integradora não enxerga.
- Preços em hipótese para validar, sem comissão por pedido:
  Essencial R$ 59/mês, Atendimento IA R$ 119/mês, Completo
  R$ 179/mês; meta de 20 restaurantes fundadores no Maranhão.
  **Decisão pendente do André:** baixar o Atendimento IA para
  R$ 99/mês como preço de fundador ou manter R$ 119. O preço dito
  na demo tem de ser o preço exibido no painel e o do Price ID do
  Stripe — se divergirem, a demo não cita preço fechado.
- Fechamento: data de início do piloto, quem configura o cardápio
  junto, e canal de suporte (preencher pelo André).
