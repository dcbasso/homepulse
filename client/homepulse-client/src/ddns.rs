use crate::config::{Config, DdnsConfig};
use anyhow::{bail, Context, Result};
use reqwest::StatusCode;
use serde::{Deserialize, Serialize};
use std::time::Duration;
use tokio::sync::watch;
use tokio::time::Instant;
use tracing::{debug, error, info, warn};

/// Seconds per minute, to convert minute constants to [`Duration`]s.
const SECONDS_PER_MINUTE: u64 = 60;

/// HTTP timeout in seconds for calls to the `update-ddns` function.
const DDNS_HTTP_TIMEOUT_SECONDS: u64 = 20;

/// How often the remote configuration (enabled flag, hostname) is re-read, so
/// changes made in the web app reach the client within this time.
const REMOTE_CONFIG_REFRESH_INTERVAL: Duration =
    Duration::from_secs(REMOTE_CONFIG_REFRESH_MINUTES * SECONDS_PER_MINUTE);

/// Minutes between remote configuration refreshes (see [`REMOTE_CONFIG_REFRESH_INTERVAL`]).
const REMOTE_CONFIG_REFRESH_MINUTES: u64 = 60;

/// Remote DDNS status returned by `GET` and `POST /update-ddns`.
///
/// Doubles as the client's remote configuration: the server decides whether
/// DDNS is enabled and which hostname the household uses.
#[derive(Debug, Deserialize, Clone, Default)]
pub struct RemoteDdnsResponse {
    #[serde(default)]
    pub enabled: bool,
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

/// Public IPs resolved by the heartbeat loop on one tick, handed to the DDNS
/// loop so it needs no IP lookups of its own. `None` means the lookup failed
/// for that family on that tick.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ObservedIps {
    pub ipv4: Option<String>,
    pub ipv6: Option<String>,
}

/// In-memory synchronization state of the DDNS loop.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DdnsState {
    /// Whether the server allows updates (DDNS configured and permitted).
    pub remote_enabled: bool,
    /// Whether the household already chose a hostname in the web app.
    pub has_hostname: bool,
    pub last_synced_v4: Option<String>,
    pub last_synced_v6: Option<String>,
}

impl DdnsState {
    /// Creates the initial state, before any server contact.
    pub fn new() -> Self {
        Self {
            remote_enabled: true,
            has_hostname: true,
            last_synced_v4: None,
            last_synced_v6: None,
        }
    }

