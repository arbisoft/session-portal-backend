# Playback rollout

## Progress

Leave both platform flags for `continue_watching` off until PO-6 approval. Each mobile client uses its registered platform. The web player shares the feature when either platform is enabled. Turning both off immediately blocks reads and writes with 403 `disabled` and removes all four resume fields. Daily retention continues to run.

Send the operation in BE-3.1 to PUT /api/v1/me/progress/{event_id}/. For POST /api/v1/me/progress/batch/ put the event_id in each item. Results preserve input order and include status alongside the single-operation body. A 409 revision_conflict includes the current snapshot in canonical. Use a new mutation ID for a new operation. A mismatched current asset or version returns 409 media_changed. Submit whole seconds and the server duration. Set completed at 95 percent or with at most 30 seconds remaining. Restart below 30 seconds marks a reset. The previous completion clears when playback reaches the 30-second continue threshold again.

## Caption cutover

Run `python manage.py convert_captions` on the migrated database and shared media volume before routing traffic to the new web workers. It retains SRT files, skips completed assets, reports failed IDs and exits nonzero on any failure. Correct the original or replace the attachment and rerun. Conversions change the media epoch, invalidating grants and offline rights. The first WebVTT file uses captions/{asset}/en.vtt. Replacements use a fresh subdirectory so an admitted request cannot read newer bytes. Complete the Phase 2b paired browser matrix in the infrastructure runbook before removing aliases.
