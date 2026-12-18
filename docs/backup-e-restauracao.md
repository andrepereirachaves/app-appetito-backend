# Backup e restauração — Appetito (pt-BR)

Roteiro operacional da OC-18 para preservar e restaurar os dados do Appetito
sem colocar credenciais no repositório. O núcleo (`app-appetito-backend`) é o
único que acessa o Supabase; nenhum frontend recebe `service_role`.

## 1. Pendências que dependem do André/Muse

Os valores abaixo **não** estão definidos e não foram inventados neste
roteiro. Até a decisão, os comandos usam marcadores entre `<...>` e nomes de
variáveis de ambiente; os valores reais ficam somente no cofre de segredos
indicado pelo André.

| Pendência | Decisão necessária | Marcador usado aqui |
|---|---|---|
| Hospedagem e domínio de produção | onde o núcleo e os frontends rodam, domínio público e método de deploy | `<HOST_DO_BACKEND>`, `<COMANDO_DE_DEPLOY>` |
| Plano/backups gerenciados do Supabase | se o plano contratado já oferece backup automático/PITR e qual a janela | confirmar no painel do Supabase; não assumir PITR |
| Destino fora do provedor principal | onde guardar os dumps fora do Supabase (outra conta/almacenamento/offline), com controle de acesso e retenção | `<DESTINO_FORA_DO_PROVEDOR>` |
| Criptografia do backup | ferramenta e chave de criptografia em repouso; custódia da chave | `<BACKUP_ENCRYPTION_KEY>`, `<FERRAMENTA_DE_CRIPTOGRAFIA>` |
| Aprovação de frequência/retenção | confirmar a proposta da seção 3 (ou ajustar) | — |
| Credenciais de backup | usuário de banco com permissão de leitura para dump e credencial do destino, guardados no cofre | `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD`, `BACKUP_STORAGE_*` |
| Canal de alerta do monitoramento | webhook interno ou conta SMTP de envio e destinatários | `MONITORING_*` (ver README) |

Nunca grave senhas, chaves, tokens ou strings de conexão completas em arquivo
versionado, print, log ou chat. O `.env` de produção fica apenas no ambiente
ou no cofre de segredos do provedor de hospedagem.

## 2. O que entra no backup

1. **Banco Supabase (PostgreSQL)**
   - Schema `public` com tabelas, dados, sequências, índices, funções, views,
     triggers e políticas de RLS (incluindo `restaurants`, `users`, `products`,
     `categories`, `orders`, `order_items`, `external_events`,
     `payment_charges`, `payment_refunds`, `restaurant_subscriptions`,
     `subscription_invoices`, `ifood_restaurant_settings` e
     `ifood_order_actions`).
   - Schema de autenticação usado pelo Supabase Auth (`auth`), pois contém os
     usuários que fazem login pelo núcleo; se o plano do Supabase já cobrir
     esse schema com backup gerenciado, registre a decisão e mantenha o dump
     lógico como cópia extra.
   - Histórico de migrations do Supabase (`supabase_migrations`), quando
     acessível pelo usuário de backup.
   - **Não** há bucket de arquivos de aplicação neste backend; se algum
     serviço externo passar a usar Storage do Supabase, incluir o bucket no
     mesmo plano de backup antes de produção.
2. **Migrations e código**
   - `supabase/migrations/*.sql` versionadas no Git deste repositório.
   - Código, `Dockerfile`, `docker-compose.yml`, `requirements.txt`, `.env.example`
     e `docs/`: recuperáveis pelo commit/tag da release. Guarde também o hash
     do commit e a tag da release junto de cada backup do banco.
3. **Arquivos de configuração sem segredos**
   - Arquivos de proxy reverso, regras de DNS e descrições de variáveis
     (somente nomes e valores não sensíveis como `PORT`, `LOG_LEVEL`,
     `ALLOWED_ORIGINS`, `APP_ENV`).
   - **Segredos não entram no dump nem em arquivo de configuração**: são
     copiados/guardados separadamente no cofre de segredos pelo responsável
     (André), apenas com os nomes das variáveis (ex.: `SUPABASE_URL`,
     `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_ANON_KEY`,
     `MERCADO_PAGO_ACCESS_TOKEN`, `MERCADO_PAGO_WEBHOOK_SECRET`,
     `PIX_WEBHOOK_URL`, `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`,
     `STRIPE_SUBSCRIPTION_PLANS_JSON`, `IFOOD_CLIENT_ID`,
     `IFOOD_CLIENT_SECRET`, `META_WEBHOOK_SECRET`, `META_VERIFY_TOKEN`,
     `TELEGRAM_WEBHOOK_SECRET`, `TELEGRAM_BOT_TOKEN`,
     `WHATSAPP_WEBHOOK_SECRET`, `WHATSAPP_INSTANCE_ID`,
     `WHATSAPP_INSTANCE_TOKEN`, `UBEREATS_WEBHOOK_SECRET`,
     `ABANDONED_CART_API_KEY`, `ORDER_TRACKING_SECRET`, `ROBO_API_KEY`,
     `INTEGRATIONS_HEALTH_API_KEY` e as `MONITORING_*` sensíveis). Se um
     segredo for perdido, gere um novo e atualize o ambiente; não o recupere
     de backup comum.

