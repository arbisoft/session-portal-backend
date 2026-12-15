from django.urls import path

from users.v1 import devices, engagement

urlpatterns = [
    path("follows/", engagement.Follows.as_view(), name="follows"),
    path("follows/<str:kind>/<int:target_id>/", engagement.Follow.as_view(), name="follow"),
    path("notification-settings/", engagement.Settings.as_view(), name="notification-settings"),
    path("notifications/", engagement.Inbox.as_view(), name="notifications"),
    path("notifications/read/", engagement.Read.as_view(), name="notifications-read"),
    path("notifications/<uuid:notification_id>/", engagement.Resolve.as_view(), name="notification"),
    path("devices/", devices.Devices.as_view(), name="devices"),
    path("devices/<uuid:device_id>/", devices.Register.as_view(), name="device-registration"),
    path("devices/<uuid:device_id>/push/", devices.Withdraw.as_view(), name="device-push"),
    path("devices/<uuid:device_id>/revoke/", devices.RevokeDevice.as_view(), name="device-revoke"),
    path("devices/revoke-others/", devices.RevokeOthers.as_view(), name="device-revoke-others"),
]
