import { ChangeDetectionStrategy, Component, inject, signal } from '@angular/core';
import { toSignal } from '@angular/core/rxjs-interop';
import { HttpErrorResponse } from '@angular/common/http';
import { FormBuilder, ReactiveFormsModule, Validators } from '@angular/forms';
import { Timestamp } from '@angular/fire/firestore';
import { MatButtonModule } from '@angular/material/button';
import { MatCardModule } from '@angular/material/card';
import { MatFormFieldModule } from '@angular/material/form-field';
import { MatIconModule } from '@angular/material/icon';
import { MatInputModule } from '@angular/material/input';
import { MatSelectModule } from '@angular/material/select';
import { MatSnackBar } from '@angular/material/snack-bar';
import { TranslatePipe, TranslateService } from '@ngx-translate/core';
import { NavbarComponent } from '../../shared/navbar/navbar.component';
import { DdnsHistoryEntry, DdnsStatus } from '../../core/models/ddns.model';
import { DdnsDataService } from './ddns-data.service';
import { environment } from '../../../environments/environment';

/** RFC 1123 single DNS label, mirroring `_SUBDOMAIN_REGEX` in the backend's ddns.py. */
const SUBDOMAIN_PATTERN = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

/** HTTP status returned by `update-ddns` when the label belongs to another household. */
const HTTP_CONFLICT = 409;

/** HTTP status returned by `update-ddns` for invalid or reserved labels. */
const HTTP_BAD_REQUEST = 400;

/** How long snack-bar messages stay visible, in milliseconds. */
const SNACKBAR_DURATION_MS = 4000;

/** Minutes in one hour; intervals that are whole hours are shown in hours. */
const MINUTES_PER_HOUR = 60;

/** Translation key and parameters that describe one check interval. */
interface IntervalLabel {
  key: string;
  params: Record<string, number>;
}

/**
 * Formats a Firestore Timestamp as "dd/MM/yyyy HH:mm", like the other history screens.
 *
 * @param ts - Timestamp to format.
 */
