# ---------------------------------------------------------------------------
# Dynamic DNS (DDNS) per household — ADR 0012
#
# Everything here is off by default (var.ddns_provider = "none"): no
# function, secret or IAM binding is created until a provider is chosen.
#
# Provider settings are deploy-time configuration, never Firestore data, so
# no household can read or change them. The Cloudflare API token lives in
# Secret Manager (secret "cloudflare-api-token", created manually like the
# Gmail secrets — see secrets.tf for why Terraform never manages values).
# ---------------------------------------------------------------------------

locals {
  ddns_enabled    = var.ddns_provider != "none"
  ddns_cloudflare = var.ddns_provider == "cloudflare"

  # Environment shared by every function that touches DNS records:
  # update-ddns, and set-household-permissions (which releases a household's
  # hostname when its `ddns` permission is revoked).
  ddns_environment = {
    DDNS_PROVIDER            = var.ddns_provider
    DDNS_BASE_DOMAIN         = var.ddns_base_domain
    DDNS_TTL                 = tostring(var.ddns_ttl)
    DDNS_INTERVAL_MINUTES    = tostring(var.ddns_interval_minutes)
    DDNS_RESERVED_SUBDOMAINS = join(",", var.ddns_reserved_subdomains)
    CLOUDFLARE_ZONE_ID       = var.ddns_cloudflare_zone_id
    CLOUDFLARE_PROXIED       = tostring(var.ddns_cloudflare_proxied)
    GCP_DNS_MANAGED_ZONE     = var.ddns_gcp_managed_zone
  }
}

# cloudflare-api-token — Cloudflare API token scoped to "Zone.DNS: Edit" on
# the DDNS zone only. Read only when the Cloudflare provider is selected.
data "google_secret_manager_secret" "cloudflare_api_token" {
  count     = local.ddns_cloudflare ? 1 : 0
  secret_id = "cloudflare-api-token"
}

# ---------------------------------------------------------------------------
# Cloud Function (Gen 2) — update-ddns
#
# Called by the Rust client (household ingest API key) to report IP changes,
# and by the SPA's DDNS screen (Firebase ID token of a household member) to
# choose, refresh or release the hostname. IAM allows unauthenticated
# invocation; access control lives in application code (see
# `_authenticate_ddns_caller` and the `ddns` household permission in main.py).
# ---------------------------------------------------------------------------

resource "google_cloudfunctions2_function" "update_ddns" {
  count    = local.ddns_enabled ? 1 : 0
  name     = "update-ddns"
  location = var.region

  labels = local.common_labels

  build_config {
    runtime     = "python312"
    entry_point = "update_ddns"

    source {
      storage_source {
        bucket = google_storage_bucket.function_source.name
        object = google_storage_bucket_object.function_source.name
      }
    }
  }

  service_config {
    available_memory   = "256M"
    timeout_seconds    = 30
    min_instance_count = 0
    max_instance_count = 1

    environment_variables = merge(
      {
        GCP_PROJECT_ID     = var.project_id
        FIRESTORE_DATABASE = var.firestore_database
        SUPER_ADMIN_EMAIL  = var.super_admin_email
      },
      local.ddns_environment,
    )

    dynamic "secret_environment_variables" {
      for_each = local.ddns_cloudflare ? [1] : []
      content {
        key        = "CLOUDFLARE_API_TOKEN"
        project_id = var.project_id
        secret     = data.google_secret_manager_secret.cloudflare_api_token[0].secret_id
        version    = "latest"
      }
    }

    service_account_email = var.sa_email
  }
}

resource "google_cloud_run_service_iam_member" "update_ddns_invoker" {
  count    = local.ddns_enabled ? 1 : 0
  project  = var.project_id
  location = var.region
  service  = google_cloudfunctions2_function.update_ddns[0].name
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# Lets the functions' service account edit Cloud DNS records — only when
# Cloud DNS is the selected provider.
resource "google_project_iam_member" "ddns_gcp_dns_admin" {
  count   = var.ddns_provider == "gcp" ? 1 : 0
  project = var.project_id
  role    = "roles/dns.admin"
  member  = "serviceAccount:${var.sa_email}"
}
