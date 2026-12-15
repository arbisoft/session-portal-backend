import base64
import binascii
import logging
import os
from functools import partial

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.urls import reverse

from events.grants import caption_url, thumbnail_paths
from events.models import (
    Event,
    EventPresenter,
    Playlist,
    Tag,
    UploadSession,
    VideoAsset,
    validate_video_extension,
    validate_video_filename,
)
from events.services.eligibility import change_asset
from events.v1.streaming import video_playback_type
from events.v1.uploads import clean_display_filename, confirmed_offset

logger = logging.getLogger("asp_api")
user_model = get_user_model()

VIDEO_ASSET_ASSIGNED_ERROR = "This video asset is already assigned to an event."
# The model's TextField has no limit of its own; this mirrors the 5000-character limit of the frontend upload form.
EVENT_DESCRIPTION_MAX_LENGTH = 5000


def video_stream_path(event_slug: str | None) -> str:
    """
    Path of the authenticated endpoint that streams an event's video; raw ``/media/`` URLs are never exposed.

    Returns ``''`` for an event without a slug, which the ``<slug:event_slug>`` route cannot address.
    """
    if not event_slug:
        return ""
    return reverse("video-asset-stream", args=[event_slug])


class PublisherSerializer(serializers.ModelSerializer):
    """Serializer for the publisher field in the Event model"""

    class Meta:
        model = user_model
        fields = ("id", "first_name", "last_name")


class EventPresenterSerializer(serializers.ModelSerializer):
    """Serializer for the EventPresenter model"""

    first_name = serializers.CharField(source="user.first_name")
    last_name = serializers.CharField(source="user.last_name")
    user_id = serializers.IntegerField(source="user.id")
    email = serializers.EmailField(source="user.email")

    class Meta:
        model = EventPresenter
        fields = ("user_id", "first_name", "last_name", "email")


class TaxonomySerializer(serializers.Serializer):
    """Keep stable filter IDs alongside legacy name arrays."""
    id = serializers.IntegerField()
    name = serializers.CharField()