    /// Applies the server's status: enabled flag, hostname and known IPs.
    ///
    /// # Arguments
    /// * `remote` - Response from `GET` or `POST /update-ddns`.
    pub fn apply_remote(&mut self, remote: &RemoteDdnsResponse) {
        self.remote_enabled = remote.enabled;
        self.has_hostname = remote.fqdn.as_deref().is_some_and(|fqdn| !fqdn.is_empty());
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

impl Default for DdnsState {
    /// Same as [`DdnsState::new`].
    fn default() -> Self {
        Self::new()
    }
}

/// Outcome of a call to `update-ddns`.
enum RemoteFetch {
    /// The server answered with the household's DDNS status.
    Status(RemoteDdnsResponse),
    /// The server refused access: the household lacks the `ddns` permission.
    Forbidden,
}

/// Runs the Dynamic DNS loop forever when `cfg.ddns` is present and enabled.
///
/// Reacts to every heartbeat tick: takes the public IPv4/IPv6 the heartbeat
/// resolved (see [`ObservedIps`]) and calls `POST /update-ddns` only when an
/// address changed, so an IP change reaches DNS within one heartbeat interval
/// without extra lookups. Re-reads the server-controlled configuration
/// (`enabled`, hostname) every [`REMOTE_CONFIG_REFRESH_INTERVAL`].
/// Authenticates with the household's ingest API key.
///
/// # Arguments
/// * `cfg` - Full application configuration.
/// * `observed_ips` - IPs published by the heartbeat loop on each tick.
pub async fn run_ddns_loop(cfg: Config, mut observed_ips: watch::Receiver<ObservedIps>) {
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
    let mut state = DdnsState::new();
    refresh_remote_config(&client, &ddns_cfg, api_key, &mut state).await;

    let mut next_refresh = Instant::now() + REMOTE_CONFIG_REFRESH_INTERVAL;
    loop {
        tokio::select! {
            changed = observed_ips.changed() => {
                if changed.is_err() {
                    warn!("Heartbeat loop stopped publishing IPs; DDNS loop exiting.");
                    return;
                }
                let ips = observed_ips.borrow_and_update().clone();
                run_ddns_cycle(&client, &ddns_cfg, api_key, &ips, &mut state).await;
            }
            () = tokio::time::sleep_until(next_refresh) => {
                refresh_remote_config(&client, &ddns_cfg, api_key, &mut state).await;
                next_refresh = Instant::now() + REMOTE_CONFIG_REFRESH_INTERVAL;
            }
        }
    }
}

/// Runs one cycle for a heartbeat's IPs: pushes them when the server allows
/// updates, a hostname exists and an address changed. Skips quietly
/// otherwise; [`refresh_remote_config`] logs why DDNS is idle.
///
/// # Arguments
/// * `client` - Shared HTTP client.
/// * `ddns_cfg` - DDNS settings.
/// * `api_key` - Household ingest API key.
/// * `ips` - IPs resolved by the heartbeat on this tick.
/// * `state` - Loop state, updated with the server's answer.
async fn run_ddns_cycle(
    client: &reqwest::Client,
    ddns_cfg: &DdnsConfig,
    api_key: &str,
    ips: &ObservedIps,
    state: &mut DdnsState,
) {
    if !state.remote_enabled || !state.has_hostname {
        return;
    }
    let (ipv4, ipv6) = (ips.ipv4.as_deref(), ips.ipv6.as_deref());
    if !state.has_ip_changed(ipv4, ipv6) {
        debug!("DDNS IPs unchanged (v4={:?}, v6={:?}); skipping server call.", ipv4, ipv6);
        return;
    }

    match push_ip_update(client, ddns_cfg, api_key, ipv4, ipv6).await {
        Ok(RemoteFetch::Status(remote)) => {
            state.apply_remote(&remote);
            info!(
                "DDNS update completed (status={:?}, fqdn={:?}, v4={:?}, v6={:?})",
                remote.status, remote.fqdn, state.last_synced_v4, state.last_synced_v6
            );
        }
        Ok(RemoteFetch::Forbidden) => {
            state.disable();
            warn!("DDNS is not permitted for this household; ask the platform administrator.");
        }
        Err(err) => error!("DDNS update request failed (retrying on the next heartbeat): {:?}", err),
    }
}

/// Fetches the remote configuration and applies it to `state`, logging the
/// resulting DDNS state or the failure.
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
                "DDNS remote config loaded (enabled={}, fqdn={:?})",
                state.remote_enabled, remote.fqdn
            );
            if !state.remote_enabled {
                info!("DDNS is not enabled for this household on the server; waiting.");
            } else if !state.has_hostname {
                info!("No DDNS hostname chosen yet; pick one in the web app's DDNS screen.");
            }
        }
        Ok(RemoteFetch::Forbidden) => {
            state.disable();
            warn!("DDNS is not permitted for this household; ask the platform administrator.");
        }
        Err(err) => warn!("Failed to fetch DDNS remote config: {:?}", err),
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
/// Returns an error on network failures, non-2xx statuses other than 403, or
/// invalid JSON. A 403 (permission revoked) is reported as
/// [`RemoteFetch::Forbidden`].
async fn push_ip_update(
    client: &reqwest::Client,
    ddns_cfg: &DdnsConfig,
    api_key: &str,
    ipv4: Option<&str>,
    ipv6: Option<&str>,
) -> Result<RemoteFetch> {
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
    if status == StatusCode::FORBIDDEN {
        return Ok(RemoteFetch::Forbidden);
    }
    let body = resp.text().await.unwrap_or_default();
    if !status.is_success() {
        bail!("POST update-ddns returned ({}): {}", status, body);
    }
    let remote = serde_json::from_str(&body).context("Failed to parse the DDNS update response")?;
    Ok(RemoteFetch::Status(remote))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn remote(fqdn: &str, ipv4: Option<&str>, ipv6: Option<&str>) -> RemoteDdnsResponse {
        RemoteDdnsResponse {
            enabled: true,
            fqdn: Some(fqdn.to_string()),
            ipv4: ipv4.map(str::to_string),
            ipv6: ipv6.map(str::to_string),
            status: Some("updated".to_string()),
        }
    }

    #[tokio::test]
    async fn every_heartbeat_wakes_the_ddns_loop_even_with_the_same_ips() {
        let (tx, mut rx) = watch::channel(ObservedIps::default());
        let ips = ObservedIps {
            ipv4: Some("203.0.113.1".to_string()),
            ipv6: None,
        };
        for _ in 0..2 {
            tx.send_replace(ips.clone());
            rx.changed().await.expect("sender is alive");
            assert_eq!(*rx.borrow_and_update(), ips);
        }
    }

    #[test]
    fn detects_ip_changes_and_skips_unchanged() {
        let mut state = DdnsState::new();
        assert!(state.has_ip_changed(Some("203.0.113.1"), None));

        state.apply_remote(&remote(
            "home.example.com",
            Some("203.0.113.1"),
            Some("2001:db8::1"),
        ));

        assert!(!state.has_ip_changed(Some("203.0.113.1"), Some("2001:db8::1")));
        assert!(state.has_ip_changed(Some("203.0.113.2"), Some("2001:db8::1")));
        assert!(state.has_ip_changed(Some("203.0.113.1"), Some("2001:db8::2")));
        assert!(!state.has_ip_changed(None, None));
    }

    #[test]
    fn tracks_missing_hostname() {
        let mut state = DdnsState::new();
        state.apply_remote(&remote("", None, None));
        assert!(!state.has_hostname);

        state.apply_remote(&remote("home.example.com", None, None));
        assert!(state.has_hostname);
    }

    #[test]
    fn disable_stops_updates_until_server_reenables() {
        let mut state = DdnsState::new();
        state.disable();
        assert!(!state.remote_enabled);
        state.apply_remote(&remote("home.example.com", None, None));
        assert!(state.remote_enabled);
    }

    #[test]
    fn clears_cached_ips_when_hostname_is_released() {
        let mut state = DdnsState::new();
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
