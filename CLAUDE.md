# CLAUDE.md

## Project

Django 5.2 + DRF backend for Arbisoft's internal "Sessions Portal" (recorded sessions/events with video, tags, playlists, presenters). Python 3.12, PostgreSQL required (uses `django.contrib.postgres` trigram search, so SQLite won't work). Celery + Redis are used for Google Drive video imports and for finalizing resumable uploads.

## Commands

```bash
# Setup (README.md has the full macOS walkthrough)
cp arbisoft_sessions_portal/settings/local.example.py arbisoft_sessions_portal/settings/local.py  # gitignored
pip install -r requirements/base.txt -r requirements/dev.txt   # dev.txt does NOT include base.txt
python manage.py migrate
python manage.py runserver

# Tests (settings: arbisoft_sessions_portal.settings.test, needs a reachable Postgres)
pytest --cov --cov-report=term                                  # CI command; coverage must stay >= 80%
pytest events/tests/test_apis.py::TestClassName::test_name      # single test
pytest -k "search"                                              # by keyword

# Lint (this is exactly what CI runs: pylint + pycodestyle + isort --check over `events users`)
tox -e quality
tox -e isort                                                    # auto-fix import ordering

# Docker (django + db + redis + celery + celery-beat; entrypoint.sh runs migrate; in bash UID is read-only: `export UID` instead)
export GID=$(id -g) UID=$(id -u) && docker-compose up --build
docker-compose --profile dev up lint
docker-compose --profile dev up test

# Local worker for ordinary tasks, uploads and media backfill
celery -A arbisoft_sessions_portal worker -Q celery,media -l info

# Management commands (events/management/commands/)
python manage.py check_videoasset_status --recent 24 --processing   # status of video assets
python manage.py prepopulate_events data.csv --dry-run              # CSV import; queues Drive downloads on Celery
```

API docs are served at `/api/docs/` (Swagger) and `/api/redoc/`.

## Architecture

Two Django apps, both exposing a versioned API under `/api/v1/<app>/` with a `v1/` subpackage holding that app's `serializers.py`, `views.py`, `urls.py` (plus `filters.py`, `pagination.py`, `utils.py`, `uploads.py`, `streaming.py`, `transcoding.py` in `events`). New API versions should be a sibling package, not edits to `v1`.

- **`users`** extends Django User with profiles, Google subject bindings, reconciliation history, installations, rotating session families, proof and push ledgers, platform policy and notifications. Web Google userinfo login can bind an existing unclaimed email. Mobile ID-token login uses verified bindings. Keep the staff and review environments isolated. See [operator checks](docs/mobile/infra-changes.md).
- **`events`** owns the catalog, slug claims, media, view receipts, publication candidates and download licences. Build list, detail and media access through `events/visibility.py`. Use `events/services/eligibility.py` for protected writes and licence invalidation.

DRF defaults to `WebJWTAuthentication` and `IsAuthenticated`. Shared endpoints opt into `MobileJWTAuthentication`. Body credential endpoints validate the submitted proof. Protected media receivers validate signed grants. Staff writes additionally use `IsStaffPermission`.

### Event creation is a two-step flow
Staff upload through `POST /videoassets/`. Multipart returns an unattached `PROCESSING` asset. After the worker marks it `READY`, `POST /` with `video_asset_id` creates a published session and attaches it. Admin uploads use the same worker. Drive imports dispatch after commit.

### Resumable uploads
Large videos go through `/api/v1/events/videoassets/` (JSON `POST` starts a session, `videoassets/<uuid>/` takes chunks; multipart `POST` is still the single-request upload). Logic is in `events/v1/uploads.py` (`UploadSession` model), finalization in the `events.tasks.finalize_upload_session` Celery task. The committed `offset` is the source of truth and only moves after the chunk is fsynced under a row lock. Finalization also converts every upload to H.264/AAC MP4 (`events/v1/transcoding.py`) outside any transaction; `convert_videoassets` backfills older assets. See `UPLOADS.md` (finalization and locking) before changing any of it; `cleanup_upload_sessions` runs hourly via `CELERY_BEAT_SCHEDULE`, so a `celery beat` process (the `celery-beat` compose service) must be running.

