# 0011. Permissões por household concedidas pelo super-admin

Status: Aceito

## Contexto

Todo e-mail que a plataforma envia (alertas de queda/retorno em `check_internet_status` e envios de teste em `send_test_alert`, ambos em `backend/homepulse-notification-server/function/main.py`) sai pela **conta Gmail do dono da plataforma**, via `GMAIL_REFRESH_TOKEN`. Até aqui:

- qualquer membro de qualquer household podia cadastrar destinatários arbitrários em `monitor_config/current` e disparar e-mails de teste para qualquer endereço pela conta do dono da plataforma — risco de abuso (spam) e de reputação/bloqueio da conta Gmail;
- um household sem destinatários configurados recebia como fallback o `ALERT_EMAIL` global, que é o e-mail do dono da plataforma — ou seja, a queda da internet de **outro** household chegava para o dono da plataforma, e o próprio household não era avisado.

O Telegram não tem esse problema: cada household usa o token do **próprio** bot.

Recursos futuros que consomem infraestrutura do dono da plataforma (por exemplo, DDNS num domínio dele) precisam do mesmo tipo de controle.

## Decisão

1. Cada household passa a ter um mapa `households/{id}.permissions` (ex.: `{"email_alerts": true}`). **Toda permissão é desligada por padrão**: ausência da chave, valor não booleano ou `false` significam "não concedida".
2. Só o super-admin (`SUPER_ADMIN_EMAIL`) altera permissões, pela nova Cloud Function `set-household-permissions` (tela "Todas as residências"). As `firestore.rules` já não dão a membros escrita no documento raiz do household, então essa function é o único escritor.
3. `email_alerts`:
   - sem a permissão, `check_internet_status` descarta todos os destinatários de e-mail do household (Telegram segue normal) e `send_test_alert` responde `403` para o canal `email`;
   - com a permissão, se o household não configurou destinatários, o fallback passa a ser o e-mail do **owner do próprio household** — nunca o do dono da plataforma.
4. O `ALERT_EMAIL` global deixa de ser usado e foi removido do Terraform.
5. A tela de Configurações esconde a seção de e-mail quando o household não tem a permissão e explica como obtê-la. Isso é só UX; a regra vale no backend.

## Alternativas consideradas

- **Permissão por membro em vez de por household** — os alertas são uma configuração do household (um único `monitor_config`), então a permissão por membro não teria onde ser aplicada no envio automático. Descartado.
- **Liberar e-mail por padrão e permitir bloquear** — mantém o risco aberto para todo household novo até alguém lembrar de bloquear. Descartado: o padrão seguro é desligado.
- **Guardar as permissões em `monitor_config/current`** — esse documento é editável por qualquer membro (`firestore.rules`), então o próprio household poderia se conceder a permissão. Descartado.

## Consequências

- Após o deploy, **nenhum household envia e-mail até o super-admin ligar a permissão**, inclusive o household do próprio dono da plataforma. Ligar a permissão do próprio household é o primeiro passo depois do deploy.
- O check passa a ler as permissões do documento do household que já vinha na listagem de households ativos: nenhuma leitura extra por minuto. O fallback para o owner custa uma leitura em `members`, e só quando há permissão e nenhum destinatário configurado.
- Novas permissões (ex.: `ddns`) entram no mesmo mapa, só adicionando a chave em `_VALID_PERMISSIONS` e na tela de admin.