class EventSerializer(serializers.ModelSerializer):
    """Serializer for the Event model"""

    thumbnails = serializers.SerializerMethodField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._thumbnail_paths = {}

    def paths(self, event):
        """Generate thumbnail links using the already-prefetched event."""
        if event.pk not in self._thumbnail_paths:
            video = event.playable_video()
            if video:
                video.event = event
            self._thumbnail_paths[event.pk] = thumbnail_paths(self.context.get("request"), video)
        return self._thumbnail_paths[event.pk]

    def get_thumbnails(self, event) -> dict[str, str]:
        """Expose absolute variant URLs after the protected media cutover."""
        if not (settings.PROTECTED_MEDIA or settings.REVIEW_ENVIRONMENT):
            return {}
        return {width: settings.PUBLIC_API_ORIGIN + url for width, url in self.paths(event).items()}

    tags_detail = serializers.SerializerMethodField()
    playlists_detail = serializers.SerializerMethodField()
    video_id = serializers.IntegerField(source="playable_video.pk", default=None, allow_null=True)
    media_version = serializers.IntegerField(source="playable_video.media_version", default=None, allow_null=True)
    file_size = serializers.IntegerField(source="playable_video.file_size", default=None, allow_null=True)
    view_count = serializers.IntegerField(source="playable_video.view_count", default=None, allow_null=True)
    video_status = serializers.CharField(source="playable_video.status", default="PROCESSING")
    modified = serializers.SerializerMethodField()
    has_captions = serializers.SerializerMethodField()
    thumbnail_url = serializers.SerializerMethodField()

    @extend_schema_field(serializers.DateTimeField())
    def get_modified(self, event):
        """Report the most recent event or source modification."""
        return serializers.DateTimeField().to_representation(
            max([event.modified] + [v.modified for v in event.videos.all()])
        )

    def get_has_captions(self, event) -> bool:
        """Indicate whether the selected source has a caption attachment."""
        video = event.playable_video()
        return bool(video and video.captions_file and video.captions_file.name.lower().endswith(".vtt"))

    def get_thumbnail_url(self, event) -> str:
        """Qualify poster paths with the public origin even on loopback requests."""
        relative = self.get_thumbnail(event)
        return settings.PUBLIC_API_ORIGIN + relative if relative else ""

    @extend_schema_field(TaxonomySerializer(many=True))
    def get_tags_detail(self, event):
        """Return tag IDs with display names."""
        return TaxonomySerializer(event.tags.all(), many=True).data

    @extend_schema_field(TaxonomySerializer(many=True))
    def get_playlists_detail(self, event):
        """Return playlist IDs with display names."""
        return TaxonomySerializer(event.playlists.all(), many=True).data

    publisher = PublisherSerializer(source="creator")
    tags = serializers.SerializerMethodField()
    thumbnail = serializers.SerializerMethodField()
    video_file = serializers.SerializerMethodField()
    video_duration = serializers.SerializerMethodField()
    presenters = serializers.SerializerMethodField()
    playlists = serializers.SerializerMethodField()

    class Meta:
        model = Event
        fields = (
            "id",
            "title",
            "slug",
            "description",
            "publisher",
            "event_time",
            "event_type",
            "status",
            "is_featured",
            "tags",
            "thumbnail",
            "video_duration",
            "presenters",
            "playlists",
            "video_file",
            "tags_detail",
            "playlists_detail",
            "video_id",
            "media_version",
            "file_size",
            "view_count",
            "video_status",
            "modified",
            "has_captions",
            "thumbnail_url",
            "thumbnails",
        )

    @staticmethod
    def get_tags(event) -> list[str]:
        """Get the tags of an event"""
        return [tag.name for tag in event.tags.all()]

    def get_thumbnail(self, event) -> str:
        """Resolve the primary poster using the configured media phase."""
        return self.paths(event).get("w640", "")

    @staticmethod
    def get_video_file(event) -> str:
        """Authenticated stream endpoint of the event's video if available (never the raw media URL)"""
        return video_stream_path(event.slug) if event.playable_video() else ""

    @staticmethod
    def get_video_duration(event) -> int | None:
        """Duration of the video the stream plays, if available"""
        video = event.playable_video()
        return video.duration if video and video.duration else None

    @staticmethod
    @extend_schema_field(EventPresenterSerializer(many=True))
    def get_presenters(event):
        """Get presenters of an event"""
        return EventPresenterSerializer(event.eventpresenter_set.all(), many=True).data

    @staticmethod
    def get_playlists(event) -> list[str]:
        """Get the playlists of an event"""
        return [playlist.name for playlist in event.playlists.all()]


class VideoAssetSerializer(serializers.ModelSerializer):
    """Serializer for the VideoAsset model"""

    event = EventSerializer()
    thumbnail = serializers.SerializerMethodField()
    captions_file = serializers.SerializerMethodField()

    def get_thumbnail(self, video) -> str | None:
        """Resolve the primary poster using the configured media phase."""
        path = thumbnail_paths(self.context.get("request"), video).get("w640")
        return settings.PUBLIC_API_ORIGIN + path if path else None

    def get_captions_file(self, video) -> str | None:
        """Preserve the legacy caption path until the protected WebVTT cutover."""
        if settings.PROTECTED_MEDIA or settings.REVIEW_ENVIRONMENT:
            return caption_url(self.context.get("request"), video)
        return settings.PUBLIC_API_ORIGIN + video.captions_file.url if video.captions_file else None

    video_file = serializers.SerializerMethodField()
    video_type = serializers.SerializerMethodField()

    class Meta:
        model = VideoAsset
        fields = (
            "title",
            "video_file",
            "video_type",
            "duration",
            "thumbnail",
            "status",
            "file_size",
            "view_count",
            "event",
            "captions_file",
        )

    @staticmethod
    def get_video_file(video_asset) -> str:
        """
        Stream endpoint of the event's playable video, same as ``EventSerializer``; ``''`` without an event.

        Callers must load the event through ``Event.objects.with_card_data()`` so ``videos`` is prefetched.
        """
        event = video_asset.event
        return EventSerializer.get_video_file(event) if event else ""

    @staticmethod
    def get_video_type(video_asset) -> str:
        """Media type the player should declare for ``video_file``; ``''`` when there is no playable video"""
        event = video_asset.event
        video = event.playable_video() if event else None
        return video_playback_type(video.video_file.name) if video else ""