### Things that are easy to trip over
- **Media processing** runs in Celery. Admin uploads, multipart saves and completed Drive downloads queue `normalise_upload` on `media` after commit. Late acknowledgement, bounded retries and the hourly `fail_stale_uploads` sweep cover interruptions. The worker probes, decodes, converts if required and settles the current source through `change_asset`. Replacing bytes invalidates affected licences. Certifying unchanged history preserves the media version. Install ffmpeg and ffprobe on workers.
- **Offline downloads** use `events/services/downloads.py` for issue and cancellation, `events/services/licenses.py` for revocation and reviewer limits, and `events/services/validation.py` for per-licence validation and reconciliation. `events/v1/download_urls.py`, `events/v1/downloads.py` and `events/v1/download_serializers.py` define the mobile API. Signed MP4 and WebVTT GETs use `events/v1/admission.py` before either delivery path in `events/v1/playback.py`. `events/middleware.py` bounds error bodies.
- **Media jobs** use `events/renditions.py` and `events/thumbnails.py`. Schedule after commit through eligibility. `events/management/media_backfill.py` shares batching for `backfill_renditions` and `backfill_thumbnails`. Check [offline media](README.md#offline-media) before cutover.
- **Video bytes are never served from `MEDIA_URL`.** `EventSerializer.video_file` and `VideoAssetSerializer.video_file` return the path of the authenticated `video-asset-stream` route (`events/v1/streaming.py`, Range-aware); don't expose `video_file.url` (the multipart `VideoAssetCreateSerializer` takes `video_file` write-only for the same reason). Debug mode only serves `/media/thumbnails/` and `/media/captions/`.
- **Stored video and thumbnail names are random UUIDs** (`events.models.unguessable_upload_name`, the `upload_to` of both fields); never store a client filename. `rename_media_files` renames older files.
- **Event URLs** use unique nonempty canonical claims reserved before insertion. Ordinary title edits preserve URLs. Run `python manage.py rename_event EVENT_ID "New title"` to explicitly change both title and canonical slug. It retains the old alias and honors `EVENT_WRITES_FROZEN`. Reserved and ambiguous claims cannot be reused.
- **Storages are module-level `FileSystemStorage` instances** built from `MEDIA_ROOT` at import time in `events/models.py` (`videos/`, `thumbnails/`, `captions/`). Tests that upload files must use the `media_storage` fixture, which monkeypatches the `video_file` and `thumbnail` field storage (not `captions_file`) to a tmp dir.
- **Tests** default to a schema built from models. Run `TEST_USE_MIGRATIONS=1 pytest events/tests/test_migration_roundtrip.py` separately to verify historical PostgreSQL rollback and reapplication.
- **Settings** load the local environment, optional local overrides and mobile policy in `settings/base.py`. Debug accepts `1`, `true` or `yes` and is forced off on review. Tests use PostgreSQL with in-memory cache and broker settings.
- Models use `on_delete=DO_NOTHING` for `Event` FKs, and `EventAdmin` disables deletion.
- Event search (`EventFilter.filter_search`) is trigram similarity (threshold 0.3) OR `icontains` across title/description plus playlist/tag/presenter name matches, ordered by `-event_time`; list endpoint only returns events that have at least one video.

## Conventions

Style (line length, import order, pylint limits) is enforced by `tox -e quality`; run it rather than memorising it. Detailed standards live in `.claude/rules/` (most load automatically when you touch matching files) — read the matching file before the work:

| File | Read before |
|------|-------------|
| `backend-django.md` | views, serializers, models, queries, migrations, Celery tasks |
| `backend-python.md` | any Python change (naming, comments, error handling, logging) |
| `testing.md` | writing or changing tests |
| `security.md` | auth, permissions, uploads, input validation |
| `branching.md` | commits and PRs |

- Use `logging.getLogger("asp_api")` — the only logger with handlers (`api.log` / `api_error.log`).
- Claude config (`.claude/`, this file) must track the code: after a feature or review run `/config-maintain`; `python3 .claude/scripts/audit_config.py` is the quick drift check.
- `DATABASE_DESIGN.md` has the ER diagram of the schema; update it in the same change as a model change.
- **Confirm with the user before changing** `users/v1/views.py` login flows, `GoogleUserInfoService`, `users/permissions.py`, or JWT/CORS/`ALLOWED_HOSTS`/`ALLOW_ONLY_INTERNAL_USERS` settings.
