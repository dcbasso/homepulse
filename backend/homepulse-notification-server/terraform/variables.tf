# ---------------------------------------------------------------------------
# Input variables
#
# Values are supplied via terraform.tfvars (gitignored).
# See terraform.tfvars.example for a template.
# ---------------------------------------------------------------------------

variable "project_id" {
  type        = string
  description = "GCP project ID (e.g. REDACTED_PROJECT_ID)"
}

variable "region" {
  type        = string
  default     = "southamerica-east1"
  description = "GCP region for Cloud Function and Cloud Scheduler"
}

variable "whoami_region" {
  type        = string
  default     = "us-central1"
  description = "GCP region for the whoami function. Must be a region that supports Cloud Run domain mappings (southamerica-east1 does not), since this function is exposed under a custom domain."
}

variable "sa_email" {
  type        = string
  description = "Service Account email created during pre-requisites setup"
}

variable "max_minutes_without_data" {
  type        = number
  default     = 5
  description = "Minutes without a Firestore document before an alert is triggered"
}

variable "firestore_database" {
  type        = string
  default     = "speedtest-monitordb-one"
  description = "Name of the Firestore database used by the client and this function (not the project's \"(default)\" database)"
}

variable "super_admin_email" {
  type        = string
  description = "Email of the single platform-wide super-admin allowed to call list-households and see every household's account-level metadata (name, status, owner email) — never their private data."
}

# ---------------------------------------------------------------------------
# Dynamic DNS (ADR 0012) — all optional; DDNS stays off with the defaults.
# ---------------------------------------------------------------------------

variable "ddns_provider" {
  type        = string
  default     = "none"
  description = "DNS provider for per-household hostnames: \"none\" (DDNS disabled, nothing deployed), \"cloudflare\" (needs the cloudflare-api-token secret) or \"gcp\" (Cloud DNS)."

  validation {
    condition     = contains(["none", "cloudflare", "gcp"], var.ddns_provider)
    error_message = "ddns_provider must be one of: \"none\", \"cloudflare\" or \"gcp\"."
  }
}

variable "ddns_base_domain" {
  type        = string
  default     = ""
  description = "Domain under which households get <subdomain>.<ddns_base_domain> (e.g. \"example.com\"). Required when ddns_provider is not \"none\"."
}

variable "ddns_cloudflare_zone_id" {
  type        = string
  default     = ""
  description = "Cloudflare zone ID of ddns_base_domain (ddns_provider = \"cloudflare\")."
}

variable "ddns_cloudflare_proxied" {
  type        = bool
  default     = false
  description = "Whether Cloudflare proxies DDNS records (orange cloud). Keep false for non-HTTP services such as VPNs."
}

variable "ddns_gcp_managed_zone" {
  type        = string
  default     = ""
  description = "Cloud DNS managed zone name of ddns_base_domain (ddns_provider = \"gcp\")."
}

variable "ddns_ttl" {
  type        = number
  default     = 300
  description = "TTL, in seconds, of DDNS records (clamped to 60..86400 by the function)."
}

variable "ddns_interval_minutes" {
  type        = number
  default     = 30
  description = "Default for how often the client checks its public IP for DDNS, used until a household picks its own interval on the DDNS screen. One of 5, 10, 15, 20, 25, 30, 40, 50, 60, 90, 120, 180, 240, 300, 360, 420, 480, 540, 600, 660, 720."

  validation {
    condition     = contains([5, 10, 15, 20, 25, 30, 40, 50, 60, 90, 120, 180, 240, 300, 360, 420, 480, 540, 600, 660, 720], var.ddns_interval_minutes)
    error_message = "ddns_interval_minutes must be one of 5, 10, 15, 20, 25, 30, 40, 50, 60, 90, 120, 180, 240, 300, 360, 420, 480, 540, 600, 660, 720."
  }
}

variable "ddns_reserved_subdomains" {
  type        = list(string)
  default     = []
  description = "Extra labels households may not claim (e.g. hostnames you already use), on top of the built-in list (www, mail, api, admin, ...). The super-admin is exempt."
}

