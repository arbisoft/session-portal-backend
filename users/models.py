import uuid

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import connection, models, transaction
from django.db.models import Q
from django.db.models.functions import Upper

User = get_user_model()
PLATFORMS = [("ios", "iOS"), ("android", "Android")]
REVIEWERS = "content-scoped-reviewers"


class UserProfile(models.Model):
    """Store presentation metadata and the optional reviewer deadline."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    avatar_url = models.URLField(max_length=2048, blank=True)
    reviewer_expires_at = models.DateTimeField(null=True, blank=True)


class GoogleIdentity(models.Model):
    """Bind a verified issuer and subject to one local principal."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="google_identity")
    iss = models.CharField(max_length=64)
    sub = models.CharField(max_length=255)
    email_at_link = models.EmailField()
    linked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["iss", "sub"], name="uniq_google_subject")]
        indexes = [models.Index(Upper("email_at_link"), name="google_id_email_upper_idx")]


class GoogleLinkReview(models.Model):
    """Keep rejected seed evidence and the operator decision together."""

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    email = models.EmailField()
    sub = models.CharField(max_length=255)
    cause = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)
    released_at = models.DateTimeField(null=True)
    operator = models.CharField(max_length=150, blank=True)
    reason = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "email", "sub"], name="unique_google_link_review")
        ]

    def __str__(self):
        return f"Google link review {self.pk} for user {self.user_id}"


class UserDevice(models.Model):
    """Persist installation ownership and registration counters across sign-ins."""

    device_id = models.UUIDField(primary_key=True)
    installation_secret_hash = models.CharField(max_length=64)
    push_eviction_seq = models.PositiveBigIntegerField(default=0)
    push_quarantined = models.BooleanField(default=False)
    platform = models.CharField(max_length=10, choices=PLATFORMS)
    model = models.CharField(max_length=64, blank=True)
    os_version = models.CharField(max_length=32, blank=True)
    app_version = models.CharField(max_length=32, blank=True)
    locale = models.CharField(max_length=16, blank=True)
    timezone = models.CharField(max_length=64, blank=True)
    active_session = models.ForeignKey(
        "DeviceSession", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    last_login_seq = models.BigIntegerField(default=0)
    last_login_attempt_id = models.UUIDField(null=True, blank=True)
    push_provider = models.CharField(max_length=8, blank=True, choices=[("apns", "APNs"), ("fcm", "FCM")])
    push_token = models.CharField(max_length=512, null=True, blank=True, unique=True)
    token_generation = models.PositiveIntegerField(default=0)
    registration_revision = models.PositiveIntegerField(default=0)
    apns_environment = models.CharField(max_length=10, blank=True)
    notifications_enabled = models.BooleanField(default=False)
    local_unread = models.PositiveIntegerField(default=0)
    created = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["last_seen_at"], name="device_last_seen_idx")]