class TagListSerializer(serializers.ModelSerializer):
    """Serializer for Tag List View"""

    class Meta:
        model = Tag
        fields = ("id", "name")


class PlaylistListSerializer(serializers.ModelSerializer):
    """Serializer for Playlist List View"""

    class Meta:
        model = Playlist
        fields = ("id", "name")


class VideoAssetCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating a VideoAsset via file upload"""

    # Write-only: the response must not carry the file's /media/ URL. Playback goes through the authenticated stream.
    video_file = serializers.FileField(required=True, write_only=True, validators=[validate_video_extension])

    class Meta:
        model = VideoAsset
        fields = ("id", "title", "video_file", "status")
        read_only_fields = ("id", "title", "status")

    def create(self, validated_data):
        """Store the source and queue normalization after commit."""
        filename = validated_data["video_file"].name
        title = os.path.splitext(os.path.basename(filename))[0]
        return VideoAsset.objects.create(title=title, video_file=validated_data["video_file"], status="PROCESSING")


class EventCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating an Event with all related data"""

    presenter_ids = serializers.ListField(
        child=serializers.PrimaryKeyRelatedField(queryset=user_model.objects.all()),
        write_only=True,
        required=False,
        default=list,
    )
    playlists = serializers.PrimaryKeyRelatedField(queryset=Playlist.objects.all(), many=True, required=False)
    tags = serializers.PrimaryKeyRelatedField(queryset=Tag.objects.all(), many=True, required=False)
    video_asset_id = serializers.PrimaryKeyRelatedField(
        queryset=VideoAsset.objects.all(), source="video_asset", write_only=True
    )
    thumbnail = serializers.ImageField(required=False, allow_null=True)

    class Meta:
        model = Event
        fields = (
            "title",
            "description",
            "event_time",
            "playlists",
            "tags",
            "presenter_ids",
            "video_asset_id",
            "thumbnail",
        )
        extra_kwargs = {"description": {"max_length": EVENT_DESCRIPTION_MAX_LENGTH}}

    def validate_video_asset_id(self, value):
        """Ensure the video is processed and not already assigned to another event"""
        if value.event_id is not None:
            raise serializers.ValidationError(VIDEO_ASSET_ASSIGNED_ERROR)
        if value.status != VideoAsset.VideoStatus.READY:
            raise serializers.ValidationError("This video asset is not ready to be published.")
        return value

    @transaction.atomic
    def create(self, validated_data):
        """
        Create the event and attach the video asset to it.

        The eligibility service rechecks the locked asset and records first publication.
        """
        presenters = validated_data.pop("presenter_ids", [])
        playlists = validated_data.pop("playlists", [])
        tags = validated_data.pop("tags", [])
        video_asset = validated_data.pop("video_asset")
        thumbnail = validated_data.pop("thumbnail", None)

        video_asset = VideoAsset.objects.select_for_update().filter(pk=video_asset.pk, event__isnull=True).first()
        if video_asset is None:
            raise serializers.ValidationError({"video_asset_id": VIDEO_ASSET_ASSIGNED_ERROR})

        event = Event.objects.create(
            creator=self.context["request"].user,
            event_type=Event.EventType.SESSION,
            status=Event.EventStatus.PUBLISHED,
            **validated_data,
        )

        if playlists:
            event.playlists.set(playlists)

        if tags:
            event.tags.set(tags)

        EventPresenter.objects.bulk_create(
            [EventPresenter(event=event, user=user) for user in dict.fromkeys(presenters)]
        )

        if not change_asset(
            video_asset.pk, expected={"event__isnull": True, "status": "READY"}, event_id=event.pk
        ):
            raise serializers.ValidationError({"video_asset_id": VIDEO_ASSET_ASSIGNED_ERROR})
        if thumbnail:
            transaction.on_commit(partial(self.store_thumbnail, video_asset, thumbnail))

        return event

    @staticmethod
    def store_thumbnail(video_asset, thumbnail):
        """
        Write the uploaded cover and point the asset at it.

        Runs after the event transaction commits, so a rollback never leaves an orphan file behind. A storage failure
        is logged and the event keeps the thumbnail generated from the video.
        """
        try:
            video_asset.thumbnail.save(thumbnail.name, thumbnail, save=False)
        except OSError:
            logger.exception("event_thumbnail_store_failed asset=%s", video_asset.pk)
            return
        change_asset(video_asset.pk, thumbnail=video_asset.thumbnail.name)

    def to_representation(self, instance):
        """Serialize a freshly loaded event so presenters, tags and videos cost no per-row queries"""
        event = Event.objects.with_card_data().get(pk=instance.pk)
        return EventSerializer(event, context=self.context).data


