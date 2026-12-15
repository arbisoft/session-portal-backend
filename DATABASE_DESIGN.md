```mermaid

erDiagram
    auth_User ||--o{ Event : creates
    Event |o--o{ VideoAsset : contains
    auth_User ||--o{ UploadSession : owns
    VideoAsset |o--o{ UploadSession : produced_by
    Event ||--o{ EventTag : has
    Tag ||--o{ EventTag : contains
    Event ||--o{ EventPlaylist : has
    Playlist ||--o{ EventPlaylist : contains
    Event ||--o{ EventPresenter : has
    auth_User ||--o{ EventPresenter : presents

    auth_User ||--o| UserProfile : has
    auth_User ||--o| GoogleIdentity : binds
    auth_User ||--o{ GoogleLinkReview : reconciles
    auth_User ||--o{ DeviceSession : authenticates
    UserDevice ||--o{ DeviceSession : hosts
    UserDevice |o--o| DeviceSession : selects_active
    UserDevice ||--o{ DeviceRegistrationReceipt : records
    auth_User ||--o{ DeviceRegistrationReceipt : requests
    DeviceSession ||--o{ ReattestProofUse : consumes
    auth_User ||--o{ DeviceRevokeReceipt : confirms
    auth_User ||--o{ FollowState : follows
    auth_User ||--o{ FollowFloor : retains
    auth_User ||--o{ MutationReceipt : submits
    auth_User ||--o| NotificationPreference : configures
    auth_User ||--o| UserInboxState : owns
    Event ||--o{ NotificationDispatch : publishes
    NotificationDispatch |o--o{ Notification : generates
    Notification ||--o{ PushDelivery : schedules
    DeviceSession ||--o{ PushDelivery : fences
    UserDevice ||--o{ PushDelivery : targets
    auth_User ||--o{ PushDelivery : owns
    auth_User ||--o{ Notification : receives
    Event |o--o{ Notification : concerns
    Event |o--o{ EventSlugAlias : claims
    Event ||--o| PublicationCandidate : marks
    auth_User ||--o{ ViewReceipt : counts
    VideoAsset ||--o{ MediaAudit : inspects
    VideoAsset |o--o{ MediaRendition : encodes
    VideoAsset |o--o{ DownloadLicense : licenses
    MediaRendition |o--o{ DownloadLicense : identifies
    DeviceSession ||--o{ DownloadLicense : authorizes
    auth_User ||--o{ DownloadLicense : holds
    DeviceSession ||--o{ TransferClaim : reserves
    DownloadLicense |o--o| TransferClaim : fulfills

    auth_User ||--o{ WatchProgress : resumes
    Event ||--o{ WatchProgress : tracks
    auth_User ||--o{ WatchProgressSession : sequences
    auth_User ||--o{ ProgressMutationReceipt : retries
    WatchProgress {
        bigint asset_id
        int media_version
        int position_s
        int duration_s
        int revision
        uuid play_session_id
        string origin_platform
        datetime server_received_at
        datetime reset_at
        datetime completed_at
    }
    WatchProgressSession {
        bigint asset_id
        int media_version
        uuid play_session_id
        bigint highest_sequence
        datetime updated_at
    }
    ProgressMutationReceipt {
        uuid mutation_id
        string request_hash
        json response_json
        datetime created_at
    }

    VideoAsset |o--o{ HlsPackage : packages
    HlsPackage {
        bigint asset_id FK
        bigint retired_asset_id
        int reuse_for_version
        datetime retired_at
        int attempts
        datetime last_failed_at
        int media_version
        string status
        json inventory
        datetime updated_at
    }

    DirectoryRun {
        string customer
        datetime started_at
        datetime finished_at
        string status
        string reason
        json snapshot
        int population
        int disabled
        int unconfirmed_count
        json unconfirmed_user_ids
    }

    auth_User {
        int id PK
        string username
        string email
        string password
        string first_name
        string last_name
        boolean is_active
        boolean is_staff
        boolean is_superuser
        datetime last_login
        datetime date_joined
    }

    Event {
        int id PK
        int creator_id FK
        string title
        string slug UK "nonempty canonical claim"
        bigint visibility_version
        datetime first_eligible_at "nullable"
        boolean publication_suppressed
        boolean review_only
        text description
        datetime event_time
        string event_type
        string status
        string workstream_id "nullable"
        boolean is_featured
        datetime created
        datetime modified
    }

    VideoAsset {
        int id PK
        int event_id FK "nullable"
        string title
        string video_file "nullable"
        integer duration "seconds"
        string thumbnail "nullable"
        string status
        datetime conversion_started_at "nullable"
        string captions_file "nullable"
        string captions_source "retained SRT storage key"
        bigint file_size "bytes"
        integer view_count
        uuid association_id
        integer media_version
        boolean playable_on_mobile
        datetime rendition_requested_at
        datetime rendition_dispatched_at
        integer rendition_attempts
        string rendition_status
        datetime thumbnail_requested_at
        datetime thumbnail_dispatched_at
        integer thumbnail_attempts
        string thumbnail_status
        datetime created
        datetime modified
    }

    UploadSession {
        uuid id PK
        int owner_id FK
        string client_key "unique per owner when set"
        string filename "display only"
        bigint file_size "bytes, > 0"
        bigint offset "committed bytes, 0..file_size"
        string checksum_sha256 "optional"
        string status
        string error_code
        int video_asset_id FK "nullable"
        datetime expires_at
        datetime created
        datetime modified
    }

    Tag {
        int id PK
        string name "unique"
        string description
        datetime created
        datetime modified
    }

    EventTag {
        int id PK
        int event_id FK
        int tag_id FK
    }

    Playlist {
        int id PK
        string name "unique"
        string description
        datetime created
        datetime modified
    }

    EventPlaylist {
        int id PK
        int event_id FK
        int playlist_id FK
    }

    EventPresenter {
        int id PK
        int event_id FK
        int user_id FK
    }

    UserProfile {
        bigint id PK
        int user_id FK,UK
        string avatar_url
        datetime reviewer_expires_at
    }
    GoogleIdentity {
        bigint id PK
        int user_id FK,UK
        string iss "unique with sub"
        string sub
        string email_at_link
        datetime linked_at
    }
    GoogleLinkReview {
        bigint id PK
        int user_id FK
        string email
        string sub
        string cause
        datetime created_at
        datetime released_at
        string operator
        text reason
    }
    UserDevice {
        uuid device_id PK
        uuid active_session_id FK
        string installation_secret_hash
        bigint last_login_seq
        uuid last_login_attempt_id
        bigint token_generation
        bigint registration_revision
        bigint push_eviction_seq
    }
    DeviceSession {
        uuid id PK
        int user_id FK
        uuid device_id FK
        string kind
        string current_jti
        string previous_jti
        datetime previous_grace_until
        datetime last_attested_at
        datetime refresh_expires_at
        datetime expires_hard_at
        datetime expired_at
        datetime revoked_at
    }
    DeviceRegistrationReceipt {
        bigint id PK
        int user_id FK
        uuid device_id FK
        uuid operation_id
        string request_hash
        json response_json
    }
    PushTokenOwnership {
        string push_token_hash PK
        bigint assignment_seq
        datetime updated_at
    }
    PushTokenTombstone {
        bigint id PK
        string push_token_hash
        uuid prior_device_id
        bigint prior_user_id
        bigint prior_token_generation
        bigint eviction_seq
        datetime migrated_at
    }
    ReattestProofUse {
        string proof_digest PK
        uuid session_id FK
        string request_hash
        uuid recovery_id UK
        datetime retain_until
    }
    MobileAppConfig {
        bigint id PK
        string platform UK
        string min_supported_version "default 0.0.0"
        string latest_version "default 0.0.0"
        json flags
        json flag_min_versions
        json download_policy
        json maintenance
    }
    DeviceRevokeReceipt {
        bigint id PK
        int user_id FK
        uuid operation_id
        json expected_session_ids
        json response_json
        datetime created_at
    }
    FollowState {
        bigint id PK
        int user_id FK
        string target_type
        bigint target_id
        boolean following
        bigint revision
        datetime updated_at
    }
    FollowFloor {
        bigint id PK
        int user_id FK
        string target_type
        bigint target_id
        bigint revision
    }
    MutationReceipt {
        bigint id PK
        int user_id FK
        string scope
        uuid mutation_id
        string request_hash
        json response_json
        datetime created_at
    }
    NotificationPreference {
        int user_id PK,FK
        boolean new_sessions
        boolean followed
        boolean show_previews
        time quiet_start
        time quiet_end
        json field_revisions
    }
    UserInboxState {
        int user_id PK,FK
        bigint last_seq
        datetime last_display_at
        bigint read_through_seq
    }
    NotificationDispatch {
        bigint id PK
        bigint event_id FK
        string kind
        json targets
        boolean review_only
        string state
        bigint recipient_cursor
        bigint delivery_cursor
    }
    PushDelivery {
        bigint id PK
        uuid notification_id FK
        uuid device_id FK
        uuid session_id FK
        int user_id FK
        string provider
        string token_hash
        int token_generation
        string state
        int attempts
        datetime deliver_after
        datetime next_attempt_at
        uuid claim
        datetime lease_until
    }
    Notification {
        bigint dispatch_id FK
        uuid id PK
        int user_id FK
        int event_id FK
        bigint user_seq
        string type
        datetime read_at
        datetime display_at
    }
    EventSlugAlias {
        string slug PK
        int event_id FK "nullable"
        string kind
        datetime created_at
    }
    PublicationCandidate {
        bigint id PK
        int event_id FK,UK
        datetime created_at
        datetime processed_at
        json targets
    }
    ViewReceipt {
        bigint id PK
        int user_id FK
        uuid operation_id
        bigint event_id
        int view_count
    }
    MediaAudit {
        bigint id PK
        int asset_id FK
        datetime created_at
        boolean passed
        json details
    }
    MediaRendition {
        bigint id PK
        int video_asset_id FK
        int media_version
        string kind
        string label
        string status
        string sha256
    }
    DownloadAttempt {
        uuid attempt_id PK
        datetime expires_at
    }
    TransferClaim {
        bigint id PK
        uuid session_id FK
        uuid transfer_id
        uuid license_id FK,UK
        string state
        string request_hash
        datetime updated_at
    }
    DownloadLicense {
        uuid id PK
        uuid transfer_id
        int user_id FK
        uuid session_id FK
        int event_id
        int video_asset_id FK
        uuid association_id
        bigint rendition_id FK
        int media_version
        bigint revision
        bigint validated_visibility_version
        datetime snapshot_modified
        datetime deleted_at
        datetime offline_valid_until
        datetime revoked_at
        string revoke_reason
    }

```