## 3. Frequência e retenção (proposta sujeita a aprovação)

| Item | Frequência | Retenção proposta |
|---|---|---|
| Dump lógico completo do banco | 1x por dia (horário de baixo movimento, ex.: 02:00 America/Sao_Paulo) | 7 diários |
| Dump extra antes de deploy que aplique migration | manual, antes de cada migration em produção (somente após aprovação) | 4 semanais + o dump pré-migration até estabilizar |
| Cópia semanal consolidada | 1x por semana | 4 semanais |
| Cópia mensal | 1x por mês | 3 mensais |
| Teste de restauração em ambiente descartável | 1x por mês e após mudança de schema | registrar resultado e data |
| PITR/backup gerenciado | depende do plano Supabase (pendência do André) | conforme contrato |

Regras: todo dump deve ser verificado (`pg_restore --list` ou equivalente)
antes de ser considerado válido; o checksum SHA-256 é registrado junto do
arquivo e conferido na restauração.

## 4. Onde guardar (fora do provedor principal)

- Destino: `<DESTINO_FORA_DO_PROVEDOR>` — **pendência do André**; deve ser
  uma conta/local diferente da conta principal do banco e não acessível pelas
  mesmas credenciais da aplicação.
- Criptografe o dump **antes** de sair do host usando
  `<FERRAMENTA_DE_CRIPTOGRAFIA>` e `<BACKUP_ENCRYPTION_KEY>` obtida do cofre;
  a chave nunca fica junto do arquivo.
- Controle de acesso: credencial dedicada `BACKUP_STORAGE_*` no cofre, com
  menor privilégio, MFA quando disponível e trilha de auditoria.
- Retenção no destino com expiração/limpeza automática alinhada à tabela da
  seção 3; mantenha pelo menos uma cópia em mídia/local separado se o André
  exigir defesa contra perda da conta do destino.
- Nunca guarde backups em repositório Git, pasta pública, e-mail ou chat.

## 5. Como gerar o backup (executável)

Pré-requisitos: cliente PostgreSQL compatível com a versão do servidor
(`pg_dump`/`pg_restore`) e acesso ao cofre de segredos. Carregue os valores do
cofre no shell sem imprimir o conteúdo:

```bash
# Valores obtidos do cofre/secret manager pelo operador; nunca fixe no código.
export PGHOST="<HOST_DO_BANCO_SUPABASE>"
export PGPORT="5432"
export PGDATABASE="postgres"
export PGUSER="<USUARIO_DEDICADO_DE_BACKUP>"
export PGPASSWORD="<SENHA_DO_COFRE>"

STAMP="$(date -u +%Y%m%d-%H%M%S)"
COMMIT="$(git rev-parse --short HEAD)"
BACKUP_DIR="/tmp/appetito-backup-${STAMP}"
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

# 1) Dump lógico do banco em formato custom (preserva RLS/grants; sem dono).
pg_dump --format=custom --no-owner --file="${BACKUP_DIR}/db-${STAMP}.dump"

# 2) Verifica se o dump é legível e registra o checksum.
pg_restore --list "${BACKUP_DIR}/db-${STAMP}.dump" > "${BACKUP_DIR}/db-${STAMP}.list"
sha256sum "${BACKUP_DIR}/db-${STAMP}.dump" > "${BACKUP_DIR}/db-${STAMP}.dump.sha256"

# 3) Guarda os arquivos de configuração sem segredos (o .env não entra).
git archive --format=tar.gz -o "${BACKUP_DIR}/config-${COMMIT}.tar.gz" HEAD

# 4) Criptografa antes de enviar/guardar (adapte à ferramenta aprovada).
#    Exemplo com age; se usar gpg/outra ferramenta, mantenha o mesmo princípio:
#    chave pública/recipiente no cofre e nunca junto do arquivo.
age -r "$BACKUP_ENCRYPTION_RECIPIENT" -o "${BACKUP_DIR}/db-${STAMP}.dump.age" \
  "${BACKUP_DIR}/db-${STAMP}.dump"
sha256sum "${BACKUP_DIR}/db-${STAMP}.dump.age" >> "${BACKUP_DIR}/SHA256SUMS"

# 5) Envia ao destino fora do provedor usando a credencial BACKUP_STORAGE_* do cofre.
#    O comando concreto depende do destino escolhido pelo André (pendência).
<COMANDO_DE_ENVIO_PARA_DESTINO_FORA_DO_PROVEDOR> \
  "${BACKUP_DIR}/db-${STAMP}.dump.age" "${BACKUP_DIR}/db-${STAMP}.dump.sha256" \
  "${BACKUP_DIR}/config-${COMMIT}.tar.gz" "${BACKUP_DIR}/SHA256SUMS"

# 6) Apaga a cópia local não criptografada e limpa variáveis sensíveis.
shred -u "${BACKUP_DIR}/db-${STAMP}.dump" 2>/dev/null || rm -f "${BACKUP_DIR}/db-${STAMP}.dump"
unset PGPASSWORD
```

