# 0012. DDNS por household

Status: Aceito

## Contexto

Quem monitora a internet de casa muitas vezes também quer acessar a casa de fora (VPN, NAS, câmeras), e o IP residencial muda. O client Rust já descobre o IP público a cada heartbeat, então ele pode manter um hostname apontando para esse IP (DNS dinâmico).

Esse recurso já existia no repositório `homepulse-gcp`, mas desenhado para o modelo antigo (um usuário mestre e sub-usuários, um token DDNS próprio por usuário, e as credenciais do provedor DNS guardadas no Firestore e editáveis pela tela). No modelo atual de households ([ADR 0002](0002-multi-tenancy-particionada-por-household-em-projeto-gcp-unico.md)) ele precisa ser adaptado.

Os hostnames ficam no domínio do dono da plataforma, então o recurso precisa ser liberado caso a caso ([ADR 0011](0011-permissoes-por-household-concedidas-pelo-super-admin.md)).

## Decisão

1. **Um hostname por household**, `<subdomínio>.<domínio base>`, com registros A e/ou AAAA. Só households com a permissão `ddns` usam o recurso; a permissão é concedida pelo super-admin na tela "Todas as residências".
2. **Sem credencial nova no client**: o client autentica no `update-ddns` com a mesma API key de ingest do household (`Authorization: ApiKey ...`, [ADR 0010](0010-rotacao-e-revogacao-de-api-keys-do-client.md)). O client só informa IPs; ele não consegue trocar o hostname.
3. **Na tela**, owner/admin escolhem, trocam ou removem o hostname; qualquer membro vê o status, o trecho de configuração do client e o histórico (Firebase ID token + membership, como no [ADR 0008](0008-autenticacao-por-household-em-todos-os-endpoints-da-api.md)).
4. **Provedor e credenciais são configuração de deploy**, não dado do Firestore: `ddns_provider` (`none`, `cloudflare` ou `gcp`), domínio base, zona etc. vêm do Terraform; o token da Cloudflare vem do Secret Manager (`cloudflare-api-token`). Com o padrão `none`, nada é criado.
5. **Unicidade global** do subdomínio via documentos `ddns_subdomains/{subdomínio}` criados com `create()` (falha atômica se já existir). Rótulos reservados (lista embutida + `ddns_reserved_subdomains`) não podem ser usados por households; o super-admin é isento.
6. **Escrita só quando muda**: o client compara o IP atual com o último sincronizado e só chama o servidor quando difere; o servidor ainda compara com o valor no DNS antes de escrever. O DDNS não tem intervalo próprio (revisado em 2026-12-22): o client reaproveita os IPs que o heartbeat já descobre a cada minuto, então uma troca de IP é percebida em até 1 minuto, sem consultas de IP a mais. Com o TTL padrão de 60 s (`ddns_ttl`), o hostname segue o novo IP em cerca de 2 minutos; para o usuário, comunicamos "em até 5 minutos", deixando folga para falhas de rede ou de provedor. Uma escolha de intervalo por household chegou a existir e foi removida: como a verificação é gratuita e a escrita só acontece quando o IP muda, intervalos longos não economizavam nada e só atrasavam a atualização. Para clients 0.2.0/0.2.1, que ainda têm ciclo próprio, o servidor informa `interval_minutes` fixo em 5. O client relê a configuração do servidor (habilitado, hostname) a cada 1 hora.
7. **Limpeza**: remover o hostname, ou o super-admin revogar a permissão `ddns`, apaga os registros DNS, a reserva, o registro e o histórico, para nenhum hostname continuar apontando para um IP que o household pode não ter mais.
8. **Busca de IP com fallback** no client: primeiro Cloudflare (`icanhazip.com`), depois `ipify.org`; só se os dois falharem, o `whoami` da própria plataforma. Vale também para heartbeat e speedtest. *(Revisado em 2026-12-22: a versão original usava o `whoami` primeiro, por privacidade; ver Alternativas.)*

## Alternativas consideradas

- **Token DDNS separado por household** (como no `homepulse-gcp`) — mais uma credencial para gerar, guardar e rotacionar, sem ganho real: a API key já identifica o household e já tem rotação sem downtime. Descartado.
- **Credenciais do provedor no Firestore, editáveis pela tela** (como no `homepulse-gcp`) — exigiria regras do Firestore específicas para o super-admin e deixaria um segredo legível por qualquer código com acesso ao banco. Descartado em favor do Secret Manager.
- **Um hostname por membro** — os dados de rede (IP, heartbeat) são do household, não do membro. Descartado.
- **`whoami` próprio primeiro** (decisão original deste ADR) — evitava mandar o IP da casa a terceiros, mas cada verificação vira uma invocação paga de Cloud Function. Medido em 2026-12-22: ~3.000 chamadas/dia para **um** household (heartbeat a cada 1 minuto faz 2 chamadas, IPv4 e IPv6), o que esgotaria o free tier (~2 milhões/mês) com cerca de 20 households. O ganho de privacidade é pequeno: `icanhazip`/`ipify` só veem o IP de origem da requisição, como qualquer site acessado da casa. Substituído pela ordem do item 8.

## Consequências

- Ligar o DDNS exige: escolher o provedor no `terraform.tfvars` (e, para Cloudflare, criar o segredo `cloudflare-api-token` com permissão só de DNS na zona), aplicar o Terraform, copiar a URL do `update-ddns` para o frontend e para o `config.json` do client, e conceder a permissão `ddns` ao household.
- Desativar um household (`set-household-status`) não apaga o hostname; para isso é preciso revogar a permissão `ddns`. Fica como melhoria futura fazer as duas coisas juntas.
- Custo: o client relê o status uma vez por hora e só escreve quando o IP muda; a busca de IP usa provedores gratuitos e só recorre ao `whoami` (pago por invocação) quando os dois falham.
- Seguir o heartbeat (1 minuto) não aumenta as consultas de IP: elas já existiam para o heartbeat. Escritas no DNS e no Firestore continuam acontecendo só quando o IP muda; se uma escrita falha, ela é tentada de novo no heartbeat seguinte.