class DeviceSession(models.Model):
    """Represent one rotating credential family on an installation."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    device = models.ForeignKey(UserDevice, on_delete=models.CASCADE, related_name="sessions")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="device_sessions")
    kind = models.CharField(max_length=10, default="google")
    current_jti = models.CharField(max_length=64)
    previous_jti = models.CharField(max_length=64, blank=True)
    previous_grace_until = models.DateTimeField(null=True)
    revoke_credential_hash = models.CharField(max_length=64)
    last_attested_at = models.DateTimeField()
    refresh_expires_at = models.DateTimeField()
    push_recovery = models.JSONField(null=True)
    preview_kid = models.CharField(max_length=16, blank=True)
    preview_pubkey = models.BinaryField(null=True)
    expires_hard_at = models.DateTimeField(null=True)
    created = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(null=True)
    expired_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoke_reason = models.CharField(max_length=24, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["user", "revoked_at", "expired_at", "refresh_expires_at"]),
            models.Index(fields=["device", "revoked_at", "expired_at"]),
            models.Index(
                fields=["refresh_expires_at"],
                condition=Q(revoked_at__isnull=True, expired_at__isnull=True),
                name="session_live_refresh_exp_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["device"],
                condition=Q(revoked_at__isnull=True, expired_at__isnull=True),
                name="one_active_session_per_installation",
            )
        ]


class DeviceRegistrationReceipt(models.Model):
    """Retain the original response to an idempotent registration update."""

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    device = models.ForeignKey(UserDevice, on_delete=models.CASCADE)
    operation_id = models.UUIDField()
    request_hash = models.CharField(max_length=64)
    response_json = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "device", "operation_id"], name="uniq_device_reg_op")
        ]


class PushTokenOwnership(models.Model):
    """Fence delayed attempts to reclaim a token after it changes owners."""

    push_token_hash = models.CharField(max_length=64, primary_key=True)
    assignment_seq = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField()


class ReattestProofUse(models.Model):
    """Enforce one canonical recovery request per accepted Google proof."""

    proof_digest = models.CharField(max_length=64, primary_key=True)
    session = models.ForeignKey(DeviceSession, on_delete=models.CASCADE)
    request_hash = models.CharField(max_length=64)
    recovery_id = models.UUIDField(null=True, unique=True)
    retain_until = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField()


class PushTokenTombstone(models.Model):
    """Preserve the previous installation and migration time for a moved token."""

    push_token_hash = models.CharField(max_length=64)
    prior_device_id = models.UUIDField()
    prior_user_id = models.PositiveBigIntegerField()
    prior_token_generation = models.PositiveIntegerField()
    eviction_seq = models.PositiveBigIntegerField()
    migrated_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["push_token_hash", "prior_device_id"], name="uniq_token_tombstone")
        ]


def default_flags():
    """Start every optional feature disabled for a new platform."""
    return dict.fromkeys(("downloads", "cast", "hls", "follows", "continue_watching", "app_lock_required"), False)


def default_policy():
    """Supply the initial download and attestation limits."""
    return {
        "license_ttl_days": 30,
        "offline_grace_days": 30,
        "max_concurrent": 2,
        "default_quota_gb": 10,
        "reattest_interval_days": 7,
    }


version = RegexValidator(r"^[0-9]+\.[0-9]+\.[0-9]+$")


class MobileAppConfig(models.Model):
    """Set release gates and feature policy independently for each platform."""

    platform = models.CharField(max_length=10, choices=PLATFORMS, unique=True)
    min_supported_version = models.CharField(max_length=32, default="0.0.0", validators=[version])
    latest_version = models.CharField(max_length=32, default="0.0.0", validators=[version])
    store_url = models.URLField(blank=True)
    store_available = models.BooleanField(default=False)
    flags = models.JSONField(default=default_flags)
    flag_min_versions = models.JSONField(default=dict, blank=True)
    download_policy = models.JSONField(default=default_policy)
    maintenance = models.JSONField(blank=True, null=True)

    def __str__(self):
        return self.get_platform_display()

    def clean(self):

        if (
            not isinstance(self.flags, dict)
            or self.flags.keys() != default_flags().keys()
            or not all(isinstance(value, bool) for value in self.flags.values())
        ):
            raise ValidationError({"flags": "Supply a boolean for each supported flag."})
        if not isinstance(self.flag_min_versions, dict) or not self.flag_min_versions.keys() <= self.flags.keys():
            raise ValidationError({"flag_min_versions": "Unknown flag."})
        for minimum in self.flag_min_versions.values():
            version(minimum)
        if self.flags["hls"]:
            minimum = self.flag_min_versions.setdefault("hls", "1.1.0")
            if tuple(map(int, minimum.split("."))) < (1, 1, 0):
                raise ValidationError({"flag_min_versions": "HLS requires version 1.1.0 or later."})


class NotificationManager(models.Manager):
    """Serialize inbox inserts and bulk reads on the same recipient locks."""

    def lock_inboxes(self, ids) -> dict:
        """Create missing allocators and acquire all recipient locks in the same order."""
        ordered = sorted(set(ids))
        UserInboxState.objects.bulk_create([UserInboxState(user_id=pk) for pk in ordered], ignore_conflicts=True)
        return {
            state.pk: state
            for state in UserInboxState.objects.select_for_update().filter(pk__in=ordered).order_by("pk")
        }

    @transaction.atomic
    def insert_sequenced(self, items: list) -> None:
        """Allocate one sequence per recipient using database time after acquiring the locks."""
        if not items:
            return
        by_user = {item.user_id: item for item in items}
        if len(by_user) != len(items):
            raise ValueError("Only one notification per recipient in a dispatch batch")
        self.lock_inboxes(by_user)
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE inbox_userinboxstate
                SET last_seq = last_seq + 1, last_display_at = GREATEST(last_display_at, clock_timestamp())
                WHERE user_id = ANY(%s) RETURNING user_id, last_seq, last_display_at
            """,
                [list(by_user)],
            )
            for user_id, seq, display in cursor.fetchall():
                by_user[user_id].user_seq = seq
                by_user[user_id].display_at = display
        self.bulk_create(items)


