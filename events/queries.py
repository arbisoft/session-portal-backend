from django.db import models


class ProtectedFieldMutationError(ValueError):
    """Use the locked eligibility service for changes affecting published media."""


class ProtectedQuerySet(models.QuerySet):
    """Prevent bulk writes from bypassing publication and revocation hooks."""

    protected = frozenset()

    def check_fields(self, fields):
        """Reject writes to protected columns even for empty querysets."""
        if self.protected.intersection(fields):
            raise ProtectedFieldMutationError("Protected field requires the eligibility service")

    def update(self, **kwargs):
        self.check_fields(kwargs)
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        self.check_fields(fields)
        return super().bulk_update(objs, fields, batch_size=batch_size)

    def bulk_create(self, *args, **kwargs):
        raise ProtectedFieldMutationError("Create events and assets individually")


class VideoAssetQuerySet(ProtectedQuerySet):
    """Serialize deletion with publication changes and licence revocation."""

    protected = frozenset(
        {
            "event",
            "event_id",
            "video_file",
            "status",
            "captions_file",
            "captions_source",
            "media_version",
            "association_id",
            "playable_on_mobile",
        }
    )

    def delete(self):
        from events.services.eligibility import delete_assets  # pylint: disable=import-outside-toplevel,cyclic-import

        return delete_assets(self)
