---
paths:
  - "events/**/*.py"
  - "users/**/*.py"
  - "arbisoft_sessions_portal/**/*.py"
---

# Backend — Django Rules

## Layout

- Each app exposes a versioned API under `<app>/v1/` (`serializers.py`, `views.py`, `urls.py`; `events` also has `filters.py`, `pagination.py`, `utils.py`, `uploads.py`, `streaming.py`, `transcoding.py`).
- A new API version is a sibling package (`v2/`), never an edit that changes the contract of `v1`.
- `users/models.py` extends Django User with identity, profile, installation, session, registration, configuration and notification state. Shared staff permissions live in `users/permissions.py`.

## View Discipline

- Views handle request flow: parse input, call helpers, return response.
- Keep a view scoped to its endpoint. Do not pack validation + persistence + formatting into one method.
- Logic shared across endpoints goes to `<app>/v1/utils.py`, model methods, or queryset helpers.
- Do **not** create `services.py` by default. Avoid thin pass-through wrappers. `arbisoft_sessions_portal/services/` is reserved for external-system clients (Google).
- Use `get_object_or_404()` — no manual `try: .get() except DoesNotExist`.
- Use generic DRF views (`ListAPIView`, `CreateAPIView`, ...) for CRUD, `APIView` for one-off endpoints.
- Query-param filtering belongs in a `django_filters` `FilterSet` (`events/v1/filters.py`). When a view needs a bare param, validate it through a serializer instead of `request.query_params.get()` + manual casting.
- Annotate every endpoint with `drf_spectacular` `@extend_schema` (precedent: `events/v1/views.py`) so `/api/schema/` stays accurate; the web client's TypeScript models are maintained by hand from it.
- Default to authenticated web JWT access. Opt shared endpoints into mobile authentication explicitly. Body credentials and signed grants have separate validation. Keep staff writes behind `IsStaffPermission`.

## Query Optimization

- `select_related()` for ForeignKey / OneToOne, `prefetch_related()` for M2M / reverse FK. Check serializers and properties, not just the view.
- No N+1 — `SerializerMethodField`s and model properties must use prefetched data (`.all()`, not `.filter()`). See the `django-query-optimisation` skill.
- Event list/detail endpoints traverse `creator`, `tags`, `playlists`, `presenters`, and the reverse `videos` relation; any new field on them needs matching `select_related`/`prefetch_related`. `Event.objects.with_card_data()` (`EventQuerySet` in `events/models.py`) owns that prefetch set: build every queryset that feeds `EventSerializer` from it and extend it when a serializer field is added. `.first()` and `.filter()` on a related manager bypass the prefetch cache; read the prefetched `.all()` instead (precedent: `Event.playable_video`).
- `bulk_create()` / `bulk_update()` for batches — never loop-save.
- `.only()` / `.defer()` or `values()` on hot paths when full rows are not needed (see `VideoAssetIncrementViewCountView`).
- Use `events/services/eligibility.py` to change eligibility, associations and media or increment view counts. Querysets reject direct protected mutations. Filter prefetched media through `events.visibility.playable_assets`.

## Serializers

- Serializers handle validation and representation only — no side effects (emails, writes to other models).
- Separate serializers for list / detail / create when field sets differ (`EventCreateSerializer`, `VideoAssetCreateSerializer`).
- Use `read_only_fields`.
- A create/update serializer that writes a field gated by a business rule must enforce the rule in `validate()` / `validate_<field>()`. Permission classes only say whether the caller may hit the endpoint.
- Do not duplicate validation that belongs in model `clean()` or field validators (e.g. the `VideoAsset.video_file` extension validator).

## Models

- Every model needs `__str__()`.
- Prefer database-level constraints (`unique_together`, `CheckConstraint`) over app-only validation.
- `db_index=True` on fields used in frequent filters and lookups.
- Define `Meta.ordering` only when necessary.
- `Event` foreign keys use `on_delete=DO_NOTHING` and `EventAdmin` disables deletion — keep new relations consistent with that choice and say why if they differ.
- `Event.save()` reserves a unique canonical claim through `events/slugs.py` before insertion. Use `rename_event` to change it and preserve the alias. Respect the write freeze.
- File fields use the module-level storages in `events/models.py`; don't instantiate storages in views or serializers.
- Stored names of video and thumbnail files come from the server, never the client filename: set `upload_to=unguessable_upload_name` (`events/models.py`, used by `VideoAsset.video_file` and `thumbnail`) on any new media field that serves private content. `captions_file` is the one field without it.

## Migrations

- Any model, field, constraint, or relation change ships with its migration in the same PR.
- Tests default to disabled migrations. Use `TEST_USE_MIGRATIONS=1` for migration tests, including the populated slug rollback and reapplication in CI.
- Data backfills use a data migration, not an ad-hoc script. Keep schema and data in separate files. Exception: a backfill that moves or converts files on disk (or runs for hours) is a resumable, idempotent management command with `--dry-run`, because a migration cannot roll files back with the transaction (precedents: `convert_videoassets`, `rename_media_files`). Pair it with the schema migration and document it in the README or `UPLOADS.md`.
- Watch for: NOT NULL without default on populated tables, irreversible `RunPython`, rename-and-use in one PR, new Postgres extensions (the test DB creates `pg_trgm` in `conftest.py`, not through migrations).
- Migrations must stay backwards-compatible with the code currently deployed (PR template requirement).

## Celery Tasks

- Queue admin uploads, multipart uploads and downloaded Drive files on `media` after commit. Drive download, resumable finalization and cleanup also use Celery. Recheck the source and status before settlement so redelivery cannot overwrite a newer asset.
- Dispatch from inside a transaction with `transaction.on_commit(partial(task.delay, ...))` so the worker never sees uncommitted rows (precedent: `events/v1/uploads.py`).
- Retry transient failures declaratively with `autoretry_for=(...)`, `retry_backoff=True`, `retry_backoff_max`, `max_retries` (precedent: `finalize_upload_session`); do not hand-roll retry loops.
- Guard state transitions with `select_for_update()` inside `transaction.atomic()`; use `nowait=True` for request paths and `skip_locked=True` for sweepers (precedent: `events/v1/uploads.py`).
- Unbounded external work (an hours-long ffmpeg conversion, downloads) must not run inside a transaction or under a row lock: claim it outside the database (precedent: `conversion_claim`, an `flock` on the source or partial file), then take a plain `select_for_update()`, re-check the state and record the result in a short transaction (`_settle_finalization`). Bounded I/O under the lock is fine where the lock is the serialization point (`append_chunk`).
- Use `logging`, not `print()`.
- Pass IDs to tasks, not model instances.