class Notification(models.Model):
    """Inbox rows counted by the current-user endpoint."""

    dispatch = models.ForeignKey("NotificationDispatch", null=True, on_delete=models.SET_NULL)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="notifications")
    event = models.ForeignKey("events.Event", null=True, on_delete=models.SET_NULL)
    type = models.CharField(max_length=20)
    title = models.CharField(max_length=200)
    body = models.CharField(max_length=300, blank=True)
    data = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    read_at = models.DateTimeField(null=True)
    display_at = models.DateTimeField()
    user_seq = models.PositiveBigIntegerField()

    objects = NotificationManager()

    class Meta:
        indexes = [
            models.Index(fields=["user"], condition=Q(read_at__isnull=True), name="notif_unread"),
            models.Index(fields=["dispatch", "user"], name="notif_dispatch_user_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["user", "user_seq"], name="uniq_user_seq"),
            models.UniqueConstraint(fields=["user", "dispatch"], name="uniq_recipient_dispatch"),
        ]


class DirectoryRun(models.Model):
    """Keep audit totals and only the latest successful tenant snapshot."""

    customer = models.CharField(max_length=128)
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)
    status = models.CharField(max_length=16, default="running")
    reason = models.CharField(max_length=64, blank=True)
    snapshot = models.JSONField(default=dict)
    population = models.PositiveIntegerField(default=0)
    disabled = models.PositiveIntegerField(default=0)
    unconfirmed_count = models.PositiveIntegerField(default=0)
    unconfirmed_user_ids = models.JSONField(default=list)

    def __str__(self):
        return f"Directory run {self.pk} ({self.status})"

    class Meta:
        indexes = [models.Index(fields=["customer", "status", "-started_at"])]


class DeviceRevokeReceipt(models.Model):
    """Freeze confirmed session IDs and their disposition across retries."""

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    operation_id = models.UUIDField()
    request_hash = models.CharField(max_length=64)
    expected_session_ids = models.JSONField()
    response_json = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "operation_id"], name="uniq_device_revoke_op")]

    def __str__(self):
        return str(self.operation_id)


class FollowKey(models.Model):
    """Identify a follow even after the referenced object disappears."""

    class Target(models.TextChoices):
        """The three subscribable catalog dimensions."""

        TAG = "tag"
        PLAYLIST = "playlist"
        PRESENTER = "presenter"

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    target_type = models.CharField(max_length=10, choices=Target.choices)
    target_id = models.PositiveBigIntegerField()
    revision = models.PositiveBigIntegerField(default=0)

    class Meta:
        abstract = True

    def __str__(self):
        return f"{self.user_id}/{self.target_type}/{self.target_id}"


