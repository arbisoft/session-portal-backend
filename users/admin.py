from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin

from users.forms import CustomUserCreationForm
from users.models import DeviceSession, MobileAppConfig, UserProfile
from users.sessions import revoke_user_sessions

User = get_user_model()


class CustomUserAdmin(UserAdmin):
    """ Custom Admin for User Model"""
    add_form = CustomUserCreationForm
    add_fieldsets = (
        (None, {
            "classes": ("wide",),
            "fields": ("username", "email", "first_name", "last_name", "password1", "password2"),
        }),
    )
    search_fields = ['first_name', 'last_name', 'email']

    def save_model(self, request, obj, form, change):
        """Close access in the admin transaction before committing a deactivation."""
        if change and "is_active" in form.changed_data and not obj.is_active:
            revoke_user_sessions(obj.pk)
        super().save_model(request, obj, form, change)


admin.site.unregister(User)
admin.site.register(User, CustomUserAdmin)


class ProfileInline(admin.StackedInline):
    """Allow authorized operators to set the reviewer account deadline."""

    model = UserProfile
    readonly_fields = ("avatar_url",)
    extra = 1


CustomUserAdmin.inlines = [ProfileInline]
admin.site.register(MobileAppConfig)


@admin.register(DeviceSession)
class SessionAdmin(admin.ModelAdmin):
    """Show session lifecycle information without credential material."""

    fields = (
        "id",
        "user",
        "kind",
        "created",
        "last_seen_at",
        "expires_hard_at",
        "refresh_expires_at",
        "revoked_at",
        "expired_at",
        "revoke_reason",
    )
    readonly_fields = fields
    list_display = ("user", "kind", "created", "revoked_at", "expired_at")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