Se o dump completo do banco não for permitido pelo plano/usuário de backup,
gere dumps separados por schema (`--schema=public`, `--schema=auth` e, se
existir, `--schema=supabase_migrations`) e registre no mesmo checksum. Não
use `--no-privileges`, pois os grants de `service_role` e o bloqueio de
`anon`/`authenticated` fazem parte da segurança.

## 6. Restauração passo a passo

1. **Declare incidente e congele escritas.** Avise o responsável, ative modo
   de manutenção, pare o núcleo (`docker compose stop cardapio_digital` ou o
   comando de deploy equivalente), pare o robô e os consumidores iFood conforme
   o roteiro de reversão (`docs/reversao-go-live.md`). Não deixe dois núcleos
   escrevendo no banco restaurado.
2. **Selecione e valide o backup.** Baixe do `<DESTINO_FORA_DO_PROVEDOR>` o
   dump mais recente cujo checksum confere, decripte em diretório temporário
   protegido (`chmod 700`) e rode `pg_restore --list` novamente.
3. **Prepare o banco de destino.** Para produção, crie/aponte um projeto
   Supabase de destino com a mesma região/plano e extensões necessárias; para
   ensaio, use banco descartável local. O banco de destino deve estar vazio
   ou descartável — **nunca** restaure por cima do banco de produção ativo.
4. **Restaure o dump.** Carregue no shell os `PG*` do destino (valores do
   cofre, nunca impressos) e execute:

   ```bash
   export PGHOST="<HOST_DO_BANCO_DESTINO>"
   export PGPORT="5432"
   export PGDATABASE="postgres"
   export PGUSER="<USUARIO_DE_RESTAURACAO>"
   export PGPASSWORD="<SENHA_DO_COFRE>"

   pg_restore --no-owner --exit-on-error --dbname="$PGDATABASE" \
     "/caminho/seguro/db-<STAMP>.dump"
   ```

   Se o dump foi separado por schema, restaure cada arquivo na ordem:
   `supabase_migrations`, `auth`, `public`. Se o histórico de migrations não
   veio no dump, aplique em ordem os arquivos de `supabase/migrations/` do
   commit registrado no backup usando `psql -v ON_ERROR_STOP=1 -f <arquivo>`,
   somente no banco de destino e somente após revisar quais já estão
   presentes.
5. **Valide antes de abrir o tráfego.**
   - Contagens mínimas e amostras: `restaurants`, `users`, `products`,
     `categories`, `orders`, `external_events`, `payment_charges`,
     `payment_refunds`, `restaurant_subscriptions`.
   - Segurança: RLS habilitado e sem policies abertas em
     `external_events`, `payment_charges`, `payment_refunds` e tabelas de
     assinatura; `anon`/`authenticated` sem acesso a essas tabelas;
     `service_role` com acesso; nenhuma escrita nova em `tenants`.
   - **Papéis do banco:** `anon`, `authenticated` e `service_role`, bem como
     atributos como `BYPASSRLS` do `service_role`, são do cluster e **não**
     vêm no dump lógico. Em projeto Supabase de destino eles já existem como
     no Supabase gerenciado; confirme que o `service_role` consegue ler os
     dados (o teste local mostrou que, sem `BYPASSRLS`, o RLS sem policies
     bloqueia o `service_role`) e que `anon`/`authenticated` recebem
     `permission denied`. Em PostgreSQL comum de ensaio, crie os papéis e
     ajuste `BYPASSRLS` conforme o Supabase.
   - Núcleo apontado para o destino (`SUPABASE_URL`,
     `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_ANON_KEY` do cofre): `GET /health`
     deve responder `{"status":"ok","service":"cardapiodigital"}`; login de
     admin via backend e `GET /internal/integrations/health` com
     `X-Internal-Api-Key` devem funcionar; logs JSON sem erros de schema.
   - **Reconciliação financeira obrigatória:** o dump representa um instante
     passado. Antes de reabrir pagamentos, compare com Mercado Pago/Stripe os
     pedidos Pix e assinaturas posteriores ao backup; não marque como pago sem
     confirmação do provedor e não reenvie estorno/cobrança. Eventos externos
     já recebidos podem ser reentregues com idempotência pelo núcleo.
