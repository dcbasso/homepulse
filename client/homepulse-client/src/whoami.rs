use anyhow::{bail, Context, Result};
use serde::Deserialize;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};
use std::str::FromStr;
use std::time::Duration;
use tracing::warn;

/// Primary IPv4 lookup provider (Cloudflare icanhazip).
const ICANHAZIP_IPV4_URL: &str = "https://ipv4.icanhazip.com";
/// Secondary IPv4 lookup provider (ipify).
const IPIFY_IPV4_URL: &str = "https://api.ipify.org";

/// Primary IPv6 lookup provider (Cloudflare icanhazip).
const ICANHAZIP_IPV6_URL: &str = "https://ipv6.icanhazip.com";
/// Secondary IPv6 lookup provider (ipify dual-stack).
const IPIFY_IPV6_URL: &str = "https://api64.ipify.org";

/// HTTP timeout in seconds for each public IP lookup attempt.
const LOOKUP_TIMEOUT_SECONDS: u64 = 10;

/// Base backoff duration in milliseconds between retry attempts.
const RETRY_BACKOFF_MS: u64 = 250;

/// Subset of the JSON body returned by the `whoami` GCP endpoint.
#[derive(Debug, Deserialize)]
struct WhoamiResponse {
    ip: String,
}

/// Response format expected from an IP lookup provider.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum IpResponseFormat {
    PlainText,
    WhoamiJson,
}

/// Fetches the caller's public IPv4 address using a 3-provider fallback chain
/// with per-provider retries: Cloudflare `icanhazip` -> `ipify` -> own GCP `whoami`.
///
/// The free third-party providers are tried first so the platform's own
/// `whoami` Cloud Function, which is billed per invocation, is only called
/// when both are unavailable (ADR 0012). Each lookup forces an IPv4 socket
/// (like `curl -4`), since the endpoints are dual-stack and the returned
/// family depends on the socket, not the URL.
///
/// # Arguments
/// * `whoami_url` - Own GCP `whoami` endpoint URL, the last-resort fallback.
/// * `retries_per_provider` - Number of retry attempts per provider (minimum 1).
///
/// # Errors
/// Returns an error if all three providers fail after their retries.
pub async fn fetch_external_ipv4_with_fallbacks(
    whoami_url: &str,
    retries_per_provider: u32,
) -> Result<String> {
    let providers = [
        (ICANHAZIP_IPV4_URL, IpResponseFormat::PlainText),
        (IPIFY_IPV4_URL, IpResponseFormat::PlainText),
        (whoami_url, IpResponseFormat::WhoamiJson),
    ];
    fetch_with_fallback_chain(
        &providers,
        IpAddr::V4(Ipv4Addr::UNSPECIFIED),
        retries_per_provider,
    )
    .await
}

/// Fetches the caller's public IPv6 address using a 3-provider fallback chain
/// with per-provider retries: Cloudflare `icanhazip` -> `ipify` -> own GCP `whoami`.
///
/// See [`fetch_external_ipv4_with_fallbacks`]; this variant forces an IPv6 socket.
///
/// # Arguments
/// * `whoami_url` - Own GCP `whoami` endpoint URL, the last-resort fallback.
/// * `retries_per_provider` - Number of retry attempts per provider (minimum 1).
///
/// # Errors
/// Returns an error if all three providers fail after their retries.
pub async fn fetch_external_ipv6_with_fallbacks(
    whoami_url: &str,
    retries_per_provider: u32,
) -> Result<String> {
    let providers = [
        (ICANHAZIP_IPV6_URL, IpResponseFormat::PlainText),
        (IPIFY_IPV6_URL, IpResponseFormat::PlainText),
        (whoami_url, IpResponseFormat::WhoamiJson),
    ];
    fetch_with_fallback_chain(
        &providers,
        IpAddr::V6(Ipv6Addr::UNSPECIFIED),
        retries_per_provider,
    )
    .await
}

