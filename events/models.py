import logging
import os
import uuid
from operator import attrgetter

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.base import File
from django.core.files.storage import FileSystemStorage
from django.core.validators import FileExtensionValidator
from django.db import models, transaction
from django.db.models import Prefetch, Q
from django.utils.deconstruct import deconstructible
from django.utils.translation import gettext_lazy as _

from events.queries import ProtectedFieldMutationError, ProtectedQuerySet, VideoAssetQuerySet
from events.slugs import claim_event_slug

logger = logging.getLogger("asp_api")

ALLOWED_VIDEO_EXTENSIONS = ("mp4", "mov", "avi", "webm")
ALLOWED_CAPTION_EXTENSIONS = ("vtt", "srt")
validate_caption_extension = FileExtensionValidator(list(ALLOWED_CAPTION_EXTENSIONS))


def validate_new_caption_file(value) -> None:
    """
    Apply ``validate_caption_extension`` to a file being uploaded and leave one that is already stored alone.

    Field validators run again on every admin save, so a rule added after files were stored would otherwise block
    unrelated edits of rows that predate it.
    """
    if getattr(value, "_committed", False):
        return
    validate_caption_extension(value)


validate_video_extension = FileExtensionValidator(
    sorted(ALLOWED_VIDEO_EXTENSIONS),
    message="Unsupported file type '.%(extension)s'. Allowed formats: %(allowed_extensions)s.",
)


def validate_video_filename(name: str) -> None:
    """Apply ``validate_video_extension`` to a bare filename instead of an uploaded file"""
    validate_video_extension(File(None, name=name))


User = get_user_model()


def unguessable_upload_name(_instance, filename: str) -> str:
    """
    ``upload_to`` for video and thumbnail files: a random UUID plus the original extension.

    The client-supplied name is not used for files saved through the field, so a file URL cannot be guessed from a
    title, a sequential name or a sibling file (a thumbnail no longer shares its video's name). Resumable uploads
    bypass ``upload_to``: they are stored under their session UUID (``<session id>.mp4``).
    """
    return f"{uuid.uuid4().hex}{os.path.splitext(filename)[1].lower()}"


VIDEOS_DIR = "videos"
THUMBNAILS_DIR = "thumbnails"
CAPTIONS_DIR = "captions"
PUBLIC_MEDIA_DIRS = (THUMBNAILS_DIR, CAPTIONS_DIR)


@deconstructible
class MediaStorage(FileSystemStorage):
    """Keep machine-specific absolute paths out of migration state."""

    def __init__(self, directory):
        super().__init__(location=settings.MEDIA_ROOT / directory, base_url=f"{settings.MEDIA_URL}{directory}/")


video_storage = MediaStorage(VIDEOS_DIR)
thumbnail_storage = MediaStorage(THUMBNAILS_DIR)
captions_storage = MediaStorage(CAPTIONS_DIR)


class Tag(models.Model):
    """Model to store tags for events"""

    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


class Playlist(models.Model):
    """Model to store playlists for events"""

    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


def card_taxonomy_prefetches():
    """Prefetch only the taxonomy and presenter columns read by event card serializers."""
    return (
        Prefetch("tags", queryset=Tag.objects.only("id", "name")),
        Prefetch("playlists", queryset=Playlist.objects.only("id", "name")),
        Prefetch(
            "eventpresenter_set",
            queryset=EventPresenter.objects.select_related("user").only(
                "id", "event_id", "user_id", "user__id", "user__first_name", "user__last_name", "user__email"
            ),
        ),
    )


class EventQuerySet(ProtectedQuerySet):
    """Queryset helpers for events"""

    protected = frozenset(
        {"slug", "status", "review_only", "visibility_version", "first_eligible_at", "publication_suppressed"}
    )

    def with_card_data(self, videos="videos"):
        """Load everything ``EventSerializer`` reads so serializing a row costs no extra queries"""
        return self.select_related("creator").prefetch_related(videos, *card_taxonomy_prefetches())


