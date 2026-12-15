# Playback rollout

## Progress

Set `PROGRESS_COLLECTION_ENABLED=1` on staff only after PO-6 approval. It defaults off and review always disables collection. Web requires this approval. Mobile also requires `continue_watching` on its registered platform. A disabled client receives 403 `disabled` on progress routes and no resume fields on playback. Daily retention continues independently.

Send the operation in BE-3.1 to PUT /api/v1/me/progress/{event_id}/. For POST /api/v1/me/progress/batch/ put the event_id in each item. Results preserve input order and include status alongside the single-operation body. A 409 revision_conflict includes the current snapshot in canonical. Use a new mutation ID for a new operation. A mismatched current asset or version returns 409 media_changed. Submit whole seconds and the server duration. Set completed at 95 percent or with at most 30 seconds remaining. After restarting a completed recording below 30 seconds, keep that seek local. Send one `restart=true`, `completed=false` operation at the first unfinished checkpoint at or beyond 30 seconds. That mutation records the reset and clears completion together. Later checkpoints use `restart=false`. Web and mobile should replay [the restart sequence](progress-restart.json) in their contract tests.

For a missing row, revision conflict returns revision and position zero, completed false, and null origin and receipt time. Adopt the canonical state on conflict. Preserve local resume on transient failures, retrying the identical mutation after recovery. An authenticated identical retry returns its stored result even if the recording has since changed or become hidden.

## Caption cutover

Run `python manage.py convert_captions` on the migrated database and shared media volume before routing traffic to the new web workers. It retains SRT files, skips completed assets, reports failed IDs and exits nonzero on any failure. Correct the original or replace the attachment and rerun. Conversions change the media epoch, invalidating grants and offline rights. The first WebVTT file uses captions/{asset}/en.vtt. Replacements use a fresh subdirectory so an admitted request cannot read newer bytes. Complete the Phase 2b paired browser matrix in the infrastructure runbook before removing aliases.

## Adaptive playback

Enable hls only with a flag minimum of 1.1.0 or later. Registered mobile clients need a qualifying app version. Web playback may request the same signed master when enabled. The grant is checked against live policy and current access on every request. Keep nginx media routes and MIME types in sync with the infrastructure runbook. Run the media queue with concurrency one on the shared media mount.

Publication and replacement queue the current certified source. A first play can queue a historical recording or retry failed work. The MP4 remains available when generation is disabled, space falls below 30 percent, the 20-job queue is full or the source is smaller than 360p. No bulk generation is scheduled. HlsPackage tracks reservations and published segment counts. A later admission recovers abandoned slots after the transcode timeout plus one hour for running jobs. Pending reservations allow for all 20 jobs in the queue. Generated packages use MEDIA_ROOT/hls/{asset}/{version}. Confirm Cast track switching, seeking, expiry followed by renewal from a fresh master, and reconnection against the paired proxy before enabling the flag.
