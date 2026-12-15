from django.db import models


class ProtectedFieldMutationError(ValueError):
    """Use the locked eligibility service for changes affecting published media."""


class ProtectedQuerySet(models.QuerySet):
    protected = frozenset()

    def check_fields(self, fields):
        if self.protected.intersection(fields):
            raise ProtectedFieldMutationError("Protected field requires the eligibility service")

    def update(self, **kwargs):
        self.check_fields(kwargs)
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, **kwargs):
        self.check_fields(fields)
        return super().bulk_update(objs, fields, **kwargs)

    def bulk_create(self, *args, **kwargs):
        raise ProtectedFieldMutationError("Create events and assets individually")


class VideoAssetQuerySet(ProtectedQuerySet):
    protected = frozenset(
        {
            "event",
            "event_id",
            "video_file",
            "status",
            "captions_file",
            "media_version",
            "association_id",
            "playable_on_mobile",
        }
    )

    def delete(self):
        from events.services.eligibility import delete_assets

        return delete_assets(self)
