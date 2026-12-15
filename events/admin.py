from django.contrib import admin
from django.db import models, transaction
from django.db.models.functions import Coalesce
from django.forms import Textarea, TextInput

from events.forms import EventAdminForm, EventPresenterForm, VideoAssetForm
from events.models import Event, EventPresenter, Playlist, PublicationCandidate, Tag, UploadSession, VideoAsset
from events.services.eligibility import change_asset, publication_targets
from events.tasks import download_google_drive_video


class VideoAssetAdmin(admin.ModelAdmin):
    """ Custom Admin for VideoAsset model """
    form = VideoAssetForm
    list_display = ('title', 'event', 'status', 'duration_hh_mm_ss', 'file_size_mb', 'created')
    search_fields = ('title',)
    autocomplete_fields = ('event',)
    formfield_overrides = {
        models.CharField: {'widget': TextInput(attrs={'style': 'width: 100%'})},
    }

    def save_model(self, request, obj, form, change):
        link = form.cleaned_data.get("google_drive_link")
        if link:
            obj.status = VideoAsset.VideoStatus.PROCESSING
        super().save_model(request, obj, form, change)
        if link:
            transaction.on_commit(lambda: download_google_drive_video.delay(obj.pk, link))


class UploadSessionAdmin(admin.ModelAdmin):
    """ Read-only view of resumable upload sessions for operators """
    list_display = ('id', 'owner', 'filename', 'status', 'offset', 'file_size', 'expires_at', 'modified')
    list_filter = ('status',)
    list_select_related = ('owner',)
    search_fields = ('id', 'filename', 'owner__email')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class EventPresenterInline(admin.StackedInline):
    """ Custom StackedInline admin for EventPresenter """
    model = EventPresenter
    form = EventPresenterForm
    extra = 1
    autocomplete_fields = ('user',)


class EventAdmin(admin.ModelAdmin):
    """ Custom Admin for Event model """
    actions = ["send_test_notification"]

    @admin.action(description="Send test notification to me")
    def send_test_notification(self, request, queryset):
        """Only the requesting staff user receives test alerts."""
        from users.push.publication import send_test  # pylint: disable=import-outside-toplevel

        count = sum(send_test(request.user, event) for event in queryset)
        self.message_user(request, f"Created {count} personal test notifications.")

    form = EventAdminForm
    list_display = ('title', 'event_time', 'get_view_count', 'get_presenters', 'status')
    search_fields = ('title', 'description')
    filter_horizontal = ('tags', 'playlists')
    formfield_overrides = {
        models.CharField: {'widget': TextInput(attrs={'style': 'width: 100%'})},
        models.TextField: {'widget': Textarea(attrs={'style': 'width: 100%'})},
    }
    inlines = [EventPresenterInline]
    autocomplete_fields = ('creator', )
    ordering = ('-event_time', 'title')
    list_editable = ('status', )

    fieldsets = (
        (None, {
            'fields': ('creator', 'title', 'slug', 'description', 'event_time',
                       'event_type', 'status', 'is_featured', 'review_only',
                       'tags', 'playlists', 'videoasset',)
        }),
    )

    def has_delete_permission(self, request, obj=None):
        """ Do not allow deletion of Event directly """
        return False

    def get_queryset(self, request):
        """ Annotate the total views of an event's videos and prefetch presenters for the list """
        return super().get_queryset(request).annotate(
            total_view_count=Coalesce(models.Sum('videos__view_count'), 0)
        ).prefetch_related('presenters')

    def get_view_count(self, obj):
        """ Total views across the event's videos """
        return obj.total_view_count

    get_view_count.short_description = "Views"
    get_view_count.admin_order_field = "total_view_count"

    def get_presenters(self, obj):
        """ Fetch Presenter First Name and Last Name """
        return ", ".join([f"{p.first_name} {p.last_name}" for p in obj.presenters.all()])

    get_presenters.short_description = "Presenters"

    def save_model(self, request, obj, form, change):
        form.first_publication = not change or not Event.objects.select_for_update().get(pk=obj.pk).first_eligible_at
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        """Freeze first publication after the admin has saved taxonomy and presenter inlines."""
        super().save_related(request, form, formsets, change)
        obj = form.instance
        if "videoasset" in form.cleaned_data:
            self.assign_asset(obj, form.cleaned_data["videoasset"])
        if form.first_publication:
            PublicationCandidate.objects.filter(event=obj, processed_at=None).update(targets=publication_targets(obj))

    @staticmethod
    def assign_asset(obj, videoasset):
        """A status-only changelist edit carries no asset field and must preserve attachments."""
        for previous in obj.videos.exclude(pk=getattr(videoasset, "pk", None)):
            change_asset(previous.pk, event_id=None)
        if videoasset:
            change_asset(videoasset.pk, event_id=obj.pk)


admin.site.register(Event, EventAdmin)
admin.site.register(Playlist)
admin.site.register(Tag)
admin.site.register(VideoAsset, VideoAssetAdmin)
admin.site.register(UploadSession, UploadSessionAdmin)