/// Executes an ordered list of IP lookup providers, retrying each before moving
/// on to the next fallback.
///
/// # Errors
/// Returns the last provider's error if every provider fails.
async fn fetch_with_fallback_chain(
    providers: &[(&str, IpResponseFormat)],
    local_address: IpAddr,
    retries_per_provider: u32,
) -> Result<String> {
    let attempts = retries_per_provider.max(1);
    let mut last_error = anyhow::anyhow!("No IP providers configured");

    for (url, format) in providers {
        if url.trim().is_empty() {
            continue;
        }
        for attempt in 1..=attempts {
            match fetch_with_local_address(url, local_address, *format).await {
                Ok(ip) => return Ok(ip),
                Err(err) => {
                    warn!(
                        "IP lookup failed (provider={}, attempt={}/{}): {}",
                        url, attempt, attempts, err
                    );
                    last_error = err;
                    if attempt < attempts {
                        tokio::time::sleep(Duration::from_millis(
                            RETRY_BACKOFF_MS * u64::from(attempt),
                        ))
                        .await;
                    }
                }
            }
        }
    }

    Err(last_error)
}

/// Calls an IP lookup endpoint over a socket bound to the given IP family and
/// validates that the returned IP matches that family.
///
/// The endpoints are public and need no authentication: what proves the
/// household's identity is the API key sent to the Ingest API, not this lookup.
async fn fetch_with_local_address(
    url: &str,
    local_address: IpAddr,
    format: IpResponseFormat,
) -> Result<String> {
    let client = reqwest::Client::builder()
        .local_address(local_address)
        .timeout(Duration::from_secs(LOOKUP_TIMEOUT_SECONDS))
        .build()
        .context("Failed to build the IP lookup HTTP client")?;

    let response = client
        .get(url)
        .send()
        .await
        .with_context(|| format!("Failed to call IP lookup endpoint {}", url))?;

    let status = response.status();
    let body = response.text().await.unwrap_or_default();

    if !status.is_success() {
        bail!("IP lookup endpoint {} returned an error ({}): {}", url, status, body);
    }

    parse_and_validate_ip(&body, format, local_address.is_ipv4())
}

/// Parses a plain-text or `whoami` JSON body and verifies the IP family.
///
/// # Errors
/// Returns an error if the body is not a valid IP of the expected family.
fn parse_and_validate_ip(body: &str, format: IpResponseFormat, expect_ipv4: bool) -> Result<String> {
    let raw_ip = match format {
        IpResponseFormat::PlainText => body.trim().to_string(),
        IpResponseFormat::WhoamiJson => {
            let parsed: WhoamiResponse = serde_json::from_str(body)
                .with_context(|| format!("Unexpected response from whoami endpoint: {}", body))?;
            parsed.ip.trim().to_string()
        }
    };

    let addr = IpAddr::from_str(&raw_ip)
        .with_context(|| format!("Invalid IP address returned: {:?}", raw_ip))?;

    if expect_ipv4 && !addr.is_ipv4() {
        bail!("Expected IPv4 address but received IPv6: {}", addr);
    }
    if !expect_ipv4 && !addr.is_ipv6() {
        bail!("Expected IPv6 address but received IPv4: {}", addr);
    }

    Ok(addr.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_plain_text_ipv4_and_ipv6() {
        assert_eq!(
            parse_and_validate_ip("203.0.113.5\n", IpResponseFormat::PlainText, true).unwrap(),
            "203.0.113.5"
        );
        assert_eq!(
            parse_and_validate_ip("2001:db8::1\n", IpResponseFormat::PlainText, false).unwrap(),
            "2001:db8::1"
        );
    }

    #[test]
    fn parses_whoami_json_and_rejects_wrong_family() {
        assert_eq!(
            parse_and_validate_ip(r#"{"ip":"198.51.100.7"}"#, IpResponseFormat::WhoamiJson, true)
                .unwrap(),
            "198.51.100.7"
        );
        assert!(parse_and_validate_ip("2001:db8::1", IpResponseFormat::PlainText, true).is_err());
        assert!(parse_and_validate_ip("198.51.100.7", IpResponseFormat::PlainText, false).is_err());
        assert!(parse_and_validate_ip("not-an-ip", IpResponseFormat::PlainText, true).is_err());
    }
}
