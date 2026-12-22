import { Injectable, inject } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { firstValueFrom } from 'rxjs';
import { AuthService } from '../../core/auth.service';
import { HouseholdPermissions } from '../../core/models/household.model';
import { environment } from '../../../environments/environment';

/** Account-level metadata for one household, as returned by `list-households`. */
export interface HouseholdSummary {
  id: string;
  name: string;
  status: string;
  ownerEmail: string | null;
  apiKeyCount: number;
  /** Features granted to the household by the super-admin (ADR 0011). */
  permissions: HouseholdPermissions;
}

/** Wire shape returned by the `list-households` Cloud Function. */
interface ListHouseholdsResponse {
  households: {
    id: string;
    name: string;
    status: string;
    owner_email: string | null;
    api_key_count: number;
    permissions?: HouseholdPermissions;
  }[];
}

/**
 * Fetches the platform-wide households list for the super-admin overview
 * screen. Never fetches a household's private data (speedtest results,
 * incidents, IPs) — only account-level metadata (see `list_households` in
 * the backend's `main.py`).
 */
@Injectable({ providedIn: 'root' })
export class AdminHouseholdsDataService {
  private authService = inject(AuthService);
  private http = inject(HttpClient);

  /**
   * Lists every household on the platform.
   *
   * @returns Promise resolving to the list of households, most recently
   *   created ones included in whatever order the backend returns.
   * @throws Error when the caller is not signed in, or the Cloud Function
   *   rejects the request (e.g. the caller isn't the super-admin).
   */
  async listHouseholds(): Promise<HouseholdSummary[]> {
    const idToken = await this.authService.getIdToken();
    if (!idToken) {
      throw new Error('Not signed in');
    }
    const response = await firstValueFrom(
      this.http.post<ListHouseholdsResponse>(
        environment.listHouseholdsFunctionUrl,
        {},
        { headers: { Authorization: `Bearer ${idToken}` } },
      ),
    );
    return response.households.map((h) => ({
      id: h.id,
      name: h.name,
      status: h.status,
      ownerEmail: h.owner_email,
      apiKeyCount: h.api_key_count,
      permissions: h.permissions ?? {},
    }));
  }

  /**
   * Invites an email address into its own new, private household and sends
   * them the invite email. Restricted server-side to the super-admin.
   * Re-inviting an email that already belongs to a household is
   * idempotent: no duplicate household is created.
   *
   * @param email - Email address of the person to invite.
   * @throws Error when the caller is not signed in, or the Cloud Function
   *   rejects the request.
   */
  async inviteHousehold(email: string): Promise<void> {
    const idToken = await this.authService.getIdToken();
    if (!idToken) {
      throw new Error('Not signed in');
    }
    await firstValueFrom(
      this.http.post<{ ok: boolean; household_id: string }>(
        environment.inviteFunctionUrl,
        { member_email: email },
        { headers: { Authorization: `Bearer ${idToken}` } },
      ),
    );
  }

  /**
   * Activates or deactivates a household. Restricted server-side to the
   * super-admin. Deactivating immediately denies login to that household's
   * owner and blocks its client's ingest — no data is deleted, and
   * reactivating restores normal operation.
   *
   * @param householdId - Household to update.
   * @param status - New status: `'active'` or `'inactive'`.
   * @throws Error when the caller is not signed in, or the Cloud Function
   *   rejects the request.
   */
  async setHouseholdStatus(householdId: string, status: 'active' | 'inactive'): Promise<void> {
    const idToken = await this.authService.getIdToken();
    if (!idToken) {
      throw new Error('Not signed in');
    }
    await firstValueFrom(
      this.http.post<{ ok: boolean }>(
        environment.setHouseholdStatusFunctionUrl,
        { household_id: householdId, status },
        { headers: { Authorization: `Bearer ${idToken}` } },
      ),
    );
  }

  /**
   * Grants or revokes per-household permissions (ADR 0011). Restricted
   * server-side to the super-admin; only the keys sent are changed.
   *
   * @param householdId - Household to update.
   * @param permissions - Permissions to set, e.g. `{ email_alerts: true }`.
   * @throws Error when the caller is not signed in, or the Cloud Function
   *   rejects the request.
   */
  async setHouseholdPermissions(householdId: string, permissions: HouseholdPermissions): Promise<void> {
    const idToken = await this.authService.getIdToken();
    if (!idToken) {
      throw new Error('Not signed in');
    }
    await firstValueFrom(
      this.http.post<{ ok: boolean }>(
        environment.setHouseholdPermissionsFunctionUrl,
        { household_id: householdId, permissions },
        { headers: { Authorization: `Bearer ${idToken}` } },
      ),
    );
  }
}
