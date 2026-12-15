# Mobile backend operations

Start with the [infrastructure checklist](session-portal-internal-be-0.md). The backend alone cannot establish that the paired proxy, scheduler, workers and network isolation are ready. Staff stays VPN-only. Review uses synthetic data and isolated credentials, with Google, Directory, progress collection and remote push delivery disabled.

## Rollout order

1. Follow the [identity gate](infra-changes.md#google-binding-gate) and [rollout checks](infra-changes.md#rollout-checks). Freeze writes while migrating. Apply the complete migration chain before starting workers or enabling features.
2. Configure [runtime and queues](infra-changes.md#runtime) and the [nginx allowlist](infra-changes.md#nginx). Run one beat scheduler. Keep a default worker for maintenance, a single-concurrency media worker for MP4, posters and HLS, and a push worker for publications, repair, delivery and revocation.
3. Audit and normalize existing media. Complete the [caption conversion and paired cutover](playback.md#caption-cutover) and [offline media backfills](../../README.md#offline-media). Converting SRT changes media versions, invalidates old licences and starts new progress history. Finish before enabling downloads, progress or HLS.
4. Verify both media serving modes and enable downloads per platform. Follow the independent gates for [progress](playback.md#progress), [adaptive playback](playback.md#adaptive-playback), [engagement](infra-changes.md#engagement-workers) and [Workspace offboarding](directory.md).

## Release policy

The iOS and Android policies default to `0.0.0` for both `min_supported_version` and `latest_version`. Set a minimum explicitly to require an upgrade. A feature-specific minimum such as HLS 1.1.0 applies independently.

Record each platform's settings before migrating. Migration `users.0009` changes a pair of `1.0.0` values to `0.0.0`. Reversing it changes a pair of `0.0.0` values to `1.0.0`. Both directions preserve mixed pairs. The database has no history to distinguish a deliberately configured pair identical to a default. Restore any such intentional policy before opening access. Check `GET /api/v1/app-config/?platform=ios&version=0.1.0` and the Android equivalent after caches expire.

## Client checks

Use the [restart sequence](progress-restart.json) for web and mobile progress and the [push preview vectors](push-ecies-vectors.md) for native decryption. Verify playback and caption timing on receivers before enabling HLS.
