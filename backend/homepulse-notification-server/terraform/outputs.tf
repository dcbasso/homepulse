# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------

output "whoami_url" {
  description = "Public URL of the whoami Cloud Function. Copy into the Rust client's config.json under heartbeat.whoami_url."
  value       = google_cloudfunctions2_function.whoami.service_config[0].uri
}

output "ingest_heartbeat_url" {
  description = "Public URL of the ingest-heartbeat Cloud Function. Copy into the Rust client's config.json ingest settings (Fase 3)."
  value       = google_cloudfunctions2_function.ingest_heartbeat.service_config[0].uri
}

output "ingest_speedtest_url" {
  description = "Public URL of the ingest-speedtest Cloud Function. Copy into the Rust client's config.json ingest settings (Fase 3)."
  value       = google_cloudfunctions2_function.ingest_speedtest.service_config[0].uri
}

output "send_invite_email_url" {
  description = "Public URL of the send-invite-email Cloud Function. Copy into the frontend's environment.ts/environment.prod.ts as inviteFunctionUrl."
  value       = google_cloudfunctions2_function.send_invite_email.service_config[0].uri
}

output "issue_api_key_url" {
  description = "Public URL of the issue-api-key Cloud Function. Copy into the frontend's environment.ts/environment.prod.ts as issueApiKeyFunctionUrl."
  value       = google_cloudfunctions2_function.issue_api_key.service_config[0].uri
}

output "list_households_url" {
  description = "Public URL of the list-households Cloud Function. Copy into the frontend's environment.ts/environment.prod.ts as listHouseholdsFunctionUrl."
  value       = google_cloudfunctions2_function.list_households.service_config[0].uri
}

output "set_household_status_url" {
  description = "Public URL of the set-household-status Cloud Function. Copy into the frontend's environment.ts/environment.prod.ts as setHouseholdStatusFunctionUrl."
  value       = google_cloudfunctions2_function.set_household_status.service_config[0].uri
}

output "set_household_permissions_url" {
  description = "Public URL of the set-household-permissions Cloud Function. Copy into the frontend's environment.ts/environment.prod.ts as setHouseholdPermissionsFunctionUrl."
  value       = google_cloudfunctions2_function.set_household_permissions.service_config[0].uri
}

output "update_ddns_url" {
  description = "Public URL of the update-ddns Cloud Function (null while ddns_provider is \"none\"). Copy into the frontend's environment.ts/environment.prod.ts as ddnsFunctionUrl and into the client's config.json as ddns.update_url."
  value       = local.ddns_enabled ? google_cloudfunctions2_function.update_ddns[0].service_config[0].uri : null
}