6. **Abra o tráfego com cuidado.** Atualize o ambiente/cofre se o destino
   mudou, suba o núcleo com o mesmo commit/tag do backup, religue o robô e os
   consumidores iFood na ordem do roteiro de reversão e monitore
   `GET /internal/integrations/health` e os alertas de `MONITORING_*`.
7. **Registre o incidente:** data/hora, backup usado (checksum), tempo de
   restauração, validações executadas e pendências. Se houver suspeita de
   vazamento de segredo, rotacione as chaves no cofre.

## 7. Teste de restauração em ambiente descartável (Docker)

O procedimento abaixo usa Docker local descartável com dados fictícios, sem
tocar em Supabase de produção e sem credenciais reais. O resultado desta
execução fica registrado no fim da seção.

```bash
# 1) Sobe um PostgreSQL descartável (dados fictícios; senha local gerada na hora).
docker run -d --rm --name appetito-restore-test \
  -e POSTGRES_PASSWORD="<VALOR_DESCARTÁVEL_LOCAL>" \
  -p 55432:5432 postgres:15-alpine

# 2) Cria tabela e dados fictícios + aplica as migrations da OC-03/OC-04/OC-10
#    em um banco de teste. Use psql com PGHOST=127.0.0.1 PGPORT=55432.

# 3) Gera o dump, apaga o banco original, restaura o dump e confere as linhas.
pg_dump --format=custom --no-owner -f /tmp/appetito-teste.dump
createdb -h 127.0.0.1 -p 55432 -U postgres appetito_restaurado
pg_restore --no-owner --exit-on-error -h 127.0.0.1 -p 55432 -U postgres \
  -d appetito_restaurado /tmp/appetito-teste.dump
psql -h 127.0.0.1 -p 55432 -U postgres -d appetito_restaurado -c \
  "select count(*) from public.external_events;"

# 4) Remove o container descartável.
docker rm -f appetito-restore-test
```

**Resultado do teste local em 18/12/2026 (executado):** em container
`postgres:15-alpine` descartável local, com papéis `anon`, `authenticated` e
`service_role` criados para o ensaio, foram aplicadas as migrations da OC-03
(`external_events`), OC-04 (`payment_charges`/`payment_refunds`) e OC-10
(`restaurant_subscriptions`/`subscription_invoices`/`subscription_changes`) e
inseridos dados fictícios (2 restaurantes, 2 pedidos, 1 evento externo, 1
cobrança Pix, 1 estorno, 1 assinatura e 1 fatura). O `pg_dump --format=custom
--no-owner` foi validado com `pg_restore --list`, restaurado com sucesso em
banco novo via `pg_restore --no-owner --exit-on-error` e as contagens
restauradas conferiram (2/2/1/1/1/1/1). RLS ficou habilitado nas 6 tabelas
monitoradas, sem policies; `SET ROLE anon` e `SET ROLE authenticated` foram
negados (`permission denied`) nas tabelas fechadas; `SET ROLE service_role`
com `BYPASSRLS` leu os dados restaurados (sem `BYPASSRLS`, o RLS bloqueia o
`service_role`, por isso o atributo do papel precisa ser conferido no
destino). O container descartável foi removido ao final.

**O que ficou fora deste teste local:** restauração completa do projeto
Supabase de produção (schemas gerenciados `auth`/Storage e extensões),
PITR/backup gerenciado dependente do plano, criptografia/upload para o
destino externo e reconciliação real com Mercado Pago/Stripe/iFood — todos
dependem das decisões pendentes do André/Muse e de credenciais que não podem
entrar no repositório.

## 8. O que não pode ser feito no backup/restauração

- Não versionar `.env`, dumps, chaves ou senhas.
- Não aplicar migrations em produção sem aprovação do André/Muse; a OC-18 não
  cria migration nova (o monitoramento somente lê tabelas já existentes).
- Não restaurar dump antigo diretamente sobre produção sem congelar escritas
  e reconciliar pagamentos, assinaturas e pedidos iFood já confirmados.
- Não reutilizar credenciais antigas de backup/zip; produção usa credenciais
  rotacionadas.