class Event(models.Model):
    """Model to store events"""

    class EventType(models.TextChoices):
        """Enum for event types"""

        SESSION = "SESSION", _("Session")

    class EventStatus(models.TextChoices):
        """Enum for event status"""

        DRAFT = "DRAFT", _("Draft")
        PUBLISHED = "PUBLISHED", _("Published")
        ARCHIVED = "ARCHIVED", _("Archived")

    creator = models.ForeignKey(User, on_delete=models.DO_NOTHING, related_name="events")
    title = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    visibility_version = models.PositiveBigIntegerField(default=1, editable=False)
    first_eligible_at = models.DateTimeField(null=True, blank=True, editable=False)
    publication_suppressed = models.BooleanField(default=False, editable=False)
    review_only = models.BooleanField(default=False)
    description = models.TextField()
    event_time = models.DateTimeField()
    event_type = models.CharField(max_length=20, choices=EventType.choices, default=EventType.SESSION)
    status = models.CharField(max_length=20, choices=EventStatus.choices, default=EventStatus.DRAFT)
    workstream_id = models.CharField(max_length=100, blank=True, null=True)
    is_featured = models.BooleanField(default=False)
    tags = models.ManyToManyField(Tag, related_name="events", blank=True)
    playlists = models.ManyToManyField(Playlist, related_name="events", blank=True)
    presenters = models.ManyToManyField(User, through="EventPresenter", related_name="events_presented")
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    objects = EventQuerySet.as_manager()

    class Meta:
        constraints = [models.CheckConstraint(condition=~models.Q(slug=""), name="event_slug_nonempty")]
        indexes = [
            models.Index(fields=["status", "review_only", "-event_time", "-id"], name="event_pub_order_idx"),
            models.Index(fields=["modified"], name="event_modified_idx"),
            models.Index(
                fields=["first_eligible_at"],
                condition=Q(publication_suppressed=False, first_eligible_at__isnull=False),
                name="event_eligible_pub_idx",
            ),
        ]

    @transaction.atomic
    def save(self, *args, **kwargs):
        if self._state.adding:
            if self.pk is not None or self.slug:
                raise ProtectedFieldMutationError("Event primary key and slug are allocated on creation")
            claim = claim_event_slug(self.title)
            self.slug = claim.slug
            super().save(*args, **kwargs)
            claim.event = self
            claim.save(update_fields=["event"])
            return
        from events.services.eligibility import save_event  # pylint: disable=import-outside-toplevel,cyclic-import

        save_event(self, args, kwargs)

    def __str__(self):
        return self.title

    def playable_video(self) -> "VideoAsset | None":
        """
        Return the lowest-pk READY video with a file from the prefetched client-visible set.

        ``events.visibility.playable_assets`` also requires mobile certification for mobile callers.
        """
        videos = (video for video in self.videos.all() if video.video_file and video.status == "READY")
        return min(videos, key=attrgetter("pk"), default=None)


class EventSlugAlias(models.Model):
    """Reserve each historical URL permanently, including after event deletion."""
    class Kind(models.TextChoices):
        """Distinguish resolvable names from permanent unowned claims."""
        CANONICAL = "canonical"
        ALIAS = "alias"
        AMBIGUOUS = "ambiguous"
        RESERVED = "reserved"

    slug = models.SlugField(max_length=255, primary_key=True)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    event = models.ForeignKey(Event, null=True, blank=True, on_delete=models.SET_NULL, related_name="slug_claims")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~models.Q(slug=""), name="slug_claim_nonempty"),
            models.CheckConstraint(
                condition=~models.Q(kind__in=["ambiguous", "reserved"], event__isnull=False),
                name="slug_claim_unowned_kinds",
            ),
        ]


class PublicationCandidate(models.Model):
    """Mark the first eligible publication for subsequent notification delivery."""
    event = models.OneToOneField(Event, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True)
    targets = models.JSONField(null=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["created_at"],
                condition=Q(processed_at__isnull=True),
                name="pub_candidate_pending_idx",
            ),
        ]


class ViewReceipt(models.Model):
    """Keep a retryable view increment result across canonical URL changes."""
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    operation_id = models.UUIDField()
    event_id = models.PositiveBigIntegerField()
    view_count = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "operation_id"], name="unique_view_operation")]


