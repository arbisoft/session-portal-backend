# Paired change for session-portal-internal

**Open release blocker.** BE-0 remains incomplete until the infrastructure repository merges this change and operators verify its rendered configuration. This record tracks the dependency locally. No infrastructure merge has been verified.

Use the [cutover runbook](infra-changes.md) for the backend contract. The infrastructure owner should attach the reviewed change and acceptance results to this record before closing it.

| Scope | Required evidence in the infrastructure change |
| --- | --- |
| BE-0.7 | Serve the association files only for the approved host and mode. Verify both document types, response headers and rejection on unapproved hosts. |
| BE-0.10 | Render the method and route allowlist in `ansible/templates/nginx/sessions.conf.j2`. Test staff VPN isolation, default denial, malformed paths and the separate review origin. Verify the internal media and media_cors aliases with ranges, preflight, missing grants and direct requests. |
| BE-0.10 | Verify the safe access log map and restricted error sink with sentinel query, authorization and referrer values. Confirm no secrets reach logs on errors or internal redirects. |
| BE-0.13 | Render a single beat scheduler, the default worker, a single-concurrency media worker and a push worker. Verify the shared volumes, heartbeat expiry, queue routing and isolated review credentials. |
| Cutover | Record the merged infrastructure revision, configuration validation, environment-specific acceptance results and rollback check. Require the staff identity gate and historical media audit before enabling mobile access. |

The backend test suite can check consistency with the documented route matrix. Only the infrastructure review and integration checks can establish what nginx and the workers actually run.
