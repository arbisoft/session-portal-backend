# Resumable video uploads

Staff upload large videos (default limit 20 GiB) in small chunks. Progress is stored on the server, so a dropped connection, a browser refresh or a server restart only costs the chunk that was in flight.

The older single-request upload is the same `POST /api/v1/events/videoassets/` with a `multipart/form-data` body. It returns a `PROCESSING` asset. The media worker settles it as `READY` or `FAILED` after commit. Only READY assets can be attached. A JSON body on that endpoint creates a resumable session instead.

Admin uploads, multipart uploads and completed Drive downloads share the `media` queue. The worker acknowledges after processing, requests redelivery on worker loss and retries database or storage exceptions up to three times with backoff. A source file lock prevents concurrent conversions. Every hour, Celery beat schedules `fail_stale_uploads` to mark unclaimed `PROCESSING` assets as `FAILED` after `VIDEO_TRANSCODE_TIMEOUT_SECONDS` plus one hour from the first worker attempt (six hours by default). Retries keep that timestamp. A replacement starts with a fresh window. Queue wait, including a backfill backlog, never counts. Monitor queued uploads separately and re-dispatch any lost before the first worker attempt.

Set the same `VIDEO_TRANSCODE_TIMEOUT_SECONDS` on every worker sharing the Redis broker. The broker visibility timeout covers three passes (source decode, conversion and output decode) plus one hour of grace, 16 hours by default. A lost worker connection can delay redelivery for that long.

## Protocol