class VideoAsset(models.Model):
    """Model to store video assets"""

    class VideoStatus(models.TextChoices):
        """Enum for video status"""

        PROCESSING = "PROCESSING", _("Processing")
        READY = "READY", _("Ready")
        FAILED = "FAILED", _("Failed")

    event = models.ForeignKey(Event, on_delete=models.DO_NOTHING, related_name="videos", null=True, blank=True)
    title = models.CharField(max_length=255)
    video_file = models.FileField(
        storage=video_storage,
        upload_to=unguessable_upload_name,
        null=True,
        blank=True,
        validators=[validate_video_extension],
    )
    duration = models.IntegerField(default=0)  # in seconds
    thumbnail = models.ImageField(
        storage=thumbnail_storage, upload_to=unguessable_upload_name, null=True, blank=True
    )
    status = models.CharField(max_length=20, choices=VideoStatus.choices)
    conversion_started_at = models.DateTimeField(null=True, editable=False)
    captions_file = models.FileField(
        storage=captions_storage,
        null=True,
        blank=True,
        validators=[validate_new_caption_file],
    )
    captions_source = models.CharField(max_length=100, null=True, editable=False)
    file_size = models.BigIntegerField(default=0)  # in bytes
    view_count = models.PositiveIntegerField(default=0)
    objects = VideoAssetQuerySet.as_manager()
    association_id = models.UUIDField(default=uuid.uuid4, editable=False)
    media_version = models.PositiveIntegerField(default=1, editable=False)
    playable_on_mobile = models.BooleanField(default=False, editable=False)
    rendition_requested_at = models.DateTimeField(null=True, editable=False, db_index=True)
    rendition_dispatched_at = models.DateTimeField(null=True, editable=False)
    rendition_attempts = models.PositiveSmallIntegerField(db_default=0, default=0, editable=False)
    rendition_status = models.CharField(max_length=12, null=True, editable=False)
    thumbnail_requested_at = models.DateTimeField(null=True, editable=False, db_index=True)
    thumbnail_dispatched_at = models.DateTimeField(null=True, editable=False)
    thumbnail_attempts = models.PositiveSmallIntegerField(db_default=0, default=0, editable=False)
    thumbnail_status = models.CharField(max_length=12, null=True, editable=False)
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["event", "status", "playable_on_mobile", "id"], name="video_playable_event_idx"),
            models.Index(fields=["event", "modified"], name="video_event_modified_idx"),
            models.Index(
                fields=["conversion_started_at"],
                condition=Q(status="PROCESSING"),
                name="video_processing_started_idx",
            ),
        ]

    def save(self, *args, **kwargs):
        from events.services.eligibility import save_asset  # pylint: disable=import-outside-toplevel,cyclic-import

        save_asset(self, args, kwargs)

    def delete(self, *args, **kwargs):
        result = VideoAsset.objects.filter(pk=self.pk).delete()
        self.pk = None
        return result

    def file_size_mb(self):
        """
        Returns the file size in MB, formatted to two decimal places.
        """
        if self.file_size is None:
            return ""
        return f"{self.file_size / (1024 * 1024):.2f}"

    file_size_mb.short_description = "File Size (MB)"

    def duration_hh_mm_ss(self):
        """
        Converts duration in seconds to hh:mm:ss format.
        """
        if self.duration is None:
            return ""

        seconds = int(self.duration)
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        remaining_seconds = seconds % 60

        return f"{hours:02d}:{minutes:02d}:{remaining_seconds:02d}"

    duration_hh_mm_ss.short_description = "Duration"

    def __str__(self):
        return self.title


class MediaAudit(models.Model):
    """Record the probe result used to certify or exclude an existing source."""
    asset = models.ForeignKey(VideoAsset, on_delete=models.CASCADE, related_name="audits")
    created_at = models.DateTimeField(auto_now_add=True)
    passed = models.BooleanField()
    details = models.JSONField()


class UploadSession(models.Model):
    """
    Durable state of one resumable video upload.

    ``offset`` is the number of contiguous bytes of the partial file that the server has fsynced and committed. It is
    the only source of truth for resuming. Writers hold a row lock while appending, so ``offset`` never moves without
    matching bytes on disk, except to be lowered to the on-disk size after data loss.
    """

    class UploadStatus(models.TextChoices):
        """Enum for upload session status"""

        UPLOADING = "UPLOADING", _("Uploading")
        FINALIZING = "FINALIZING", _("Finalizing")
        COMPLETED = "COMPLETED", _("Completed")
        FAILED = "FAILED", _("Failed")
        CANCELLED = "CANCELLED", _("Cancelled")
        EXPIRED = "EXPIRED", _("Expired")

    ACTIVE_STATUSES = (UploadStatus.UPLOADING, UploadStatus.FINALIZING)
    TERMINAL_STATUSES = (UploadStatus.COMPLETED, UploadStatus.FAILED, UploadStatus.CANCELLED, UploadStatus.EXPIRED)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(User, on_delete=models.DO_NOTHING, related_name="upload_sessions")
    client_key = models.CharField(max_length=64, blank=True, default="")
    filename = models.CharField(max_length=255)
    file_size = models.BigIntegerField()
    offset = models.BigIntegerField(default=0)
    checksum_sha256 = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(max_length=20, choices=UploadStatus.choices, default=UploadStatus.UPLOADING)
    error_code = models.CharField(max_length=50, blank=True, default="")
    # SET_NULL, not DO_NOTHING: VideoAsset is deletable in the admin and a DO_NOTHING FK would fail on the DB constraint
    video_asset = models.ForeignKey(
        VideoAsset, on_delete=models.SET_NULL, related_name="upload_sessions", null=True, blank=True
    )
    expires_at = models.DateTimeField()
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(file_size__gt=0), name="upload_session_file_size_positive"),
            models.CheckConstraint(
                condition=models.Q(offset__gte=0, offset__lte=models.F("file_size")),
                name="upload_session_offset_within_file",
            ),
            models.UniqueConstraint(
                fields=["owner", "client_key"],
                condition=~models.Q(client_key=""),
                name="upload_session_unique_client_key",
            ),
        ]
        indexes = [
            models.Index(fields=["status", "expires_at"], name="upload_session_status_exp_idx"),
        ]

    def __str__(self):
        return f"{self.id} ({self.status})"


