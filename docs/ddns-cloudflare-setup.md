# DDNS with Cloudflare — Setup Guide

How to turn on per-household Dynamic DNS ([ADR 0012](adr/0012-ddns-por-household.md))
with Cloudflare as the DNS provider. Do this once per deployment; afterwards
households only pick a hostname in the web app.

Once set up, each household gets `<name>.<your-domain>` pointing at its home
public IP (A and AAAA records). The client follows the IP the heartbeat
already resolves every minute and records use a 60-second TTL, so the
hostname follows an IP change within about 2 minutes (users are told "within
5 minutes").

## Prerequisites

- A domain you control at a registrar (e.g. registro.br), used **only** for
  DDNS hostnames, or one whose DNS you are happy to move to Cloudflare.
- A Cloudflare account (the Free plan is enough).
- `gcloud` authenticated against the HomePulse GCP project, and the Terraform
  setup from [backend/homepulse-notification-server/terraform/](../backend/homepulse-notification-server/terraform/).

## 1. Add the domain to Cloudflare

1. In the Cloudflare dashboard, **Add a domain**, enter the apex domain
   (e.g. `example.com`) and choose the **Free** plan.
2. Cloudflare shows two nameservers (e.g. `xxx.ns.cloudflare.com`). At your
   registrar, replace the domain's DNS servers with those two.
   - On registro.br: domain → **DNS** → **Alterar servidores DNS**. The
     change shows "em transição" for a while (about 20 minutes in practice).
3. Wait until the zone's status in Cloudflare is **Active**. Check from a
   terminal:

   ```bash
   dig +short NS example.com
   ```

   It must list the two Cloudflare nameservers.

4. On the zone's **Overview** page, copy the **Zone ID** (right column, "API"
   section). You need it in step 4.

## 2. Create a scoped API token

In Cloudflare: **My Profile → API Tokens → Create Token → Custom token**.

| Field | Value |
|---|---|
| Permissions | **Zone → DNS → Edit** (nothing else) |
| Zone Resources | **Include → Specific zone → `example.com`** |

Create it and copy the token — Cloudflare shows it only once.

The token can only edit DNS records of that one zone. Its "verify" call
(`/user/tokens/verify`) works, but zone-level calls such as
`activation_check` return error 9109 (unauthorized) — that is expected and
harmless.

## 3. Store the token in Secret Manager

Run this **on your own machine** (where `gcloud` is logged in), never on the
client host. `read -s` keeps the token off the screen and out of the shell
history.

```bash
PROJECT_ID=your-gcp-project-id
SA=your-functions-service-account@your-gcp-project-id.iam.gserviceaccount.com

# Create the secret (skip if it already exists).
gcloud secrets create cloudflare-api-token \
  --project="$PROJECT_ID" --replication-policy=automatic

# Add the token as a new version (paste it, then press Enter).
read -s CF_TOKEN
printf '%s' "$CF_TOKEN" | gcloud secrets versions add cloudflare-api-token \
  --project="$PROJECT_ID" --data-file=-
unset CF_TOKEN

# Let the Cloud Functions' service account read it. Access is granted per
# secret, not project-wide: without this the deploy fails with
# "Permission denied on secret".
gcloud secrets add-iam-policy-binding cloudflare-api-token \
  --project="$PROJECT_ID" \
  --member="serviceAccount:$SA" \
  --role=roles/secretmanager.secretAccessor
```

Pasted the wrong value? Just run the `read -s` / `versions add` lines again:
the newest version wins. Optionally disable the bad one with
`gcloud secrets versions disable <n> --secret=cloudflare-api-token`.

Terraform never manages the token's value (see `terraform/secrets.tf`).

## 4. Configure Terraform and deploy

Add to `backend/homepulse-notification-server/terraform/terraform.tfvars`
(gitignored):

```hcl
# Dynamic DNS (ADR 0012)
ddns_provider           = "cloudflare"
ddns_base_domain        = "example.com"
ddns_cloudflare_zone_id = "<zone id from step 1>"

# Optional
# ddns_reserved_subdomains = ["home", "nas"] # labels households may not claim
# ddns_ttl                 = 60              # record TTL in seconds (default 60)
```

Then:

```bash
cd backend/homepulse-notification-server/terraform
terraform apply
terraform output update_ddns_url
```

## 5. Point the web app at the function

Set `ddnsFunctionUrl` to the `update_ddns_url` output in both
`frontend/homepulse-web/src/environments/environment.ts` and
`environment.prod.ts` (gitignored; see the `*.example.ts` files), then build
and deploy Hosting:

```bash
cd frontend/homepulse-web
npx ng build --configuration production
firebase deploy --only hosting
```

## 6. Enable DDNS for a household

1. As super-admin, open **Residências** and grant the **DDNS** permission to
   the household.
2. An owner/admin of that household opens the **DDNS** screen and saves a
   hostname. On the first save the record points at the browser's IP; the
   client learns about the new hostname when it re-reads its configuration
   (every hour) and then corrects it to the home IP — so allow up to 1 hour.
   Restarting the client service applies it immediately.
3. On the client host, add to `/etc/homepulse-client/config.json` and restart
   the service:

   ```json
   "ddns": {
     "enabled": true,
     "update_url": "<update_ddns_url>"
   }
   ```

## 7. Verify

```bash
dig +short A    myhome.example.com @1.1.1.1
dig +short AAAA myhome.example.com @1.1.1.1
```

The A record must match the home's public IPv4. The AAAA record points at the
**client host's** own IPv6 (IPv6 has no NAT), so inbound IPv6 traffic also
depends on the router's IPv6 firewall.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `terraform apply` fails with permission denied on `cloudflare-api-token` | The service account lacks `secretAccessor` on that secret — run the binding in step 3, then `terraform apply` again. |
| `gcloud secrets create` says the secret already exists | Skip it and only add a new version. |
| DDNS screen says DDNS is not configured | `ddns_provider`/`ddns_base_domain` missing in tfvars, or `ddnsFunctionUrl` missing in the frontend environment. |
| Function returns 502 | Cloudflare rejected the call: check the token's permissions/zone and the Zone ID. |
| Records never change | Household lacks the DDNS permission, no hostname saved yet, or the client's `ddns` block is missing. |

Cloudflare may add default records when the zone is created (e.g. a null MX
`0 .` and SPF `v=spf1 -all` copied from registro.br). They are harmless for a
DDNS-only domain.