An application-managed offset protocol modelled on [tus](https://tus.io/protocols/resumable-upload) (`Upload-Offset`, `application/offset+octet-stream`, `Upload-Checksum`). It is **not** a conforming tus server: it has no `HEAD`/`OPTIONS` discovery and uses JSON responses. The stack has no object storage (files live on a shared media volume) and requests pass through the Next.js backend-for-frontend (BFF) proxy, so a small, explicit protocol was chosen over adding a tus dependency.

All endpoints are under `/api/v1/events/videoassets/`, the same path as the single-request upload, require a JSON Web Token (JWT), and are staff-only (`IsStaffPermission`). A session belongs to the user who created it; anyone else gets `404`.

| Method and path | Purpose |
| --- | --- |
| `POST /videoassets/` (JSON body) | Create a session. Body: `filename`, `file_size`, optional `checksum_sha256` (hex), optional `client_key` (8-64 chars `[A-Za-z0-9_-]`). `201`, or `200` with the existing session when the same `client_key` is replayed with the same `filename` and `file_size`. A replay that supplies a `checksum_sha256` must match the stored one; a session created without a checksum cannot be replayed with one (`409 client_key_conflict`), so a `200` never implies whole-file verification that will not happen. A replay without a checksum is accepted and keeps the stored one. |
| `GET /videoassets/` | The caller's unfinished uploads (`UPLOADING` and not past `expires_at`), newest first, as a plain JSON array of session representations. This is what the upload page lists so a user can **continue** (select the same file, then `GET`/`PATCH` the session) or **delete** (`DELETE`) an interrupted upload. Closed, expired and other users' sessions are never listed. Throttled with the `upload_status` scope. |
| `GET /videoassets/<id>/` | Authoritative status. `offset` is the number of contiguous bytes to **not** send again. Also sent as the `Upload-Offset` header. |
| `PATCH /videoassets/<id>/` | Append one chunk. Headers: `Content-Type: application/offset+octet-stream`, `Content-Length`, `Upload-Offset` (must equal the server offset), optional `Upload-Checksum: sha256 <base64>`. Body is the raw bytes. |
| `DELETE /videoassets/<id>/` | Cancel and delete the partial file. Idempotent. `409 session_not_active` while the file is `FINALIZING`; cancelling a session that is already cancelled, expired or failed is a no-op (`204`). On a `COMPLETED` session it deletes the asset row, the video and the thumbnail and marks the session `CANCELLED` (this is what "Remove video" does after "Upload complete"); `409 video_in_use` if an event already uses the asset. |
| `POST /videoassets/<id>/finalize/` | Re-queue finalization (`202`, or `503 queue_unavailable` if the broker is down). Idempotent. Only needed if the task was lost. `409 session_not_finalizable` unless the session is `FINALIZING` or `COMPLETED`. |

Session representation: `id`, `filename`, `file_size`, `offset`, `upload_status`, `error_code`, `video_asset_id`, `expires_at`, `chunk_size` (recommended), `max_chunk_size`.

`upload_status`: `UPLOADING` → `FINALIZING` → `COMPLETED`, or `FAILED` / `CANCELLED` / `EXPIRED`. Only `COMPLETED` means the video is registered and `video_asset_id` is usable. `FINALIZING` means every byte arrived but the file is still being verified and probed.

Errors are `{"code": ..., "detail": ...}` plus context. Codes the client acts on:

| Status | `code` | Meaning |
| --- | --- | --- |
| 409 | `offset_mismatch` (`offset`) | The chunk does not start at the server offset. Resume from `offset`. |
| 409 | `upload_in_progress` | Another request is writing this session. Retry shortly. |
| 409 | `session_not_active` (`upload_status`) | Already finalizing, completed or failed. |
| 409 | `session_not_finalizable` (`upload_status`) | `finalize` was called for an upload that is not waiting for it. |
| 409 | `too_many_active_uploads`, `client_key_conflict` | Limits at creation. On `too_many_active_uploads` the client lists `GET /videoassets/` and offers to continue or delete one of them. |
| 410 | `session_expired`, `session_cancelled` | Start a new upload. |
| 413 | `chunk_too_large` | Larger than `max_chunk_size`. |
| 400 | `incomplete_chunk`, `chunk_out_of_range` | Body shorter than `Content-Length`, or beyond the declared file size. |
| 415 | `unsupported_media_type` | Wrong `Content-Type`. |
| 422 | `checksum_mismatch`, `invalid_file_signature` | Corrupted chunk, or the first bytes are not a video of the claimed type. |
| 507 | `insufficient_storage` | Not enough disk space, at creation or while writing a chunk. |
| 503 | `queue_unavailable` | The broker is down, so finalization was not queued. Retry `finalize` shortly. |
| 429 | (throttle) | Honour `Retry-After`. |

## Durability and recovery

- The committed `offset` only advances after the chunk was written and `fsync`ed, in the same transaction that holds a row lock (`SELECT ... FOR UPDATE NOWAIT`) taken before the write. Concurrent writers get `upload_in_progress`; they cannot interleave.
- A chunk is all-or-nothing. If the body is cut short, a checksum fails or the disk is full, the partial file is truncated back to the committed offset. At most one chunk is re-sent after a failure.
- Crash after the write but before the commit: the file is longer than the committed offset. The next writer truncates the surplus. The client is never told those bytes were accepted.
- Metadata ahead of disk (partial file lost or shortened): `GET` reports `min(committed offset, bytes on disk)`, and the next `PATCH` lowers the stored offset and answers `offset_mismatch` with the true value.
- Lost acknowledgement: the chunk is committed, the client did not hear. Its retry gets `409 offset_mismatch` with the new offset, and the client continues from there. Bytes are never appended twice.
- Finalization (Celery task `events.tasks.finalize_upload_session`) checks the size, the container signature and, if given, the whole-file SHA-256; converts the file to a browser-playable MP4 (H.264 video, AAC audio; see below) at `videos/<session id>.mp4`; checks the entire output for decodability, duration, codecs and fast start, then creates a `READY` asset. A failed check leaves `video_asset_id` null and the session fails with `processing_failed`. It is idempotent: the destination name is deterministic and the asset row and the session update commit together in one short transaction. No transaction or row lock is open while the file is verified and converted, which can take hours, so the stale-finalization sweep is never blocked by it. Instead the worker holds an exclusive `flock` on the partial file for that time: a second run (a redelivered task, the sweep's re-queue) finds it taken and returns at once, and the kernel releases it if the worker dies. The stuck-session sweep skips a session whose file is currently claimed by a worker. An unreadable partial file is reported in the error log and keeps the session `FINALIZING` until the storage is fixed. All workers therefore need the same view of `RESUMABLE_UPLOAD_ROOT`, as they already do to read the partial file. If the sweep fails a session (`finalize_timeout`) while a conversion is still running, the late result is discarded and its file removed instead of completing the session. Storage errors are retried with backoff; if a worker dies, `cleanup_upload_sessions` re-queues sessions stuck in `FINALIZING`, and fails them with `finalize_timeout` once they pass `RESUMABLE_UPLOAD_FINALIZE_TIMEOUT_HOURS`.
- Failed verification (`size_mismatch`, `checksum_mismatch`, `invalid_file_signature`) deletes the partial file and fails the session; the client must start a new one.

## Security

- Session ids are random UUIDs; access is limited to the owner, other users see `404`.
- The client filename is display-only (directories and control characters stripped). Storage paths are built from the session UUID, never from user input. A finalized upload is named `<session id>.mp4` and bypasses `unguessable_upload_name`; the session UUID is the random part.
- **Every resumable upload is stored as MP4 (H.264 + AAC)**, whatever it arrived as (`events/v1/transcoding.py`). Admin, multipart and Drive workers also normalize incompatible sources. AVI (MPEG-4), WebM (VP8/VP9), ProRes and HEVC MOV files do not play in every browser, and the player always asks for `video/mp4`. Streams that are already H.264 (4:2:0) or AAC are copied (fast, only repackaged); the others are re-encoded (`libx264` CRF 23, `aac` 160k, odd sizes rounded down to even). The index is moved to the front (`+faststart`) so seeking works while streaming. The conversion runs inside finalization, so the session stays `FINALIZING` ("Processing video…") for as long as it takes, which for a large re-encoded file can be a long time and needs CPU on the worker. The output is renamed into place only when complete; a file ffmpeg cannot read or convert fails the session with `processing_failed`, and so does a host that cannot run the conversion (ffmpeg missing, disk full, read-only storage): that fails once instead of being retried, because a retry would repeat hours of work. The partial upload is deleted once the MP4 exists.
- The video detail response carries `video_type`, the media type a player should declare for the stored file (`events/v1/streaming.py::video_playback_type`): the extension map `PLAYBACK_TYPES` is tried first (MP4 and MOV are `video/mp4`, since a MOV declared as `video/quicktime` is skipped by browsers that still play H.264 MOV; WebM is `video/webm`), then `mimetypes` (AVI is platform-dependent), then `video/mp4`. Only the video detail response (`VideoAssetSerializer`) carries the field; it is `""` without a playable video.
- Historical videos can be converted with `python manage.py convert_videoassets [--dry-run] [asset ids]`. The converted file is probed again: an asset that had no duration and was `FAILED` gets one and becomes `READY`, so it can be attached to an event; view counts are preserved. An asset the host cannot process is reported as failed and the run carries on.
- Extension allow-list (`mp4`, `mov`, `avi`, `webm`), magic-byte check on the first chunk and again at finalization, size cap, per-user active-session cap (only sessions that have not passed `expires_at` count, so a lapsed upload never blocks a new one while it waits for the sweep), free-space check that also accounts for space promised to other sessions (sessions past `expires_at` are excluded from that reserved total too).
- Throttle scopes `upload_create` (30/hour), `upload_chunk` (2000/min), `upload_status` (600/min) in `REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']`. The counters live in Django's default cache, which `settings/base.py` points at Redis db 1 (`REDIS_CACHE_URL`, default `redis://redis:6379/1`), so every web worker shares them and Redis must be reachable. `settings/test.py` uses an in-process cache instead.
- Nothing logs file contents, tokens or filenames. Log lines carry the session id (`upload_session_created`, `upload_session_finalized`, `upload_session_failed`, `upload_data_loss`, `upload_cleanup`, ...).
- Not implemented: virus scanning or quarantine (none exists in the product today).

## Settings

All read from the environment (see `settings/base.py`).

| Variable | Default | Notes |
| --- | --- | --- |
| `RESUMABLE_UPLOAD_ROOT` | `arbisoft_sessions_portal/uploads_tmp` (outside `MEDIA_ROOT`, which is `arbisoft_sessions_portal/media`) | Partial files. Must be shared by every web and Celery worker, and must stay outside `MEDIA_ROOT`, which `DEBUG` serves at `/media/`. Finalization always writes a new MP4 into the video storage, whichever volume this one is on. |
| `RESUMABLE_UPLOAD_MAX_FILE_BYTES` | 20 GiB | Keep the frontend `MAX_VIDEO_FILE_SIZE_BYTES` equal. |
| `RESUMABLE_UPLOAD_CHUNK_BYTES` | 8 MiB | Recommended chunk size, returned to the client. |
| `RESUMABLE_UPLOAD_MAX_CHUNK_BYTES` | 16 MiB | Hard per-request cap. |
| `RESUMABLE_UPLOAD_SESSION_TTL_HOURS` | 72 | Sliding: every committed chunk extends it. |
| `RESUMABLE_UPLOAD_MAX_ACTIVE_PER_USER` | 3 | Soft limit. |
| `RESUMABLE_UPLOAD_MIN_FREE_BYTES` | 1 GiB | Free space kept in reserve. An upload is refused (`507 insufficient_storage`) unless free space, minus space promised to other sessions (sessions past `expires_at` excluded), minus this reserve, exceeds the file size. Raise it on production hosts. |
| `RESUMABLE_UPLOAD_FINALIZE_STALE_MINUTES` | 30 | A `FINALIZING` session older than this is re-queued by the sweep. |
| `RESUMABLE_UPLOAD_FINALIZE_TIMEOUT_HOURS` | 6 | A session still `FINALIZING` after this is marked `FAILED` with `error_code` `finalize_timeout` instead of being re-queued again, and its files are removed. |
| `VIDEO_TRANSCODE_TIMEOUT_SECONDS` | 18000 (5 h) | Longest one video conversion may run. Keep it below `RESUMABLE_UPLOAD_FINALIZE_TIMEOUT_HOURS`; at the default it leaves only about 1 h of the 6 h finalize window for everything else (queueing, verification, the checksum read, the thumbnail). A conversion that times out fails the session with `processing_failed`. |
| `RESUMABLE_UPLOAD_RETENTION_DAYS` | 7 | Closed sessions are purged after this. |

## Cleanup

`python manage.py cleanup_upload_sessions` (or the Celery task `events.tasks.cleanup_upload_sessions`) expires sessions past their TTL, re-queues stalled finalizations (and fails those stuck past `RESUMABLE_UPLOAD_FINALIZE_TIMEOUT_HOURS`), deletes old closed rows and removes partial files that no active session owns (older than one hour). `CELERY_BEAT_SCHEDULE` in `settings/base.py` runs the task hourly, and the `celery-beat` service in `docker-compose.yml` starts the scheduler. Outside Docker, run `celery -A arbisoft_sessions_portal beat -l info` next to the worker, or call the management command hourly from cron. Run only one beat process.

## Infrastructure limits to check

The repository contains no reverse-proxy or production server configuration, so these could not be verified here:

- Reverse proxy / ingress: request body limit of at least `RESUMABLE_UPLOAD_MAX_CHUNK_BYTES` (nginx `client_max_body_size 16m;` or more). nginx's default of 1 MB rejects every chunk. The proxy does not need a 20 GiB body limit, because no single request carries the whole file.
- Application server: a request timeout long enough for one chunk at the slowest expected uplink (an 8 MiB chunk at 1 Mbit/s takes about 70 s). Django reads the body in 1 MiB blocks and never buffers a chunk in memory.
- Disk: free space of at least the largest expected upload plus `RESUMABLE_UPLOAD_MIN_FREE_BYTES`, on the volumes holding `RESUMABLE_UPLOAD_ROOT` and `MEDIA_ROOT`.
  Whether or not the upload root and the video storage share a volume (they do not in `docker-compose.yml`), finalization always writes a full new MP4 (the partial file is deleted only afterwards), so the video storage volume needs roughly the file size (up to 20 GiB) plus `RESUMABLE_UPLOAD_MIN_FREE_BYTES` headroom at finalize time. This is not checked up front; the free-space guard only looks at `RESUMABLE_UPLOAD_ROOT`.
- Celery workers must consume both the default and `media` queues and must mount the same volumes as the web containers. In `docker-compose.yml` both mount `./media` and the `asp-uploads` volume (`/app/arbisoft_sessions_portal/uploads_tmp`).

## Known limitations

- Finalization re-reads the file once when a whole-file checksum was supplied (and ffmpeg reads it again), and re-encoding a large file can take hours, up to `VIDEO_TRANSCODE_TIMEOUT_SECONDS`, after the last chunk. The UI shows a "processing" state.
- The active-session limit and the free-space check are not transactional; simultaneous creations can overshoot slightly.
- Chunks are sequential per session. Parallel part uploads are not supported.
- The partial file is written through the application server, not directly to object storage.
