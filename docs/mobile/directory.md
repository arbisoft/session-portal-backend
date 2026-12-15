# Workspace offboarding

Enable on staff only. Use a domain-wide delegated service account with only the [Directory user read-only scope](https://developers.google.com/workspace/admin/directory/reference/rest/v1/users/list). Mount its credentials read-only outside the checkout. Set the following in the service and worker environments.

| Setting | Value |
| --- | --- |
| DIRECTORY_ENABLED | 1 on staff after provisioning, 0 by default and always on review |
| DIRECTORY_CREDENTIALS_FILE | Absolute path of the mounted service-account JSON |
| DIRECTORY_ADMIN | Delegated Workspace administrator with tenant-wide user read access |
| DIRECTORY_CUSTOMER | Immutable Workspace customer ID covering all domains |
| DIRECTORY_MIN_POPULATION | Required positive lower bound from the staff inventory. Missing or nonpositive values quarantine the run before contacting Google |
| DIRECTORY_MAX_DISABLE | Absolute upper limit per run, default 5 |

Beat runs the sync at 02:00 UTC. Run the first sync with `celery -A arbisoft_sessions_portal call users.tasks.sync_directory`. The staff health endpoint reports `directory_age_seconds` and `directory_stale`. Alert when stale is true, including before the first success and after 24 hours. The API remains live while its dependencies are healthy. The 15-minute monitor also reports stale data and quarantines a worker abandoned for an hour. Route asp_api error alerts to the staff on-call rotation. Confirm the alert path before GA.

Every page must contain valid immutable subjects for this customer and explicit activity flags. Missing linked users must appear in the separate paginated deleted collection with a deletion timestamp. Only confirmed denials affect active linked principals. Email addresses never select accounts. Directory never reactivates accounts. The current complete snapshot replaces its predecessor and older runs retain counts and timestamps only.

The absolute disable cap also has a 10 percent relative limit with a one-user floor. A tenant-size change greater than 10 percent with a one-user floor, an unexpected count, conflicting states, failed pagination or an ambiguous absence quarantines the entire run. A failed run retries from the beginning five times at 15-minute intervals. Check the safe reason on DirectoryRun and the provider's quota, customer, delegation and inventory before retrying. Resolve legitimate large departures through verified individual deactivations. A quarantined run cannot move the successful watermark.

## Accounts outside the deleted-user window

An empty deleted collection cannot confirm removal. For `unconfirmed_deletion`, use the logged run ID in a restricted Django shell to inspect `DirectoryRun.objects.values("unconfirmed_count", "unconfirmed_user_ids").get(pk=RUN_ID)` from `users.models`. These are internal user PKs. Keep them out of logs and tickets.

Verify each linked identity individually in the Workspace Admin console and confirm the departure with the tenant administrator using the immutable binding and offboarding records. Absence alone is insufficient. For a confirmed departure, clear **Active** on the corresponding portal user in Django admin and save normally so session and licence revocation runs. Never use a bulk update. Escalate unresolved identities to the tenant administrator and correct bad bindings through identity reconciliation. Start another full sync and check the new successful watermark and disabled count. Inactive users are excluded from the next lookup.