class EventPresenter(models.Model):
    """Model to store presenters for an event"""

    event = models.ForeignKey(Event, on_delete=models.DO_NOTHING)
    user = models.ForeignKey(User, on_delete=models.DO_NOTHING)

    class Meta:
        unique_together = ("event", "user")

    def __str__(self):
        return f"{self.user.first_name} {self.user.last_name}"


class MediaRendition(models.Model):
    """Identify an immutable version of downloadable video content."""
    video_asset = models.ForeignKey(VideoAsset, on_delete=models.SET_NULL, null=True, related_name="renditions")
    media_version = models.PositiveIntegerField()
    kind = models.CharField(max_length=10, choices=[("mp4", "MP4"), ("hls", "HLS")])
    label = models.CharField(max_length=16)
    height = models.PositiveIntegerField()
    bitrate_kbps = models.PositiveIntegerField()
    file = models.FileField(storage=MediaStorage("renditions"), null=True)
    size_bytes = models.BigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True)

    def __str__(self):
        return f"{self.video_asset_id}/{self.media_version}/{self.label}"

    @property
    def source_file(self):
        """Original references the certified asset without duplicating its bytes."""
        return self.video_asset.video_file if self.label == "original" and self.video_asset_id else self.file

    class Status(models.TextChoices):
        """Track availability independently for each encoded variant."""
        PENDING = "PENDING"
        PROCESSING = "PROCESSING"
        READY = "READY"
        FAILED = "FAILED"
        RETIRED = "RETIRED"

    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["video_asset", "media_version", "kind", "label"], name="uniq_rendition"
            )
        ]
        indexes = [
            models.Index(fields=["video_asset", "media_version", "kind", "status"], name="rendition_lookup_idx"),
            models.Index(fields=["id"], condition=Q(status="RETIRED"), name="rendition_retired_idx"),
        ]


