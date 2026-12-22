use crate::config::{Config, DdnsConfig};
use crate::whoami;
use anyhow::{bail, Context, Result};
use reqwest::StatusCode;
use serde::{Deserialize, Serialize};
use std::time::Duration;
use tracing::{error, info, warn};

/// Seconds per minute, to convert server-enforced intervals to [`Duration`]s.
const SECONDS_PER_MINUTE: u64 = 60;

/// Shortest check interval accepted, matching the server's smallest allowed value.
const MIN_INTERVAL_MINUTES: u64 = 5;

/// HTTP timeout in seconds for calls to the `update-ddns` function.
const DDNS_HTTP_TIMEOUT_SECONDS: u64 = 20;

/// Number of check cycles between refreshes of the remote configuration.
const REMOTE_CONFIG_REFRESH_CYCLES: u32 = 4;

/// Remote DDNS status returned by `GET` and `POST /update-ddns`.
///
/// Doubles as the client's remote configuration: the server decides whether
/// DDNS is enabled and how often the client checks its IP.
#[derive(Debug, Deserialize, Clone, Default)]
pub struct RemoteDdnsResponse {
    #[serde(default)]
    pub enabled: bool,
    #[serde(default)]
    pub interval_minutes: Option<u64>,
    #[serde(default)]
    pub fqdn: Option<String>,
    #[serde(default)]
    pub ipv4: Option<String>,
    #[serde(default)]
    pub ipv6: Option<String>,
    #[serde(default)]
    pub status: Option<String>,
}

/// Request body of `POST /update-ddns` when an IP address changes.
#[derive(Debug, Serialize)]
struct DdnsUpdatePayload<'a> {
    action: &'static str,
    ipv4: Option<&'a str>,
    ipv6: Option<&'a str>,
}

/// In-memory synchronization state of the DDNS loop.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DdnsState {
    /// Whether the server allows updates (DDNS configured and permitted).
    pub remote_enabled: bool,
    /// Whether the household already chose a hostname in the web app.
    pub has_hostname: bool,
    pub interval_minutes: u64,
    pub last_synced_v4: Option<String>,
    pub last_synced_v6: Option<String>,
}

impl DdnsState {
    /// Creates the initial state from local defaults, before any server contact.
    ///
    /// # Arguments
    /// * `default_interval_minutes` - Interval used until the server sends one.
    pub fn new(default_interval_minutes: u64) -> Self {
        Self {
            remote_enabled: true,
            has_hostname: true,
            interval_minutes: default_interval_minutes.max(MIN_INTERVAL_MINUTES),
            last_synced_v4: None,
            last_synced_v6: None,
        }
    }

    /// Applies the server's status: enabled flag, interval, hostname and known IPs.
    ///
    /// # Arguments
    /// * `remote` - Response from `GET` or `POST /update-ddns`.
    pub fn apply_remote(&mut self, remote: &RemoteDdnsResponse) {
        self.remote_enabled = remote.enabled;
        self.has_hostname = remote.fqdn.as_deref().is_some_and(|fqdn| !fqdn.is_empty());
        if let Some(interval) = remote.interval_minutes {
            if interval >= MIN_INTERVAL_MINUTES {
                self.interval_minutes = interval;
            }
        }
        if !self.has_hostname {
            self.last_synced_v4 = None;
            self.last_synced_v6 = None;
            return;
        }
        if remote.ipv4.is_some() {
            self.last_synced_v4 = remote.ipv4.clone();
        }
        if remote.ipv6.is_some() {
            self.last_synced_v6 = remote.ipv6.clone();
        }
    }

    /// Marks DDNS as disabled after the server refused access (no permission).
    pub fn disable(&mut self) {
        self.remote_enabled = false;
    }

    /// Returns `true` when at least one resolved IP differs from the last synced value.
    ///
    /// # Arguments
    /// * `ipv4` - Currently resolved IPv4, if any.
    /// * `ipv6` - Currently resolved IPv6, if any.
    pub fn has_ip_changed(&self, ipv4: Option<&str>, ipv6: Option<&str>) -> bool {
        let v4_changed = matches!(ipv4, Some(ip) if self.last_synced_v4.as_deref() != Some(ip));
        let v6_changed = matches!(ipv6, Some(ip) if self.last_synced_v6.as_deref() != Some(ip));
        v4_changed || v6_changed
    }
}

/// Outcome of fetching the remote configuration.
enum RemoteFetch {
    /// The server answered with the household's DDNS status.
    Status(RemoteDdnsResponse),
    /// The server refused access: the household lacks the `ddns` permission.
    Forbidden,
}

