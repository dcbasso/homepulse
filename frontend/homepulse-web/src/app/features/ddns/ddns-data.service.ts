import { Injectable, inject } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { orderBy, limit } from '@angular/fire/firestore';
import { Observable, firstValueFrom, of, switchMap, take } from 'rxjs';
import { AuthService } from '../../core/auth.service';
import { FirestoreService } from '../../core/firestore.service';
import { HouseholdContextService } from '../../core/household-context.service';
import { DdnsHistoryEntry, DdnsStatus } from '../../core/models/ddns.model';
import { environment } from '../../../environments/environment';

/** Number of history entries shown on the DDNS screen. */
const HISTORY_PAGE_SIZE = 10;

/**
 * Talks to the `update-ddns` Cloud Function and reads the DDNS history of
 * the active household (ADR 0012). Every call is authorized server-side by
 * the caller's membership and the household's `ddns` permission.
 */
@Injectable({ providedIn: 'root' })
export class DdnsDataService {
  private http = inject(HttpClient);
  private authService = inject(AuthService);
  private firestoreService = inject(FirestoreService);
  private householdContext = inject(HouseholdContextService);

  /** True when this deployment has an `update-ddns` endpoint configured. */
  readonly isDeployed = environment.ddnsFunctionUrl !== '';

  /**
   * Fetches the active household's DDNS status.
   *
   * @returns Promise resolving to the status.
   * @throws Error when signed out, without an active household, or on a rejected request.
   */
  async getStatus(): Promise<DdnsStatus> {
    const { headers, householdId } = await this.requestContext();
    return firstValueFrom(
      this.http.get<DdnsStatus>(environment.ddnsFunctionUrl, { headers, params: { household_id: householdId } }),
    );
  }

  /**
   * Sets (or renames) the household's hostname. Keeps the last known IPs; when
   * there are none yet, points the hostname at the IP this browser is using.
   *
   * @param subdomain - Label to use, e.g. `myhome` for `myhome.<base_domain>`.
   * @param hasKnownIp - Whether the household already has an IP on record.
   * @throws Error when the request is rejected (e.g. 409 if the label is taken).
   */
  async saveHostname(subdomain: string, hasKnownIp: boolean): Promise<void> {
    await this.post({ action: 'update', subdomain, use_caller_ip: !hasKnownIp });
  }

  /**
   * Points the hostname at the public IP this browser is using right now.
   *
   * @throws Error when the request is rejected.
   */
  async pointToThisDevice(): Promise<void> {
    await this.post({ action: 'update', use_caller_ip: true });
  }

  /**
   * Sets how often the household's client checks its public IP.
   *
   * @param intervalMinutes - One of the status's `allowed_interval_minutes`.
   * @throws Error when the request is rejected (e.g. 400 for a value not allowed).
   */
  async setInterval(intervalMinutes: number): Promise<void> {
    await this.post({ action: 'set_interval', interval_minutes: intervalMinutes });
  }

  /**
   * Deletes the household's hostname, its DNS records and its history.
   *
   * @throws Error when the request is rejected.
   */
  async release(): Promise<void> {
    await this.post({ action: 'release' });
  }

  /**
   * Live list of the most recent hostname/IP changes of the active household.
   *
   * @returns Observable emitting the newest entries first.
   */
  history(): Observable<DdnsHistoryEntry[]> {
    return this.householdContext.activeHouseholdId$.pipe(
      switchMap((householdId) =>
        householdId
          ? this.firestoreService.getCollection<DdnsHistoryEntry>(
              `households/${householdId}/ddns_history`,
              orderBy('timestamp', 'desc'),
              limit(HISTORY_PAGE_SIZE),
            )
          : of([]),
      ),
    );
  }

  /**
   * Sends a POST to `update-ddns` for the active household.
   *
   * @param body - Request body, without `household_id`.
   */
  private async post(body: Record<string, unknown>): Promise<void> {
    const { headers, householdId } = await this.requestContext();
    await firstValueFrom(
      this.http.post(environment.ddnsFunctionUrl, { ...body, household_id: householdId }, { headers }),
    );
  }

  /** Resolves the auth header and active household for a request. */
  private async requestContext(): Promise<{ headers: Record<string, string>; householdId: string }> {
    const idToken = await this.authService.getIdToken();
    if (!idToken) {
      throw new Error('Not signed in');
    }
    const householdId = await firstValueFrom(this.householdContext.activeHouseholdId$.pipe(take(1)));
    if (!householdId) {
      throw new Error('No active household');
    }
    return { headers: { Authorization: `Bearer ${idToken}` }, householdId };
  }
}
