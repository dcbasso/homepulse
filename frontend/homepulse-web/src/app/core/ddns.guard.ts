import { inject } from '@angular/core';
import { CanActivateFn, Router } from '@angular/router';
import { map, take } from 'rxjs';
import { HouseholdContextService } from './household-context.service';

/**
 * Functional route guard for the DDNS screen: lets through only members of
 * an active household that holds the `ddns` permission (ADR 0012), sending
 * everyone else to the dashboard. A UX guard only — `update-ddns` enforces
 * the same permission server-side. Runs after `authGuard`/`householdGuard`.
 */
export const ddnsGuard: CanActivateFn = () => {
  const householdContext = inject(HouseholdContextService);
  const router = inject(Router);

  return householdContext.activeHousehold$.pipe(
    take(1),
    map((household) => (household?.permissions.ddns === true ? true : router.createUrlTree(['/dashboard']))),
  );
};