/// Runs the Dynamic DNS loop forever when `cfg.ddns` is present and enabled.
///
/// Fetches the server-controlled configuration (`enabled`, `interval_minutes`,
/// hostname), resolves the public IPv4/IPv6 through the fallback chain, and
/// calls `POST /update-ddns` only when an address changed. Authenticates
/// with the household's ingest API key.
///
/// # Arguments
/// * `cfg` - Full application configuration.
pub async fn run_ddns_loop(cfg: Config) {
    let ddns_cfg = match cfg.ddns {
        Some(ref ddns_cfg) if ddns_cfg.enabled => ddns_cfg.clone(),
        _ => {
            info!("DDNS loop disabled in config.");
            return;
        }
    };

    let client = match reqwest::Client::builder()
        .timeout(Duration::from_secs(DDNS_HTTP_TIMEOUT_SECONDS))
        .build()
    {
        Ok(client) => client,
        Err(err) => {
            error!("Failed to build the DDNS HTTP client: {:?}", err);
            return;
        }
    };

    let api_key = cfg.ingest.api_key.as_str();
    let mut state = DdnsState::new(ddns_cfg.default_interval_minutes);
    refresh_remote_config(&client, &ddns_cfg, api_key, &mut state).await;

    let mut cycle: u32 = 0;
    loop {
        if cycle > 0 && cycle.is_multiple_of(REMOTE_CONFIG_REFRESH_CYCLES) {
            refresh_remote_config(&client, &ddns_cfg, api_key, &mut state).await;
        }
        cycle = cycle.wrapping_add(1);

        if !state.remote_enabled {
            info!("DDNS is not enabled for this household on the server; waiting.");
        } else if !state.has_hostname {
            info!("No DDNS hostname chosen yet; pick one in the web app's DDNS screen.");
        } else {
            run_ddns_once(
                &client,
                &ddns_cfg,
                api_key,
                &cfg.heartbeat.whoami_url,
                &mut state,
            )
            .await;
        }

        tokio::time::sleep(Duration::from_secs(
            state.interval_minutes * SECONDS_PER_MINUTE,
        ))
        .await;
    }
}

/// Fetches the remote configuration and applies it to `state`, logging failures.
///
/// # Arguments
/// * `client` - Shared HTTP client.
/// * `ddns_cfg` - DDNS settings (endpoint URL).
/// * `api_key` - Household ingest API key.
/// * `state` - Loop state to update.
async fn refresh_remote_config(
    client: &reqwest::Client,
    ddns_cfg: &DdnsConfig,
    api_key: &str,
    state: &mut DdnsState,
) {
    match fetch_remote_config(client, ddns_cfg, api_key).await {
        Ok(RemoteFetch::Status(remote)) => {
            state.apply_remote(&remote);
            info!(
                "DDNS remote config loaded (enabled={}, interval_minutes={}, fqdn={:?})",
                state.remote_enabled, state.interval_minutes, remote.fqdn
            );
        }
        Ok(RemoteFetch::Forbidden) => {
            state.disable();
            warn!("DDNS is not permitted for this household; ask the platform administrator.");
        }
        Err(err) => warn!("Failed to fetch DDNS remote config: {:?}", err),
    }
}

/// Runs one DDNS check: resolve the public IPs and push them only if changed.
///
/// # Arguments
/// * `client` - Shared HTTP client.
/// * `ddns_cfg` - DDNS settings.
/// * `api_key` - Household ingest API key.
/// * `whoami_url` - Own `whoami` endpoint, first in the IP lookup chain.
/// * `state` - Loop state, updated with the server's answer.
async fn run_ddns_once(
    client: &reqwest::Client,
    ddns_cfg: &DdnsConfig,
    api_key: &str,
    whoami_url: &str,
    state: &mut DdnsState,
) {
    let ipv4 = whoami::fetch_external_ipv4_with_fallbacks(whoami_url, ddns_cfg.ip_retries)
        .await
        .map_err(|err| {
            warn!(
                "DDNS IPv4 resolution failed across all providers: {:?}",
                err
            )
        })
        .ok();
    let ipv6 = whoami::fetch_external_ipv6_with_fallbacks(whoami_url, ddns_cfg.ip_retries)
        .await
        .map_err(|err| {
            warn!(
                "DDNS IPv6 resolution failed across all providers: {:?}",
                err
            )
        })
        .ok();

    if !state.has_ip_changed(ipv4.as_deref(), ipv6.as_deref()) {
        info!(
            "DDNS IPs unchanged (v4={:?}, v6={:?}); skipping server call.",
            ipv4, ipv6
        );
        return;
    }

    match push_ip_update(client, ddns_cfg, api_key, ipv4.as_deref(), ipv6.as_deref()).await {
        Ok(remote) => {
            state.apply_remote(&remote);
            info!(
                "DDNS update completed (status={:?}, fqdn={:?}, v4={:?}, v6={:?})",
                remote.status, remote.fqdn, state.last_synced_v4, state.last_synced_v6
            );
        }
        Err(err) => error!("DDNS update request failed: {:?}", err),
    }
}

