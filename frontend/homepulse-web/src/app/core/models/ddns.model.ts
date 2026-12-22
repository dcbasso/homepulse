import { Timestamp } from '@angular/fire/firestore';

/**
 * Non-sensitive DDNS status returned by `GET /update-ddns` for the active
 * household (ADR 0012). Never contains DNS provider credentials.
 */
export interface DdnsStatus {
  /** Whether DDNS is configured on the platform (provider and base domain). */
  enabled: boolean;
  /** Domain the household's hostname lives under, e.g. `example.com`. */
  base_domain: string;
  /** How often the client checks its public IP, in minutes (household choice or platform default). */
  interval_minutes: number;
  /** Intervals, in minutes, an owner/admin may choose from. */
  allowed_interval_minutes: number[];
  /** Chosen label, or an empty string before the first save. */
  subdomain: string;
  /** Full hostname, e.g. `myhome.example.com`, or an empty string. */
  fqdn: string;
  ipv4: string | null;
  ipv6: string | null;
  /** `updated` or `unchanged` after the last sync, empty before any. */
  last_status: string;
  /** Whether the caller may rename or release the hostname (owner/admin). */
  can_manage: boolean;
}

/** Firestore schema of `households/{id}/ddns_history/{autoId}`. */
export interface DdnsHistoryEntry {
  id?: string;
  fqdn: string;
  previous_fqdn?: string | null;
  previous_ipv4?: string | null;
  new_ipv4?: string | null;
  previous_ipv6?: string | null;
  new_ipv6?: string | null;
  /** `web` (changed from the app) or `client` (reported by the Rust client). */
  source: string;
  timestamp?: Timestamp;
}
