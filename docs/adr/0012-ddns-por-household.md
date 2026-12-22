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
6. **Escrita só quando muda**: o client compara o IP atual com o último sincronizado e só chama o servidor quando difere; o servidor ainda compara com o valor no DNS antes de escrever. O intervalo de verificação é definido pelo servidor.
7. **Limpeza**: remover o hostname, ou o super-admin revogar a permissão `ddns`, apaga os registros DNS, a reserva, o registro e o histórico, para nenhum hostname continuar apontando para um IP que o household pode não ter mais.
8. **Busca de IP com fallback** no client: primeiro o `whoami` da própria plataforma; só se ele falhar, Cloudflare (`icanhazip.com`) e depois `ipify.org`. Vale também para heartbeat e speedtest.

## Alternativas consideradas

- **Token DDNS separado por household** (como no `homepulse-gcp`) — mais uma credencial para gerar, guardar e rotacionar, sem ganho real: a API key já identifica o household e já tem rotação sem downtime. Descartado.
- **Credenciais do provedor no Firestore, editáveis pela tela** (como no `homepulse-gcp`) — exigiria regras do Firestore específicas para o super-admin e deixaria um segredo legível por qualquer código com acesso ao banco. Descartado em favor do Secret Manager.
- **Um hostname por membro** — os dados de rede (IP, heartbeat) são do household, não do membro. Descartado.
- **Provedores de IP de terceiros primeiro** (ordem do `homepulse-gcp`) — enviaria o IP da casa para terceiros a cada verificação mesmo com o `whoami` próprio funcionando. Descartado.

## Consequências

- Ligar o DDNS exige: escolher o provedor no `terraform.tfvars` (e, para Cloudflare, criar o segredo `cloudflare-api-token` com permissão só de DNS na zona), aplicar o Terraform, copiar a URL do `update-ddns` para o frontend e para o `config.json` do client, e conceder a permissão `ddns` ao household.
- Desativar um household (`set-household-status`) não apaga o hostname; para isso é preciso revogar a permissão `ddns`. Fica como melhoria futura fazer as duas coisas juntas.
- Custo: o client consulta o status a cada 4 verificações e só escreve quando o IP muda, ou seja, poucas leituras por household por hora no intervalo padrão de 30 minutos.
