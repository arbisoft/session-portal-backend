---
paths:
  - "events/**"
  - "users/**"
  - "arbisoft_sessions_portal/**"
  - "requirements/**"
---

# Security Rules

## Secrets

- No hardcoded API keys, tokens, passwords, DB URLs, or OAuth credentials in source.
- Configuration comes from environment variables (`.env` via python-dotenv) or the gitignored `settings/local.py`. `.env` and `local.py` are never committed.

## Input Validation

- Validate all user input through DRF serializers or `django_filters` — do not trust raw `request.data` or `request.query_params`.
- No raw SQL with string interpolation. Use the ORM or parameterized queries; no unvalidated user input reaching `.extra()` or `.raw()`.
- Validate extension, size and content before processing an upload. Media workers invoke ffmpeg outside request transactions.
- Google Drive links accepted by the admin import (`events.tasks.download_google_drive_video`) are user-supplied URLs — keep the download scoped to Drive and never pass user input to a shell.

## Authentication & Permissions

- Web JWT authentication and `IsAuthenticated` are the defaults. Shared endpoints must enforce device-bound mobile authentication. Body proof and grant endpoints require their own verification.
- Staff-only endpoints use `IsStaffPermission` from `users/permissions.py` — no ad-hoc `request.user.is_staff` checks in view bodies.
- Google login must keep rejecting accounts whose `hd` is outside `arbisoft.com` / `edly.io` while `ALLOW_ONLY_INTERNAL_USERS` is true.
- Login responses expose `is_staff` for the client only; never trust a client-supplied role.

## API Responses

- Never expose passwords, tokens, or internal-only IDs in responses.
- Error messages must not leak stack traces, file paths, or ffmpeg output to clients.
- Never return `video_file.url` and never serve videos or `RESUMABLE_UPLOAD_ROOT` from `MEDIA_URL`. Video bytes go through the authenticated `video-asset-stream` view (`events/v1/streaming.py`).
- `UserSearchView` is staff-only because it lists users — keep the output minimal (no password hashes, permissions, last-login details).

## High-Scrutiny Surfaces

The surfaces listed under Conventions in `CLAUDE.md` need user confirmation before any change, as does anything that changes who can reach an endpoint.