class DownloadLicense(models.Model):
    """Scope offline rights to a session and one asset association."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    transfer_id = models.UUIDField()
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    session = models.ForeignKey("users.DeviceSession", on_delete=models.CASCADE)
    event_id = models.IntegerField()
    video_asset = models.ForeignKey(VideoAsset, on_delete=models.SET_NULL, null=True)
    association_id = models.UUIDField()
    rendition = models.ForeignKey(MediaRendition, on_delete=models.SET_NULL, null=True)
    media_version = models.PositiveIntegerField()
    revision = models.PositiveBigIntegerField(default=1)
    issued_at = models.DateTimeField(auto_now_add=True)
    offline_valid_until = models.DateTimeField()
    last_validated_at = models.DateTimeField(null=True)
    validated_visibility_version = models.PositiveBigIntegerField()
    snapshot_modified = models.DateTimeField(null=True)
    revoked_at = models.DateTimeField(null=True)
    revoke_reason = models.CharField(max_length=24, blank=True)
    deleted_at = models.DateTimeField(null=True)

    def __str__(self):
        return str(self.pk)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["session", "transfer_id"], name="uniq_transfer")]
        indexes = [
            models.Index(fields=["video_asset", "revoked_at"]),
            models.Index(fields=["session", "deleted_at"]),
            models.Index(
                fields=["event_id"],
                condition=Q(revoked_at__isnull=True, deleted_at__isnull=True),
                name="license_live_event_idx",
            ),
            models.Index(
                fields=["user", "offline_valid_until"],
                condition=Q(revoked_at__isnull=True, deleted_at__isnull=True),
                name="license_live_user_idx",
            ),
        ]

    @transaction.atomic
    def save(self, *args, **kwargs):
        if self.session.kind == "reviewer":
            from events.services.licenses import (  # pylint: disable=import-outside-toplevel,cyclic-import
                enforce_review_limit,
            )

            enforce_review_limit(self)
        super().save(*args, **kwargs)


class TransferClaim(models.Model):
    """Serialize a native reservation with cancellation, including cancellation before issue."""

    class State(models.TextChoices):
        """Issuing exists only within the issuing transaction."""
        ISSUING = "issuing"
        ISSUED = "issued"
        CANCELLED = "cancelled"

    session = models.ForeignKey("users.DeviceSession", on_delete=models.CASCADE)
    transfer_id = models.UUIDField()
    state = models.CharField(max_length=10, choices=State.choices)
    request_hash = models.CharField(max_length=64, blank=True)
    license = models.OneToOneField(DownloadLicense, null=True, on_delete=models.SET_NULL)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["session", "transfer_id"], name="uniq_transfer_claim")]

    def __str__(self):
        return f"{self.transfer_id} ({self.state})"


class DownloadAttempt(models.Model):
    """One admission across media objects, servers and transparent transport retries."""

    attempt_id = models.UUIDField(primary_key=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "download_attempt"

    def __str__(self):
        return str(self.attempt_id)


class WatchProgress(models.Model):
    """Canonical position for a single viewer and version of a recording."""

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    event = models.ForeignKey(Event, on_delete=models.CASCADE)
    asset_id = models.PositiveBigIntegerField()
    media_version = models.PositiveIntegerField()
    position_s = models.PositiveIntegerField()
    duration_s = models.PositiveIntegerField()
    completed_at = models.DateTimeField(null=True)
    reset_at = models.DateTimeField(null=True, blank=True)
    revision = models.PositiveIntegerField(default=0)
    play_session_id = models.UUIDField(null=True)
    origin_platform = models.CharField(max_length=8)
    server_received_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.user_id}/{self.asset_id}/{self.media_version} r{self.revision}"

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "event", "asset_id", "media_version"], name="uniq_progress")
        ]
        indexes = [
            models.Index(fields=["user", "-server_received_at"]),
            models.Index(
                fields=["user", "-server_received_at", "-id"],
                condition=Q(completed_at__isnull=True, position_s__gte=30),
                name="progress_in_progress_idx",
            ),
            models.Index(fields=["server_received_at"], name="progress_received_idx"),
        ]


class WatchProgressSession(models.Model):
    """Preserve each play session's independent sequence floor."""

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    asset_id = models.PositiveBigIntegerField()
    media_version = models.PositiveIntegerField()
    play_session_id = models.UUIDField()
    highest_sequence = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.user_id}/{self.play_session_id}"

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "asset_id", "media_version", "play_session_id"], name="uniq_progress_session"
            )
        ]
        indexes = [models.Index(fields=["updated_at"], name="progress_session_updated_idx")]


class ProgressMutationReceipt(models.Model):
    """Replay exactly the committed response through the outbox retry window."""

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    mutation_id = models.UUIDField()
    request_hash = models.CharField(max_length=64)
    response_json = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    def __str__(self):
        return f"{self.user_id}/{self.mutation_id}"

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "mutation_id"], name="uniq_progress_mutation")]


class HlsPackage(models.Model):
    """Reserve one worker slot per version and publish only a complete object inventory."""

    asset = models.ForeignKey(VideoAsset, on_delete=models.SET_NULL, null=True)
    retired_asset_id = models.PositiveBigIntegerField(null=True)
    reuse_for_version = models.PositiveIntegerField(null=True)
    retired_at = models.DateTimeField(null=True, db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    last_failed_at = models.DateTimeField(null=True)
    media_version = models.PositiveIntegerField()
    status = models.CharField(max_length=12, choices=MediaRendition.Status.choices, db_index=True)
    inventory = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.asset_id or self.retired_asset_id}/{self.media_version} ({self.status})"

    class Meta:
        constraints = [models.UniqueConstraint(fields=["asset", "media_version"], name="uniq_hls_package")]
        indexes = [
            models.Index(
                fields=["status", "updated_at"],
                condition=Q(status__in=["PENDING", "PROCESSING"]),
                name="hls_active_updated_idx",
            ),
        ]
