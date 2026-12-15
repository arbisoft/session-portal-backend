from django.urls import path, re_path

from events.v1.downloads import DownloadOptionsView
from events.v1.hls import HlsView
from events.v1.playback import CaptionView, PlaybackView, ThumbnailView
from events.v1.views import (
    EventCreateView,
    EventRecommendationsView,
    EventsListView,
    PlaylistListView,
    TagListView,
    UploadSessionDetailView,
    UploadSessionFinalizeView,
    VideoAssetCreateView,
    VideoAssetDetailView,
    VideoAssetIncrementViewCountView,
    VideoAssetStreamView,
)

urlpatterns = [
    path("videoasset/<slug:event_slug>/download-options/", DownloadOptionsView.as_view(), name="download-options"),
    re_path(
        r"^videoasset/(?P<event_slug>[-a-zA-Z0-9_]+)/hls/"
        r"(?P<object_name>(?:master[.]m3u8|v/[0-9]+[.]m3u8|s/[0-9]+/(?:init[.]mp4|[0-9]+[.]m4s)"
        r"|sub/[a-z]{2}[.]m3u8|sub/[a-z]{2}/[0-9]+[.]vtt))$",
        HlsView.as_view(), name="hls",
    ),
    path("videoasset/<slug:event_slug>/playback/", PlaybackView.as_view(), name="playback"),
    re_path(
        r"^videoasset/(?P<event_slug>[-a-zA-Z0-9_]+)/captions/(?P<lang>[a-z]{2})\.vtt$",
        CaptionView.as_view(),
        name="caption",
    ),
    re_path(
        r"^videoasset/(?P<event_slug>[-a-zA-Z0-9_]+)/thumbnail/(?P<width>320|640|1280)\.(?P<ext>webp|jpg)$",
        ThumbnailView.as_view(),
        name="thumbnail",
    ),
    path('all/', EventsListView.as_view(), name='events-list'),
    path('videoasset/<slug:event_slug>/', VideoAssetDetailView.as_view(), name='video-asset-detail'),
    path(
        'videoasset/<slug:event_slug>/view/',
        VideoAssetIncrementViewCountView.as_view(),
        name='video-asset-increment-view',
    ),
    path('videoasset/<slug:event_slug>/stream/', VideoAssetStreamView.as_view(), name='video-asset-stream'),
    path('videoassets/', VideoAssetCreateView.as_view(), name='video-asset-create'),
    path('videoassets/<uuid:session_id>/', UploadSessionDetailView.as_view(), name='upload-session-detail'),
    path(
        'videoassets/<uuid:session_id>/finalize/',
        UploadSessionFinalizeView.as_view(),
        name='upload-session-finalize',
    ),
    path('playlists/', PlaylistListView.as_view(), name='playlist-list'),
    path('tags/', TagListView.as_view(), name='tag-list'),
    path('recommendations/<slug:event_slug>/', EventRecommendationsView.as_view(), name='recommendation'),
    path('', EventCreateView.as_view(), name='event-create'),
]