class FollowState(FollowKey):
    """Store desired state including recent unfollows."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="follows")
    following = models.BooleanField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "target_type", "target_id"], name="uniq_follow")]
        indexes = [
            models.Index(fields=["target_type", "target_id", "following"]),
            models.Index(fields=["following", "updated_at"]),
        ]


class FollowFloor(FollowKey):
    """Keep the last revision of a compacted tombstone."""

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "target_type", "target_id"], name="uniq_follow_floor")
        ]


class MutationReceipt(models.Model):
    """Return the original result even if the target has subsequently changed."""

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    scope = models.CharField(max_length=12, choices=[("follow", "follow"), ("prefs", "prefs")])
    target_key = models.CharField(max_length=64)
    mutation_id = models.UUIDField()
    request_hash = models.CharField(max_length=64)
    response_json = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "scope", "mutation_id"], name="uniq_mutation_receipt")
        ]

    def __str__(self):
        return f"{self.scope}/{self.mutation_id}"


class NotificationPreference(models.Model):
    """Account-wide alert choices with independent field revisions."""

    user = models.OneToOneField(User, primary_key=True, on_delete=models.CASCADE)
    new_sessions = models.BooleanField(default=True)
    followed = models.BooleanField(default=True)
    show_previews = models.BooleanField(default=False)
    quiet_start = models.TimeField(null=True)
    quiet_end = models.TimeField(null=True)
    field_revisions = models.JSONField(default=dict)

    def __str__(self):
        return f"Preferences for {self.user_id}"


class UserInboxState(models.Model):
    """Serialize sequence allocation and bulk read watermarks per recipient."""

    user = models.OneToOneField(User, primary_key=True, on_delete=models.CASCADE)
    last_seq = models.PositiveBigIntegerField(default=0)
    last_display_at = models.DateTimeField(null=True)
    read_through_seq = models.PositiveBigIntegerField(default=0)

    class Meta:
        db_table = "inbox_userinboxstate"

    def __str__(self):
        return f"Inbox {self.user_id} at {self.last_seq}"


class NotificationDispatch(models.Model):
    """One permanent publication decision with two resumable scans."""

    class State(models.TextChoices):
        """Cursor stages committed together with each batch."""

        PENDING = "pending"
        RECIPIENTS = "recipients_done"
        DONE = "deliveries_done"

    event = models.ForeignKey("events.Event", on_delete=models.CASCADE)
    kind = models.CharField(max_length=20, default="new_session")
    targets = models.JSONField()
    review_only = models.BooleanField()
    state = models.CharField(max_length=20, choices=State.choices, default=State.PENDING, db_index=True)
    recipient_cursor = models.PositiveBigIntegerField(default=0)
    delivery_cursor = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["event", "kind"], name="uniq_event_dispatch")]

    def __str__(self):
        return f"{self.kind}/{self.event_id}"


class PushDelivery(models.Model):
    """Lease an alert to one worker without duplicating the raw provider token."""

    class State(models.TextChoices):
        """Terminal and recoverable provider outcomes."""

        PENDING = "pending"
        SENDING = "sending"
        ACCEPTED = "accepted"
        FAILED = "failed"
        INVALID = "invalid_token"
        SKIPPED = "skipped"

    notification = models.ForeignKey(Notification, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    session = models.ForeignKey(DeviceSession, on_delete=models.CASCADE)
    device = models.ForeignKey(UserDevice, on_delete=models.CASCADE)
    provider = models.CharField(max_length=8)
    token_hash = models.CharField(max_length=64)
    token_generation = models.PositiveIntegerField()
    state = models.CharField(max_length=16, choices=State.choices, default=State.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    deliver_after = models.DateTimeField()
    next_attempt_at = models.DateTimeField()
    sending_started_at = models.DateTimeField(null=True)
    lease_until = models.DateTimeField(null=True)
    claim = models.UUIDField(null=True)
    sent_at = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["notification", "device"], name="uniq_push_delivery")]
        indexes = [
            models.Index(fields=["state", "deliver_after", "next_attempt_at"]),
            models.Index(fields=["state", "lease_until"]),
            models.Index(fields=["user", "session"], condition=Q(state="pending"), name="push_pending_owner_idx"),
            models.Index(
                fields=["provider", "next_attempt_at", "id"],
                condition=Q(state="pending"),
                name="push_pending_provider_idx",
            ),
        ]

    def __str__(self):
        return f"{self.notification_id}/{self.device_id}"
