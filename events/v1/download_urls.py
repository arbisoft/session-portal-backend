from django.urls import path

from events.v1.downloads import AbortView, DeleteView, IssueView, RenewView, ValidateView
from events.v1.playback import DownloadFileView

urlpatterns = [
    path("", IssueView.as_view(), name="download-issue"),
    path("validate/", ValidateView.as_view(), name="download-validate"),
    path("by-transfer/<uuid:transfer_id>/", AbortView.as_view(), name="download-abort"),
    path("<uuid:license_id>/", DeleteView.as_view(), name="download-delete"),
    path("<uuid:license_id>/renew-url/", RenewView.as_view(), name="download-renew"),
    path("<uuid:license_id>/file/", DownloadFileView.as_view(), name="download-file"),
]
