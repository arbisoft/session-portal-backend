---
paths:
  - "**/tests/**"
  - "**/conftest.py"
  - "pytest.ini"
  - ".coveragerc"
---

# Testing Rules

## Running

```bash
pytest --cov --cov-report=term                              # CI command
pytest events/tests/test_apis.py::TestClassName::test_name  # single test
```

- Runner is `pytest` + `pytest-django` (`arbisoft_sessions_portal.settings.test`); a reachable Postgres is required.
- Coverage gate is `fail_under = 80` (`.coveragerc`); migrations and tests are omitted. New code must not lower it.

## Coverage Expectations

- All new business logic includes unit tests.
- All new API endpoints include integration tests with `APIClient`.
- Cover edge cases and error paths — permission denial (anonymous, non-staff), validation errors, missing objects — not just the happy path.
- Assert status codes, response shape, and side effects (rows created, `view_count` incremented, queued task).

## Organization

- Tests live in `<app>/tests/`: `test_apis.py`, `test_staff_apis.py`, `test_filters.py`, `test_forms.py`, `test_tasks.py`, `test_video_stream.py` (authenticated streaming, incl. query-count tests), `test_uploads.py`, `test_upload_endpoints.py` and `test_upload_cleanup.py` (resumable uploads; split because pylint caps a module at 1000 lines), `test_transcoding.py` (real ffmpeg conversion). Extend the matching file before creating a new one.
- Test method names are snake_case and at most 50 characters. This is a house convention: pylint's default naming (3.3.3) has no upper bound and `pylintrc` sets no `method-rgx`, so CI does not catch a longer name.
- Descriptive names that explain the scenario.

## Fixtures and Data

- Use the `factory_boy` factories in `events/factories.py` and `users/factories.py`, not raw `Model.objects.create` or JSON fixtures.
- Existing fixtures in `events/tests/conftest.py`: `staff_client`, `user_client`, `media_storage`. Reuse them.
- Tests that upload files must use `media_storage` so files land in a tmp dir, not `MEDIA_ROOT`.
- Event factories exercise real claim allocation. Their legacy `slug` argument supplies the title. Read back `event.slug` when titles may collide.
- Do not call real Google APIs or Celery brokers. Mock the HTTP layer (`responses` is installed) and use the `memory://` broker from test settings.
- ffmpeg-dependent paths: patch the probe/thumbnail step unless the test is specifically about it.
- The autouse `stub_video_conversion` fixture (`events/tests/conftest.py`) replaces `events.v1.uploads.make_web_playable` with a file copy, so upload tests can send placeholder bytes. Exercise the real conversion by calling `events.v1.transcoding.make_web_playable` directly, as `test_transcoding.py` does.

## Migrations

- Default tests build tables from models. CI also runs `TEST_USE_MIGRATIONS=1 pytest events/tests/test_migration_roundtrip.py` against a separate populated PostgreSQL test database.
- Anything that depends on a Postgres extension or a data migration needs setup in `conftest.py` to be exercised.