## Notes

- The diagram shows relationships and selected fields. The complete definitions live in `events/models.py` and `users/models.py`. Update this diagram in the same change as a model or migration.
- `EventTag` and `EventPlaylist` are the join tables Django generates for `Event.tags` and `Event.playlists` (`events_event_tags`, `events_event_playlists`); they are not separate models and have no timestamps.
- `EventPresenter` is an explicit model with `unique_together = (event, user)`.
- `event_type` is `SESSION`. `Event.status` is `DRAFT`, `PUBLISHED` or `ARCHIVED`, defaulting to `DRAFT`. `VideoAsset.status` is `PROCESSING`, `READY` or `FAILED`.
- A `VideoAsset` can exist without an event: the upload endpoint creates the asset first, and the event-creation endpoint attaches it.
- The explicit foreign keys (`Event.creator`, `VideoAsset.event`, `EventPresenter.event`, `EventPresenter.user`) use `on_delete=DO_NOTHING`.
- `VideoAsset.video_file` only accepts the `mp4`, `mov`, `avi` and `webm` extensions.
- `UploadSession` tracks one resumable upload (see `UPLOADS.md`). `status` is `UPLOADING`, `FINALIZING`, `COMPLETED`, `FAILED`, `CANCELLED` or `EXPIRED`. Check constraints keep `file_size > 0` and `0 <= offset <= file_size`; `(owner, client_key)` is unique when `client_key` is not empty; `(status, expires_at)` is indexed for the cleanup sweep. `owner` uses `DO_NOTHING` like the other user keys; `video_asset` uses `SET_NULL` because the session is bookkeeping and must not block deleting an asset. The bytes live on disk, never in the database.
- Django owns `auth_User`. The users app stores the unique Google issuer/subject binding, seed review evidence and operator decisions separately. Successful sign-ins update `last_login`. Seeding does not.
- A device has at most one unexpired, unrevoked family. Registration receipts are unique per user, device and operation. Ownership counters and tombstones retain hashed token history without foreign keys. Notification sequence numbers are unique per user.
- Canonical slugs and aliases share one namespace with reserved and ambiguous claims. A deleted event leaves its claim unowned. Historical publications are suppressed during migration.
- Eligibility changes use `events/services/eligibility.py`. An audit can change visibility without replacing media. Replacement increments the media version and revokes affected licences. A new attachment gets a new association ID. View receipts and licences keep event IDs as snapshots.