class UploadSessionCreateSerializer(serializers.Serializer):
    """Validates the request that starts a resumable upload"""

    filename = serializers.CharField(max_length=255)
    file_size = serializers.IntegerField(min_value=1)
    checksum_sha256 = serializers.RegexField(r"^[0-9a-fA-F]{64}$", required=False, allow_blank=True, default="")
    client_key = serializers.RegexField(r"^[A-Za-z0-9_-]{8,64}$", required=False, allow_blank=True, default="")

    def validate_filename(self, value):
        """Keep a display-only name and require a supported video extension"""
        filename = clean_display_filename(value)
        validate_video_filename(filename)
        return filename

    def validate_file_size(self, value):
        """Reject files above the configured upload limit"""
        if value > settings.RESUMABLE_UPLOAD_MAX_FILE_BYTES:
            raise serializers.ValidationError(
                f"File is too large. The maximum size is {settings.RESUMABLE_UPLOAD_MAX_FILE_BYTES} bytes."
            )
        return value

    def validate_checksum_sha256(self, value):
        """Normalize to lower case so it compares with hashlib digests"""
        return value.lower()


class UploadChunkHeadersSerializer(serializers.Serializer):
    """Validates the headers of a chunk request. The chunk bytes themselves are streamed, never parsed"""

    offset = serializers.IntegerField(min_value=0)
    content_length = serializers.IntegerField(min_value=1)
    checksum = serializers.CharField(required=False, allow_blank=True, default="")

    @classmethod
    def from_request(cls, request):
        """Build the serializer from the ``Upload-Offset``, ``Content-Length`` and ``Upload-Checksum`` headers"""
        return cls(
            data={
                "offset": request.headers.get("Upload-Offset"),
                "content_length": request.META.get("CONTENT_LENGTH") or None,
                "checksum": request.headers.get("Upload-Checksum", ""),
            }
        )

    def validate_checksum(self, value):
        """Accept the tus form ``sha256 <base64 digest>`` and return the digest as hex"""
        if not value:
            return ""
        algorithm, _, encoded = value.partition(" ")
        try:
            digest = base64.b64decode(encoded.strip(), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise serializers.ValidationError('Upload-Checksum must be "sha256 <base64 digest>".') from exc
        if algorithm.lower() != "sha256" or len(digest) != 32:
            raise serializers.ValidationError('Upload-Checksum must be "sha256 <base64 digest>".')
        return digest.hex()


class UploadSessionSerializer(serializers.ModelSerializer):
    """Representation of an upload session. ``offset`` is the confirmed, disk-reconciled resume position"""

    offset = serializers.SerializerMethodField()
    video_asset_id = serializers.IntegerField(read_only=True)
    upload_status = serializers.CharField(source="status", read_only=True)
    chunk_size = serializers.SerializerMethodField(help_text="Chunk size the client should use")
    max_chunk_size = serializers.SerializerMethodField(help_text="Largest chunk the server accepts")

    class Meta:
        model = UploadSession
        fields = (
            "id",
            "filename",
            "file_size",
            "offset",
            "upload_status",
            "error_code",
            "video_asset_id",
            "expires_at",
            "chunk_size",
            "max_chunk_size",
        )
        read_only_fields = fields

    @staticmethod
    def get_offset(session) -> int:
        """Committed bytes the client does not need to send again"""
        return confirmed_offset(session)

    @staticmethod
    def get_chunk_size(_session) -> int:
        """Chunk size the client should use, from settings rather than from the session"""
        return settings.RESUMABLE_UPLOAD_CHUNK_BYTES

    @staticmethod
    def get_max_chunk_size(_session) -> int:
        """Largest chunk the server accepts, from settings rather than from the session"""
        return settings.RESUMABLE_UPLOAD_MAX_CHUNK_BYTES