function formatTimestamp(ts: Timestamp): string {
  const d = ts.toDate();
  const pad = (n: number): string => String(n).padStart(2, '0');
  return `${pad(d.getDate())}/${pad(d.getMonth() + 1)}/${d.getFullYear()} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/**
 * Dynamic DNS screen (ADR 0012), shown only to households holding the `ddns`
 * permission (see `ddnsGuard`). Owners/admins choose, refresh or release the
 * household's hostname; every member sees its status, the client setup and
 * the recent change history.
 */
@Component({
  selector: 'app-ddns',
  standalone: true,
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [
    ReactiveFormsModule,
    MatButtonModule,
    MatCardModule,
    MatFormFieldModule,
    MatIconModule,
    MatInputModule,
    MatSelectModule,
    NavbarComponent,
    TranslatePipe,
  ],
  template: `
    <app-navbar>
    <main class="ddns-main">
      <h1 class="ddns-title">{{ 'DDNS.TITLE' | translate }}</h1>

      @if (!dataService.isDeployed) {
        <mat-card class="ddns-card">
          <mat-card-content><p class="muted">{{ 'DDNS.NOT_CONFIGURED' | translate }}</p></mat-card-content>
        </mat-card>
      } @else if (loading()) {
        <p class="muted">{{ 'COMMON.LOADING' | translate }}</p>
      } @else if (loadError()) {
        <p class="error-state">{{ 'DDNS.LOAD_ERROR' | translate }}</p>
      } @else if (status(); as s) {
        @if (!s.enabled) {
          <mat-card class="ddns-card">
            <mat-card-content><p class="muted">{{ 'DDNS.NOT_CONFIGURED' | translate }}</p></mat-card-content>
          </mat-card>
        } @else {
          <mat-card class="ddns-card">
            <mat-card-header>
              <mat-card-title>{{ 'DDNS.HOSTNAME' | translate }}</mat-card-title>
            </mat-card-header>
            <mat-card-content>
              @if (s.fqdn) {
                <div class="hostname-row">
                  <mat-icon>dns</mat-icon>
                  <code class="fqdn">{{ s.fqdn }}</code>
                </div>
                <dl class="ip-list">
                  <dt>IPv4</dt><dd>{{ s.ipv4 || '—' }}</dd>
                  <dt>IPv6</dt><dd>{{ s.ipv6 || '—' }}</dd>
                </dl>
              } @else {
                <p class="muted">{{ 'DDNS.NO_HOSTNAME' | translate }}</p>
              }

              @if (s.can_manage) {
                <form class="hostname-form" [formGroup]="form" (ngSubmit)="saveHostname(s)">
                  <mat-form-field appearance="outline" class="subdomain-field">
                    <mat-label>{{ 'DDNS.SUBDOMAIN' | translate }}</mat-label>
                    <input matInput formControlName="subdomain" autocomplete="off" />
                    <span matTextSuffix>.{{ s.base_domain }}</span>
                    <mat-hint>{{ 'DDNS.SUBDOMAIN_HINT' | translate }}</mat-hint>
                    @if (form.controls.subdomain.invalid && form.controls.subdomain.touched) {
                      <mat-error>{{ 'DDNS.SUBDOMAIN_INVALID' | translate }}</mat-error>
                    }
                  </mat-form-field>
                  <button mat-raised-button color="primary" type="submit" [disabled]="form.invalid || busy()">
                    {{ 'DDNS.SAVE' | translate }}
                  </button>
                </form>
                @if (!s.fqdn) {
                  <p class="muted small">{{ 'DDNS.FIRST_SAVE_HINT' | translate }}</p>
                }

                @if (s.fqdn) {
                  <div class="actions">
                    <button mat-stroked-button type="button" [disabled]="busy()" (click)="pointToThisDevice()">
                      <mat-icon>my_location</mat-icon>
                      {{ 'DDNS.POINT_HERE' | translate }}
                    </button>
                    <button mat-stroked-button color="warn" type="button" [disabled]="busy()" (click)="release(s)">
                      <mat-icon>delete</mat-icon>
                      {{ 'DDNS.RELEASE' | translate }}
                    </button>
                  </div>
                }
              } @else {
                <p class="muted small">{{ 'DDNS.READ_ONLY_HINT' | translate }}</p>
              }
            </mat-card-content>
          </mat-card>

          <mat-card class="ddns-card">
            <mat-card-header>
              <mat-card-title>{{ 'DDNS.INTERVAL_TITLE' | translate }}</mat-card-title>
            </mat-card-header>
            <mat-card-content>
              <p class="muted">{{ 'DDNS.INTERVAL_HINT' | translate }}</p>
              @if (s.can_manage) {
                <mat-form-field appearance="outline" class="interval-field">
                  <mat-label>{{ 'DDNS.INTERVAL_LABEL' | translate }}</mat-label>
                  <mat-select
                    [value]="s.interval_minutes"
                    [disabled]="busy()"
                    (selectionChange)="setInterval($event.value)"
                  >
                    @for (minutes of s.allowed_interval_minutes; track minutes) {
                      @let option = intervalLabel(minutes);
                      <mat-option [value]="minutes">{{ option.key | translate: option.params }}</mat-option>
                    }
                  </mat-select>
                </mat-form-field>
              } @else {
                @let current = intervalLabel(s.interval_minutes);
                <p>{{ current.key | translate: current.params }}</p>
              }
            </mat-card-content>
          </mat-card>

          <mat-card class="ddns-card">
            <mat-card-header>
              <mat-card-title>{{ 'DDNS.CLIENT_SETUP' | translate }}</mat-card-title>
            </mat-card-header>
            <mat-card-content>
              @let every = intervalLabel(s.interval_minutes);
              <p class="muted">{{ 'DDNS.CLIENT_SETUP_HINT' | translate: { interval: (every.key | translate: every.params) } }}</p>
              <pre class="snippet">{{ clientSnippet }}</pre>
            </mat-card-content>
          </mat-card>

          <mat-card class="ddns-card">
            <mat-card-header>
              <mat-card-title>{{ 'DDNS.HISTORY' | translate }}</mat-card-title>
            </mat-card-header>
            <mat-card-content>
              @for (entry of history(); track entry.id) {
                <div class="history-row">
                  <span class="history-time">{{ entry.timestamp ? formatTimestamp(entry.timestamp) : '—' }}</span>
                  <span class="history-change">{{ describeChange(entry) }}</span>
                  <span class="history-source">
                    {{ (entry.source === 'client' ? 'DDNS.SOURCE_CLIENT' : 'DDNS.SOURCE_WEB') | translate }}
                  </span>
                </div>
              } @empty {
                <p class="muted">{{ 'DDNS.NO_HISTORY' | translate }}</p>
              }
            </mat-card-content>
          </mat-card>
        }
      }
    </main>
    </app-navbar>
  `,
  styles: [`
    .ddns-main {
      max-width: 680px;
      margin: 0 auto;
      padding: 0 1.5rem 3rem;
    }

    .ddns-title {
      font-size: 1.5rem;
      font-weight: 700;
      margin: 1.5rem 0 1rem;
      color: var(--mat-sys-on-surface);
    }

    .ddns-card {
      margin-bottom: 1.25rem;
    }

    .muted {
      color: var(--mat-sys-on-surface-variant);
      margin: 0 0 0.75rem;
    }

    .small {
      font-size: 0.8rem;
    }

    .error-state {
      color: var(--mat-sys-error);
    }

    .hostname-row {
      display: flex;
      align-items: center;
      gap: 0.5rem;
      margin-bottom: 0.5rem;
    }

    .fqdn {
      font-size: 1.1rem;
      font-weight: 500;
    }

    .ip-list {
      display: grid;
      grid-template-columns: auto 1fr;
      gap: 0.25rem 1rem;
      margin: 0 0 1rem;
      font-size: 0.875rem;
    }

    .ip-list dt {
      color: var(--mat-sys-on-surface-variant);
    }

    .ip-list dd {
      margin: 0;
      font-family: monospace;
      word-break: break-all;
    }

    .hostname-form {
      display: flex;
      align-items: flex-start;
      gap: 0.75rem;
      flex-wrap: wrap;
    }

    .subdomain-field {
      flex: 1 1 260px;
    }

    .interval-field {
      width: 220px;
    }

    .actions {
      display: flex;
      gap: 0.75rem;
      flex-wrap: wrap;
      margin-top: 0.75rem;
    }

    .snippet {
      background: var(--mat-sys-surface-container);
      padding: 0.75rem;
      border-radius: 8px;
      overflow-x: auto;
      font-size: 0.8rem;
      margin: 0;
    }

    .history-row {
      display: grid;
      grid-template-columns: auto 1fr auto;
      gap: 0.75rem;
      padding: 0.4rem 0;
      border-bottom: 1px solid var(--mat-sys-outline-variant);
      font-size: 0.85rem;
    }

    .history-row:last-child {
      border-bottom: none;
    }

    .history-time, .history-source {
      color: var(--mat-sys-on-surface-variant);
      white-space: nowrap;
    }

    .history-change {
      font-family: monospace;
      word-break: break-all;
    }
  `],
})
export class DdnsComponent {
  protected readonly dataService = inject(DdnsDataService);
  private translate = inject(TranslateService);
  private snackBar = inject(MatSnackBar);
  private fb = inject(FormBuilder);

  /** Latest status from `update-ddns`, or null before it loads. */
  readonly status = signal<DdnsStatus | null>(null);

  /** True while the status is being fetched. */
  readonly loading = signal(true);

  /** True when the status could not be fetched. */
  readonly loadError = signal(false);

  /** True while a change (save, refresh, release) is in flight. */
  readonly busy = signal(false);

  /** Most recent hostname/IP changes of the active household. */
  readonly history = toSignal(this.dataService.history(), { initialValue: [] as DdnsHistoryEntry[] });

  /** `ddns` section to add to the client's config.json. */
  readonly clientSnippet = JSON.stringify(
    { ddns: { enabled: true, update_url: environment.ddnsFunctionUrl } },
    null,
    2,
  );

  readonly form = this.fb.nonNullable.group({
    subdomain: ['', [Validators.required, Validators.pattern(SUBDOMAIN_PATTERN)]],
  });

  /** Exposed to the template. */
  protected readonly formatTimestamp = formatTimestamp;

  constructor() {
    this.refresh();
  }

  /**
   * Saves the hostname typed in the form.
   *
   * @param current - Status the form was shown for (to know whether an IP is already known).
   */
  saveHostname(current: DdnsStatus): void {
    if (this.form.invalid) return;
    const subdomain = this.form.getRawValue().subdomain.trim().toLowerCase();
    this.run(() => this.dataService.saveHostname(subdomain, Boolean(current.ipv4 || current.ipv6)), 'DDNS.SAVE_SUCCESS');
  }

  /** Points the hostname at the public IP of the device this browser runs on. */
  pointToThisDevice(): void {
    this.run(() => this.dataService.pointToThisDevice(), 'DDNS.POINT_HERE_SUCCESS');
  }

  /**
   * Describes a check interval in the largest whole unit: hours when it is a
   * whole number of hours, minutes otherwise.
   *
   * @param minutes - Interval in minutes.
   * @returns Translation key and parameters for the interval's label.
   */
  intervalLabel(minutes: number): IntervalLabel {
    if (minutes === MINUTES_PER_HOUR) {
      return { key: 'DDNS.INTERVAL_OPTION_ONE_HOUR', params: {} };
    }
    if (minutes % MINUTES_PER_HOUR === 0) {
      return { key: 'DDNS.INTERVAL_OPTION_HOURS', params: { hours: minutes / MINUTES_PER_HOUR } };
    }
    return { key: 'DDNS.INTERVAL_OPTION', params: { minutes } };
  }

  /**
   * Saves the IP check interval chosen in the select.
   *
   * @param intervalMinutes - Interval chosen, in minutes.
   */
  setInterval(intervalMinutes: number): void {
    this.run(() => this.dataService.setInterval(intervalMinutes), 'DDNS.INTERVAL_SUCCESS');
  }

  /**
   * Releases the hostname after confirmation.
   *
   * @param current - Status whose hostname will be released.
   */
  release(current: DdnsStatus): void {
    if (!window.confirm(this.translate.instant('DDNS.RELEASE_CONFIRM', { fqdn: current.fqdn }))) return;
    this.run(() => this.dataService.release(), 'DDNS.RELEASE_SUCCESS');
  }

  /**
   * Describes a history entry as "old → new" for the hostname and each IP family that changed.
   *
   * @param entry - History entry to describe.
   */
  describeChange(entry: DdnsHistoryEntry): string {
    const parts: string[] = [];
    if (entry.previous_fqdn && entry.previous_fqdn !== entry.fqdn) {
      parts.push(`${entry.previous_fqdn} → ${entry.fqdn}`);
    }
    if (entry.previous_ipv4 !== entry.new_ipv4) {
      parts.push(`${entry.previous_ipv4 ?? '—'} → ${entry.new_ipv4 ?? '—'}`);
    }
    if (entry.previous_ipv6 !== entry.new_ipv6) {
      parts.push(`${entry.previous_ipv6 ?? '—'} → ${entry.new_ipv6 ?? '—'}`);
    }
    return parts.join(' · ') || entry.fqdn;
  }

  /**
   * Runs a change against `update-ddns`, then reloads the status.
   *
   * @param action - The request to perform.
   * @param successKey - i18n key shown on success.
   */
  private run(action: () => Promise<void>, successKey: string): void {
    this.busy.set(true);
    action()
      .then(() => {
        this.snackBar.open(this.translate.instant(successKey), '', { duration: SNACKBAR_DURATION_MS });
        this.refresh();
      })
      .catch((error: unknown) =>
        this.snackBar.open(this.translate.instant(this.errorKey(error)), '', { duration: SNACKBAR_DURATION_MS }),
      )
      .finally(() => this.busy.set(false));
  }

  /**
   * Maps a failed request to a user-facing i18n key.
   *
   * @param error - What the request rejected with.
   */
  private errorKey(error: unknown): string {
    if (error instanceof HttpErrorResponse) {
      if (error.status === HTTP_CONFLICT) return 'DDNS.ERROR_TAKEN';
      if (error.status === HTTP_BAD_REQUEST) return 'DDNS.ERROR_INVALID';
    }
    return 'DDNS.ERROR';
  }

  /** Reloads the status and syncs the form with the current hostname. */
  private refresh(): void {
    if (!this.dataService.isDeployed) {
      return;
    }
    this.dataService
      .getStatus()
      .then((status) => {
        this.status.set(status);
        this.loadError.set(false);
        this.form.reset({ subdomain: status.subdomain });
      })
      .catch(() => this.loadError.set(true))
      .finally(() => this.loading.set(false));
  }
}