/// Fetches the household's DDNS status from `GET /update-ddns`.
///
/// # Errors
/// Returns an error on network failures, unexpected statuses, or invalid JSON.
async fn fetch_remote_config(
    client: &reqwest::Client,
    ddns_cfg: &DdnsConfig,
    api_key: &str,
) -> Result<RemoteFetch> {
    let resp = client
        .get(&ddns_cfg.update_url)
        .header("Authorization", format!("ApiKey {}", api_key))
        .send()
        .await
        .context("Failed to fetch the remote DDNS config")?;

    let status = resp.status();
    if status == StatusCode::FORBIDDEN {
        return Ok(RemoteFetch::Forbidden);
    }
    let body = resp.text().await.unwrap_or_default();
    if !status.is_success() {
        bail!("GET update-ddns returned ({}): {}", status, body);
    }
    let remote = serde_json::from_str(&body).context("Failed to parse the remote DDNS config")?;
    Ok(RemoteFetch::Status(remote))
}

/// Sends new IP addresses to `POST /update-ddns`.
///
/// # Errors
/// Returns an error on network failures, non-2xx statuses, or invalid JSON.
async fn push_ip_update(
    client: &reqwest::Client,
    ddns_cfg: &DdnsConfig,
    api_key: &str,
    ipv4: Option<&str>,
    ipv6: Option<&str>,
) -> Result<RemoteDdnsResponse> {
    let payload = DdnsUpdatePayload {
        action: "update",
        ipv4,
        ipv6,
    };
    let resp = client
        .post(&ddns_cfg.update_url)
        .header("Authorization", format!("ApiKey {}", api_key))
        .json(&payload)
        .send()
        .await
        .context("Failed to send the DDNS IP update")?;

    let status = resp.status();
    let body = resp.text().await.unwrap_or_default();
    if !status.is_success() {
        bail!("POST update-ddns returned ({}): {}", status, body);
    }
    serde_json::from_str(&body).context("Failed to parse the DDNS update response")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn remote(fqdn: &str, ipv4: Option<&str>, ipv6: Option<&str>) -> RemoteDdnsResponse {
        RemoteDdnsResponse {
            enabled: true,
            interval_minutes: Some(60),
            fqdn: Some(fqdn.to_string()),
            ipv4: ipv4.map(str::to_string),
            ipv6: ipv6.map(str::to_string),
            status: Some("updated".to_string()),
        }
    }

    #[test]
    fn detects_ip_changes_and_skips_unchanged() {
        let mut state = DdnsState::new(30);
        assert!(state.has_ip_changed(Some("203.0.113.1"), None));

        state.apply_remote(&remote(
            "home.example.com",
            Some("203.0.113.1"),
            Some("2001:db8::1"),
        ));

        assert_eq!(state.interval_minutes, 60);
        assert!(!state.has_ip_changed(Some("203.0.113.1"), Some("2001:db8::1")));
        assert!(state.has_ip_changed(Some("203.0.113.2"), Some("2001:db8::1")));
        assert!(state.has_ip_changed(Some("203.0.113.1"), Some("2001:db8::2")));
        assert!(!state.has_ip_changed(None, None));
    }

    #[test]
    fn tracks_missing_hostname_and_ignores_too_short_intervals() {
        let mut state = DdnsState::new(1);
        assert_eq!(state.interval_minutes, MIN_INTERVAL_MINUTES);

        let mut status = remote("", None, None);
        status.interval_minutes = Some(1);
        state.apply_remote(&status);

        assert!(!state.has_hostname);
        assert_eq!(state.interval_minutes, MIN_INTERVAL_MINUTES);
    }

    #[test]
    fn disable_stops_updates_until_server_reenables() {
        let mut state = DdnsState::new(30);
        state.disable();
        assert!(!state.remote_enabled);
        state.apply_remote(&remote("home.example.com", None, None));
        assert!(state.remote_enabled);
    }

    #[test]
    fn clears_cached_ips_when_hostname_is_released() {
        let mut state = DdnsState::new(30);
        state.apply_remote(&remote(
            "home.example.com",
            Some("203.0.113.1"),
            Some("2001:db8::1"),
        ));
        state.apply_remote(&remote("", None, None));

        assert!(!state.has_hostname);
        assert_eq!(state.last_synced_v4, None);
        assert_eq!(state.last_synced_v6, None);
        assert!(state.has_ip_changed(Some("203.0.113.1"), None));
    }
}
