# Playback rollout

## Progress

Set `PROGRESS_COLLECTION_ENABLED=1` on staff only after PO-6 approval. It defaults off and review always disables collection. Web requires this approval. Mobile also requires `continue_watching` on its registered platform. A disabled client receives 403 `disabled` on progress routes and no resume fields on playback. Daily retention continues independently.

Send the operation in BE-3.1 to PUT /api/v1/me/progress/{event_id}/. For POST /api/v1/me/progress/batch/ put the event_id in each item. Results preserve input order and include status alongside the single-operation body. A 409 revision_conflict includes the current snapshot in canonical. Use a new mutation ID for a new operation. A mismatched current asset or version returns 409 media_changed. Submit whole seconds and the server duration. Set completed at 95 percent or with at most 30 seconds remaining. After restarting a completed recording below 30 seconds, keep that seek local. Send one `restart=true`, `completed=false` operation at the first unfinished checkpoint at or beyond 30 seconds. That mutation records the reset and clears completion together. Later checkpoints use `restart=false`. Web and mobile should replay [the restart sequence](progress-restart.json) in their contract tests.

For a missing row, revision conflict returns revision and position zero, completed false, and null origin and receipt time. Adopt the canonical state on conflict. Preserve local resume on transient failures, retrying the identical mutation after recovery. An authenticated identical retry returns its stored result even if the recording has since changed or become hidden.

## Caption cutover

1. Deploy with `PROTECTED_MEDIA=0` (Phase 2a, the default on staff). Keep the VPN-only caption and thumbnail aliases. Review always uses protected media.
2. Run `python manage.py convert_captions --dry-run`, correct failed IDs and run `python manage.py convert_captions` on the shared media volume until it exits zero. Existing WebVTT is skipped. The asset admin shows the retained SRT key in `captions_source`. Conversion bumps the media version, invalidates offline rights and starts a new progress history. Finish before enabling `downloads`, progress or HLS.
3. After both caption and thumbnail backfills, switch them together with `PROTECTED_MEDIA=1` (Phase 2b). Re-run the four browser and upstream combinations in the infrastructure runbook. Before Phase 3b, roll back with the flag off and `MEDIA_SERVE_MODE=django` under VPN if needed.
4. Remove both aliases only after the matrix passes (Phase 3b). From then on keep the flag on, including during rollback to Django serving.

## Adaptive playback

Enable hls only with a flag minimum of 1.1.0 or later. Registered mobile clients need a qualifying app version. HLS requires a live mobile family. Web uses the VPN BFF with its web JWT for MP4 streaming. Only thumbnail and web caption grants may omit the session. The grant is checked against live policy and current access on every request. Keep nginx media routes and MIME types in sync with the infrastructure runbook. Run the media queue with concurrency one on the shared media mount.

Publication and replacement queue the current certified source. A first play can queue a historical recording or retry failed work. The MP4 remains available when generation is disabled, space falls below 30 percent, the 20-job queue is full or the source is smaller than 360p. No bulk generation is scheduled. HlsPackage tracks reservations and published segment counts. A later admission recovers abandoned slots after the transcode timeout plus one hour for running jobs. Pending reservations allow for all 20 jobs in the queue. Generated packages use MEDIA_ROOT/hls/{asset}/{version}. On both Cast and AVPlayer, seek to a known cue and verify it renders within ±100 ms of the expected media time before rollout. Confirm Cast track switching, seeking, expiry followed by renewal from a fresh master, and reconnection against the paired proxy before enabling the flag.

A failed version waits 1, 2, 4 and 8 minutes before successive retries. After five failures the worker logs an `asp_api` error. Investigate the recording and encoder, then replace faulty media or reset the failed row’s attempts and failure time after correcting the cause. The MP4 stays available.

Caption-only edits pin the previous READY ladder while the new version waits for admission or retries. The worker probes the unchanged source, hard-links the immutable video objects on the shared filesystem, and rebuilds the master and subtitle track under the normal lease. The media volume must support hard links. Link failures follow normal retry and alert handling without starting another encode.

The hourly `prune_hls` task runs even with adaptive playback disabled. Replacement, detachment, decertification, archive and deletion retire the old version. A seven-hour grace period exceeds the six-hour grant cap. Cleanup removes only retired trees and abandoned temporary work directories. Keep the worker and beat deployments on the same media volume.
