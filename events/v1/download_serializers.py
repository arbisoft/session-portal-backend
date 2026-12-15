"""Input boundaries and allow-listed offline metadata."""

from rest_framework import serializers

from events.v1.serializers import TaxonomySerializer


class IssueRequestSerializer(serializers.Serializer):
    """A native reservation identifies one immutable selection."""

    transfer_id = serializers.UUIDField()
    event_id = serializers.IntegerField(min_value=1, max_value=2**31 - 1)
    rendition_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)


class ValidationItemSerializer(serializers.Serializer):
    """Describe the client's last stored snapshot."""

    license_id = serializers.UUIDField()
    event_id = serializers.IntegerField(min_value=1, max_value=2**31 - 1)
    media_version = serializers.IntegerField(min_value=1, max_value=2**31 - 1)
    modified = serializers.DateTimeField()


class ValidationRequestSerializer(serializers.Serializer):
    """A bounded validation page, also usable to anchor an empty library."""

    licenses = ValidationItemSerializer(many=True, max_length=200)


class OfflinePresenterSerializer(serializers.Serializer):
    """Keep identity and display names without persisting staff email."""

    user_id = serializers.IntegerField()
    first_name = serializers.CharField(source="user.first_name")
    last_name = serializers.CharField(source="user.last_name")


class OfflineEventSerializer(serializers.Serializer):
    """Only stable, private-library metadata belongs in the snapshot."""

    id = serializers.IntegerField()
    slug = serializers.CharField()
    title = serializers.CharField()
    description = serializers.CharField()
    event_time = serializers.DateTimeField()
    tags_detail = TaxonomySerializer(source="tags", many=True)
    playlists_detail = TaxonomySerializer(source="playlists", many=True)
    presenters = OfflinePresenterSerializer(source="eventpresenter_set", many=True)
    video_id = serializers.IntegerField(source="playable_video.pk")
    video_duration = serializers.IntegerField(source="playable_video.duration")
    view_count = serializers.IntegerField(source="playable_video.view_count")
    media_version = serializers.IntegerField(source="playable_video.media_version")
    modified = serializers.DateTimeField()


class RenditionSerializer(serializers.Serializer):
    """Exact media and sidecar sizes exclude network retry allowances."""

    id = serializers.IntegerField()
    label = serializers.CharField()
    height = serializers.IntegerField()
    size_bytes = serializers.IntegerField()
    caption_bytes = serializers.IntegerField()


class OptionsSerializer(serializers.Serializer):
    """A playable source may still be awaiting its first download."""

    streamable = serializers.BooleanField()
    downloadable = serializers.BooleanField()
    reason = serializers.ChoiceField(
        choices=["disabled", "processing", "not_supported", "variants_pending"], allow_null=True
    )
    renditions = RenditionSerializer(many=True)
    offline_valid_until_preview = serializers.DateTimeField()


class CaptionDownloadSerializer(serializers.Serializer):
    """Each sidecar gets its own checksum and purpose-bound token."""

    lang = serializers.CharField()
    label = serializers.CharField()
    url = serializers.URLField()
    size_bytes = serializers.IntegerField()
    sha256 = serializers.CharField()


class DownloadURLsSerializer(serializers.Serializer):
    """Short-lived URLs for a live licence."""

    url = serializers.URLField()
    url_expires_at = serializers.DateTimeField()
    captions = CaptionDownloadSerializer(many=True)


class LicenseSerializer(DownloadURLsSerializer):
    """A verified transfer descriptor. ETags are learned from the serving layer."""

    license_id = serializers.UUIDField()
    video_id = serializers.IntegerField()
    rendition_id = serializers.IntegerField()
    server_time = serializers.DateTimeField()
    revision = serializers.IntegerField()
    offline_valid_until = serializers.DateTimeField()
    size_bytes = serializers.IntegerField()
    sha256 = serializers.CharField()
    media_version = serializers.IntegerField()
    event = OfflineEventSerializer()


class LicenseResultSerializer(serializers.Serializer):
    """A terminal denial always takes precedence over a delayed success."""

    license_id = serializers.UUIDField()
    status = serializers.ChoiceField(
        choices=["valid", "updated", "renewed", "expired", "media_changed", "revoked"]
    )
    reason = serializers.CharField(allow_null=True)
    revision = serializers.IntegerField()
    offline_valid_until = serializers.DateTimeField(allow_null=True)
    event = OfflineEventSerializer(required=False)


class ValidationResponseSerializer(serializers.Serializer):
    """One independent decision for each item and a trusted UTC anchor."""

    server_time = serializers.DateTimeField()
    results = LicenseResultSerializer(many=True)


class DownloadErrorSerializer(serializers.Serializer):
    """Machine-readable errors on JSON response paths."""

    detail = serializers.CharField()
    code = serializers.CharField()
