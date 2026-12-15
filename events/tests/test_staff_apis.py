import re
from io import BytesIO
from unittest.mock import MagicMock, patch

import ffmpeg
import pytest
from PIL import Image
from rest_framework import status
from rest_framework.test import APIClient

from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from events.factories import EventFactory, PlaylistFactory, TagFactory, UserFactory, VideoAssetFactory
from events.models import Event, EventPresenter, Tag, VideoAsset
from events.tasks import normalise_upload
from events.tests.test_apis import make_playable
from events.v1.serializers import EVENT_DESCRIPTION_MAX_LENGTH, EventCreateSerializer

pytestmark = pytest.mark.usefixtures("mock_mp4_layout")


def fake_ffmpeg(duration):
    """ Build a stand-in for the ffmpeg module that probes a video of the given duration """
    def output(path, **kwargs):  # pylint: disable=unused-argument
        with open(path, 'wb') as thumbnail:
            thumbnail.write(b'thumbnail')
        return MagicMock()

    module = MagicMock()
    module.Error = ffmpeg.Error
    module.probe.return_value = {'format': {'duration': str(duration), 'format_name': 'mp4'},
                                 'streams': [{'index': 0, 'codec_type': 'video', 'codec_name': 'h264',
                                              'pix_fmt': 'yuv420p'}]}
    module.input.return_value.output.side_effect = output
    return module


@pytest.mark.django_db
class TestTagCreateAPI:
    """ Test cases for creating tags """

    def test_anonymous_cannot_create_tag(self):
        """ Test that unauthenticated requests are rejected """
        response = APIClient().post(reverse('tag-list'), {'name': 'python'}, format='json')

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert not Tag.objects.filter(name='python').exists()

    def test_non_staff_cannot_create_tag(self, user_client):
        """ Tag creation is part of the staff-only publishing workflow """
        response = user_client.post(reverse('tag-list'), {'name': 'python'}, format='json')

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not Tag.objects.filter(name='python').exists()

    def test_staff_can_create_tag(self, staff_client):
        """ Test that staff users can create a tag """
        response = staff_client.post(reverse('tag-list'), {'name': 'python'}, format='json')

        assert response.status_code == status.HTTP_201_CREATED
        assert Tag.objects.filter(name='python').exists()

    def test_duplicate_tag_name_is_rejected(self, staff_client):
        """ Test that a tag name that already exists returns a validation error """
        TagFactory(name='python')

        response = staff_client.post(reverse('tag-list'), {'name': 'python'}, format='json')

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert 'name' in response.data
        assert Tag.objects.filter(name='python').count() == 1

    def test_non_staff_can_still_list_tags(self, user_client):
        """ Listing stays available to any authenticated user """
        VideoAssetFactory(video_file='talk.mp4').event.tags.add(TagFactory(name='python'))

        response = user_client.get(reverse('tag-list'))

        assert response.status_code == status.HTTP_200_OK
        assert [tag['name'] for tag in response.data] == ['python']


@pytest.mark.django_db
class TestIncrementViewCountAPI:
    """ Test cases for the view count endpoint """

    def test_increment_skips_media_processing(self, user_client):
        """ Counting a view must not trigger the ffmpeg work done in VideoAsset.save() """
        video_asset = VideoAssetFactory(video_file='talk.mp4')
        url = reverse('video-asset-increment-view', args=[video_asset.event.slug])

        with patch.object(VideoAsset, 'save') as save:
            response = user_client.post(url)

        assert response.status_code == status.HTTP_200_OK
        assert response.data['view_count'] == 1
        save.assert_not_called()
        video_asset.refresh_from_db()
        assert video_asset.view_count == 1

    def test_unknown_event_returns_404(self, user_client):
        """ Test that an unknown event slug returns 404 """
        response = user_client.post(reverse('video-asset-increment-view', args=['missing']))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not VideoAsset.objects.exists()

    def test_anonymous_is_rejected(self):
        """ Counting a view requires authentication """
        response = APIClient().post(reverse('video-asset-increment-view', args=['talk']))

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_duplicate_slug_counts_playable_asset(self, user_client):
        """ Within the first event the playable video with the lowest pk is counted, not the others """
        event = EventFactory(slug='talk')
        unplayable = VideoAssetFactory(event=event)
        first_playable = VideoAssetFactory(event=event)
        second_playable = VideoAssetFactory(event=event)
        make_playable(first_playable, second_playable)
        EventFactory(slug='talk')

        response = user_client.post(reverse('video-asset-increment-view', args=['talk']))

        assert response.status_code == status.HTTP_200_OK
        assert response.data == {'view_count': 1}
        counts = dict(VideoAsset.objects.values_list('pk', 'view_count'))
        assert counts == {unplayable.pk: 0, first_playable.pk: 1, second_playable.pk: 0}

    def test_duplicate_slug_prefers_lowest_playable_event(self, user_client):
        """ The first claim stays with the original event when titles collide. """
        older_asset = VideoAssetFactory(event=EventFactory(slug='talk'))
        newer_asset = VideoAssetFactory(event=EventFactory(slug='talk'))
        make_playable(older_asset, newer_asset)

        response = user_client.post(reverse('video-asset-increment-view', args=['talk']))

        assert response.status_code == status.HTTP_200_OK
        assert response.data == {'view_count': 1}
        assert VideoAsset.objects.get(pk=older_asset.pk).view_count == 1
        assert VideoAsset.objects.get(pk=newer_asset.pk).view_count == 0

    def test_duplicate_slug_counts_the_streamed_asset(self, user_client):
        """ A playable video in a newer event is counted, because that is the one the stream serves """
        older_asset = VideoAssetFactory(event=EventFactory(slug='talk'))
        newer_asset = VideoAssetFactory(event=EventFactory(slug='talk'))
        make_playable(newer_asset)

        response = user_client.post(reverse('video-asset-increment-view', args=[newer_asset.event.slug]))

        assert response.status_code == status.HTTP_200_OK
        assert VideoAsset.objects.get(pk=older_asset.pk).view_count == 0
        assert VideoAsset.objects.get(pk=newer_asset.pk).view_count == 1

    def test_increment_query_budget(self, user_client, django_assert_num_queries):
        """ One update resolves and increments the asset, one read returns the new value """
        video_asset = VideoAssetFactory(event=EventFactory(slug='talk'), video_file='talk.mp4')
        VideoAssetFactory(event=EventFactory(slug='talk'))

        with django_assert_num_queries(7):
            response = user_client.post(reverse('video-asset-increment-view', args=['talk']))

        assert response.status_code == status.HTTP_200_OK
        assert response.data == {'view_count': 1}
        assert VideoAsset.objects.get(pk=video_asset.pk).view_count == 1


@pytest.mark.django_db
class TestVideoAssetCreateAPI:
    """ Test cases for uploading a video asset """

    @staticmethod
    def upload():
        """ Build a multipart payload with a small mp4 file """
        return {'video_file': SimpleUploadedFile('session.mp4', b'fake video content', content_type='video/mp4')}

    @pytest.mark.usefixtures('media_storage')
    def test_response_does_not_expose_the_media_url(self, staff_client):
        """ The stored file's /media/ URL is never returned, playback goes through the authenticated stream """
        with patch('events.media.ffmpeg', fake_ffmpeg(duration=10)):
            response = staff_client.post(reverse('video-asset-create'), self.upload(), format='multipart')

        assert response.status_code == status.HTTP_201_CREATED
        assert 'video_file' not in response.data
        assert '/media/' not in str(response.data)

    def test_anonymous_cannot_upload(self):
        """ Test that unauthenticated requests are rejected """
        response = APIClient().post(reverse('video-asset-create'), self.upload(), format='multipart')

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert not VideoAsset.objects.exists()

    def test_non_staff_cannot_upload(self, user_client):
        """ Test that regular users cannot upload videos """
        response = user_client.post(reverse('video-asset-create'), self.upload(), format='multipart')

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_unsupported_file_extension_is_rejected(self, staff_client):
        """ Test that a file that is not a supported video format never creates an asset """
        upload = {'video_file': SimpleUploadedFile('notes.txt', b'not a video', content_type='text/plain')}

        response = staff_client.post(reverse('video-asset-create'), upload, format='multipart')

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert 'video_file' in response.data
        assert not VideoAsset.objects.exists()

    def test_exe_is_rejected_with_allowed_formats(self, staff_client):
        """ The rejection names the offending extension and lists the allowed ones """
        upload = {'video_file': SimpleUploadedFile('malware.exe', b'MZ', content_type='application/octet-stream')}

        response = staff_client.post(reverse('video-asset-create'), upload, format='multipart')

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert [str(error) for error in response.data['video_file']] == [
            "Unsupported file type '.exe'. Allowed formats: avi, mov, mp4, webm."
        ]
        assert not VideoAsset.objects.exists()

    @pytest.mark.usefixtures('media_storage')
    def test_upload_waits_for_commit(self, staff_client, django_capture_on_commit_callbacks):
        """The response is available before the media worker begins."""
        with patch.object(normalise_upload, 'apply_async') as dispatch, patch('events.media.ffmpeg') as probe:
            with django_capture_on_commit_callbacks(execute=True):
                response = staff_client.post(reverse('video-asset-create'), self.upload(), format='multipart')
                dispatch.assert_not_called()
            probe.probe.assert_not_called()
            dispatch.assert_called_once_with(args=[response.data['id']], queue='media')
        assert response.status_code == status.HTTP_201_CREATED
        assert response.data['status'] == VideoAsset.VideoStatus.PROCESSING
        asset = VideoAsset.objects.get(pk=response.data['id'])
        assert asset.status == VideoAsset.VideoStatus.PROCESSING
        with patch('events.media.ffmpeg', fake_ffmpeg(duration=125.4)):
            normalise_upload(asset.pk)
        asset.refresh_from_db()
        assert asset.status == VideoAsset.VideoStatus.READY and asset.duration == 125

    @pytest.mark.usefixtures('media_storage')
    def test_unreadable_upload_fails_in_worker(self, staff_client):
        """A malformed source settles as failed without blocking the upload."""
        response = staff_client.post(reverse('video-asset-create'), self.upload(), format='multipart')
        assert response.status_code == status.HTTP_201_CREATED
        assert response.data['status'] == VideoAsset.VideoStatus.PROCESSING
        normalise_upload(response.data['id'])
        assert VideoAsset.objects.get(pk=response.data['id']).status == VideoAsset.VideoStatus.FAILED


@pytest.mark.django_db
@pytest.mark.usefixtures('media_storage')
class TestVideoAssetWorker:
    """ Test settlement of a newly uploaded asset """

    @staticmethod
    def video():
        """ Build a small uploaded mp4 file """
        return SimpleUploadedFile('session.mp4', b'fake video content', content_type='video/mp4')

    def process_video(self):
        """Run the queued job explicitly against the saved upload."""
        asset = VideoAsset.objects.create(title='Talk', video_file=self.video(), status='PROCESSING')
        normalise_upload(asset.pk)
        return VideoAsset.objects.get(pk=asset.pk)

    def test_positive_duration_is_ready(self):
        """ A probed duration marks the asset READY, in memory and in the database """
        with patch('events.media.ffmpeg', fake_ffmpeg(duration=125.4)):
            asset = self.process_video()

        assert asset.status == VideoAsset.VideoStatus.READY
        assert asset.duration == 125
        asset.refresh_from_db()
        assert asset.status == VideoAsset.VideoStatus.READY
        assert asset.title == 'Talk'

    def test_zero_duration_is_failed(self):
        """ A file that probes to zero seconds is marked FAILED, in memory and in the database """
        with patch('events.media.ffmpeg', fake_ffmpeg(duration=0)):
            asset = self.process_video()

        assert asset.status == VideoAsset.VideoStatus.FAILED
        asset.refresh_from_db()
        assert asset.status == VideoAsset.VideoStatus.FAILED

    def test_probe_error_is_failed(self):
        """ A worker probe failure leaves the asset FAILED with zero duration. """
        broken = fake_ffmpeg(duration=0)
        broken.probe.side_effect = ffmpeg.Error('ffprobe', b'', b'invalid data')

        with patch('events.media.ffmpeg', broken):
            asset = self.process_video()

        assert asset.duration == 0
        assert VideoAsset.objects.get(pk=asset.pk).status == VideoAsset.VideoStatus.FAILED

    def test_file_is_processed_once(self):
        """ The status is written without a second save(), so ffmpeg probes the file only once """
        ffmpeg_mock = fake_ffmpeg(duration=60)

        with patch('events.media.ffmpeg', ffmpeg_mock):
            self.process_video()

        assert ffmpeg_mock.probe.call_count == 1


@pytest.mark.django_db
class TestEventCreateAPI:
    """ Test cases for creating an event """

    @staticmethod
    def payload(video_asset_id, **extra):
        """ Build a valid event creation payload """
        data = {
            'title': 'Intro to Django',
            'description': 'A session about Django',
            'event_time': '2026-12-01T10:00:00Z',
            'video_asset_id': video_asset_id,
        }
        data.update(extra)
        return data

    @staticmethod
    def processed_video_asset():
        """ Build an unassigned video asset whose file has already been probed and thumbnailed """
        with patch('events.media.ffmpeg', fake_ffmpeg(duration=90)):
            asset = VideoAssetFactory(event=None, video_file=SimpleUploadedFile('session.mp4', b'fake video content'))
            normalise_upload(asset.pk)
            asset.refresh_from_db()
            return asset

    @staticmethod
    def thumbnail_image():
        """ Build a valid image upload """
        buffer = BytesIO()
        Image.new('RGB', (4, 4)).save(buffer, format='PNG')
        return SimpleUploadedFile('cover.png', buffer.getvalue(), content_type='image/png')

    def test_anonymous_cannot_create_event(self):
        """ Test that unauthenticated requests are rejected """
        video_asset = VideoAssetFactory(event=None)

        response = APIClient().post(reverse('event-create'), self.payload(video_asset.id), format='json')

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert not Event.objects.filter(title='Intro to Django').exists()

    def test_non_staff_cannot_create_event(self, user_client):
        """ Test that regular users cannot create events """
        video_asset = VideoAssetFactory(event=None)

        response = user_client.post(reverse('event-create'), self.payload(video_asset.id), format='json')

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not Event.objects.filter(title='Intro to Django').exists()

    def test_create_event_with_relations(self, staff_client):
        """ Test creating an event with presenters, tags, playlists and a video """
        video_asset = VideoAssetFactory(event=None)
        presenter = UserFactory()
        tag = TagFactory()
        playlist = PlaylistFactory()

        response = staff_client.post(
            reverse('event-create'),
            self.payload(video_asset.id, presenter_ids=[presenter.id], tags=[tag.id], playlists=[playlist.id]),
            format='json',
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data['title'] == 'Intro to Django'
        assert response.data['status'] == Event.EventStatus.PUBLISHED
        event = Event.objects.get(pk=response.data['id'])
        video_asset.refresh_from_db()
        assert video_asset.event == event
        assert list(event.tags.all()) == [tag]
        assert list(event.playlists.all()) == [playlist]
        assert list(event.presenters.all()) == [presenter]

    @pytest.mark.parametrize('field, limit', [('title', 255), ('description', EVENT_DESCRIPTION_MAX_LENGTH)])
    def test_text_fields_have_a_maximum_length(self, staff_client, field, limit):
        """ One character over the limit is refused and nothing is created; exactly the limit is accepted """
        video_asset = VideoAssetFactory(event=None)

        refused = staff_client.post(
            reverse('event-create'), self.payload(video_asset.id, **{field: 'x' * (limit + 1)}), format='json'
        )

        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert field in refused.data
        assert not Event.objects.exists()

        accepted = staff_client.post(
            reverse('event-create'), self.payload(video_asset.id, **{field: 'x' * limit}), format='json'
        )

        assert accepted.status_code == status.HTTP_201_CREATED

    def test_response_queries_independent_of_presenters(self, staff_client, monkeypatch):
        """ Building the 201 body costs the same queries for 1 presenter as for 3, with the same shape """
        counts = []
        real_to_representation = EventCreateSerializer.to_representation

        def counting_to_representation(serializer, instance):
            with CaptureQueriesContext(connection) as captured:
                data = real_to_representation(serializer, instance)
            counts.append(len(captured))
            return data

        monkeypatch.setattr(EventCreateSerializer, 'to_representation', counting_to_representation)
        responses = []
        for presenter_count in (1, 3):
            presenters = UserFactory.create_batch(presenter_count)
            response = staff_client.post(
                reverse('event-create'),
                self.payload(VideoAssetFactory(event=None).id, presenter_ids=[user.id for user in presenters]),
                format='json',
            )
            assert response.status_code == status.HTTP_201_CREATED
            responses.append((response, presenters))

        assert len(counts) == 2
        assert counts[0] == counts[1]
        for response, presenters in responses:
            assert response.data['title'] == 'Intro to Django'
            assert response.data['status'] == Event.EventStatus.PUBLISHED
            assert set(response.data['publisher']) == {'id', 'first_name', 'last_name'}
            assert sorted(response.data['presenters'], key=lambda item: item['user_id']) == [
                {'user_id': user.id, 'first_name': user.first_name, 'last_name': user.last_name, 'email': user.email}
                for user in sorted(presenters, key=lambda user: user.id)
            ]

    def test_unknown_presenter_is_rejected_without_writes(self, staff_client):
        """ A nonexistent presenter must fail validation before anything is created """
        video_asset = VideoAssetFactory(event=None)

        response = staff_client.post(
            reverse('event-create'), self.payload(video_asset.id, presenter_ids=[999999]), format='json'
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert 'presenter_ids' in response.data
        assert not Event.objects.filter(title='Intro to Django').exists()
        assert not EventPresenter.objects.exists()
        video_asset.refresh_from_db()
        assert video_asset.event is None

    def test_unknown_video_asset_is_rejected(self, staff_client):
        """ An event must not be published without a video """
        response = staff_client.post(
            reverse('event-create'), self.payload(999999), format='json'
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert 'video_asset_id' in response.data
        assert not Event.objects.filter(title='Intro to Django').exists()

    def test_assigned_video_asset_is_not_reassigned(self, staff_client):
        """ A video that already belongs to an event must keep it """
        original_event = EventFactory()
        video_asset = VideoAssetFactory(event=original_event)

        response = staff_client.post(reverse('event-create'), self.payload(video_asset.id), format='json')

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert 'video_asset_id' in response.data
        assert not Event.objects.filter(title='Intro to Django').exists()
        video_asset.refresh_from_db()
        assert video_asset.event == original_event

    @pytest.mark.parametrize('asset_status', [VideoAsset.VideoStatus.PROCESSING, VideoAsset.VideoStatus.FAILED])
    def test_unprocessed_video_asset_is_rejected(self, staff_client, asset_status):
        """ An event must not be published with a video that is not ready to play """
        video_asset = VideoAssetFactory(event=None, status=asset_status)

        response = staff_client.post(reverse('event-create'), self.payload(video_asset.id), format='json')

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert 'video_asset_id' in response.data
        assert not Event.objects.filter(title='Intro to Django').exists()

    def test_assigned_asset_rejected_at_lock_time(self, staff_client):
        """ The locked re-check in create() stops a request that got past validation before another one won """
        original_event = EventFactory()
        video_asset = VideoAssetFactory(event=original_event)

        with patch.object(EventCreateSerializer, 'validate_video_asset_id', side_effect=lambda value: value):
            response = staff_client.post(reverse('event-create'), self.payload(video_asset.id), format='json')

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert 'video_asset_id' in response.data
        assert not Event.objects.filter(title='Intro to Django').exists()
        video_asset.refresh_from_db()
        assert video_asset.event == original_event

    @pytest.mark.usefixtures('media_storage')
    def test_attach_skips_media_processing(self, staff_client):
        """ Attaching a processed video must keep its duration and thumbnail and not run ffmpeg again """
        video_asset = self.processed_video_asset()
        generated_thumbnail = video_asset.thumbnail.name

        with patch('events.media.ffmpeg') as ffmpeg_module:
            response = staff_client.post(reverse('event-create'), self.payload(video_asset.id), format='json')

        assert response.status_code == status.HTTP_201_CREATED
        ffmpeg_module.probe.assert_not_called()
        video_asset.refresh_from_db()
        assert video_asset.event_id == response.data['id']
        assert video_asset.duration == 90
        assert video_asset.thumbnail.name == generated_thumbnail

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.usefixtures('media_storage')
    def test_uploaded_thumbnail_replaces_generated(self, staff_client):
        """ A thumbnail sent with the event is stored without reprocessing the video """
        video_asset = self.processed_video_asset()

        with patch('events.media.ffmpeg') as ffmpeg_module:
            response = staff_client.post(
                reverse('event-create'),
                self.payload(video_asset.id, thumbnail=self.thumbnail_image()),
                format='multipart',
            )

        assert response.status_code == status.HTTP_201_CREATED
        ffmpeg_module.probe.assert_not_called()
        video_asset.refresh_from_db()
        assert video_asset.event_id == response.data['id']
        assert video_asset.duration == 90
        assert re.fullmatch(r'[0-9a-f]{32}\.png', video_asset.thumbnail.name)
        assert video_asset.thumbnail.storage.exists(video_asset.thumbnail.name)

    def test_uploaded_thumbnail_waits_for_commit(
        self, staff_client, media_storage, django_capture_on_commit_callbacks
    ):
        """ The cover is only queued as an on_commit callback, so nothing is stored while the transaction is open """
        video_asset = self.processed_video_asset()
        generated_thumbnail = video_asset.thumbnail.name

        with django_capture_on_commit_callbacks() as callbacks:
            response = staff_client.post(
                reverse('event-create'),
                self.payload(video_asset.id, thumbnail=self.thumbnail_image()),
                format='multipart',
            )

        assert response.status_code == status.HTTP_201_CREATED
        video_asset.refresh_from_db()
        assert video_asset.event_id == response.data['id']
        assert video_asset.thumbnail.name == generated_thumbnail
        callbacks_by_function = [getattr(callback, "func", None) for callback in callbacks]
        assert callbacks_by_function.count(EventCreateSerializer.store_thumbnail) == 1
        assert not list((media_storage / 'thumbnail').glob('cover*'))

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.usefixtures('media_storage')
    def test_thumbnail_write_failure_keeps_event(self, staff_client, caplog):
        """ A storage error while writing the cover is logged and the event keeps the generated thumbnail """
        video_asset = self.processed_video_asset()
        generated_thumbnail = video_asset.thumbnail.name

        with patch.object(FileSystemStorage, '_save', side_effect=OSError('disk full')):
            with caplog.at_level('ERROR', logger='asp_api'):
                response = staff_client.post(
                    reverse('event-create'),
                    self.payload(video_asset.id, thumbnail=self.thumbnail_image()),
                    format='multipart',
                )

        assert response.status_code == status.HTTP_201_CREATED
        assert Event.objects.filter(pk=response.data['id']).exists()
        video_asset.refresh_from_db()
        assert video_asset.event_id == response.data['id']
        assert video_asset.thumbnail.name == generated_thumbnail
        assert f'event_thumbnail_store_failed asset={video_asset.pk}' in caplog.text

    def test_failure_after_event_creation_rolls_back(self, staff_client):
        """ A failure part way through must not leave a half-created event behind """
        video_asset = VideoAssetFactory(event=None)
        presenter = UserFactory()

        with patch('events.v1.serializers.change_asset', side_effect=RuntimeError('boom')):
            with pytest.raises(RuntimeError):
                staff_client.post(
                    reverse('event-create'),
                    self.payload(video_asset.id, presenter_ids=[presenter.id]),
                    format='json',
                )

        assert not Event.objects.filter(title='Intro to Django').exists()
        assert not EventPresenter.objects.exists()


@pytest.mark.django_db
class TestOpenAPISchema:
    """ Test cases for the generated OpenAPI contract """

    @pytest.fixture
    def schema(self):
        """ Returns the generated OpenAPI schema """
        response = APIClient().get(reverse('schema'), {'format': 'json'})
        assert response.status_code == status.HTTP_200_OK
        return response.json()

    @pytest.mark.parametrize('path', ['/api/v1/users/login', '/api/v1/users/login/email'])
    def test_login_documents_is_staff(self, schema, path):
        """ Test that both login responses document the is_staff flag """
        response_schema = schema['paths'][path]['post']['responses']['200']['content']['application/json']['schema']
        user_info = response_schema['properties']['user_info']

        assert user_info['properties']['is_staff']['type'] == 'boolean'

    def test_event_create_documents_full_event_response(self, schema):
        """ Test that the create endpoint documents the Event payload it actually returns """
        response_schema = schema['paths']['/api/v1/events/']['post']['responses']['201']['content']['application/json']
        assert response_schema['schema']['$ref'] == '#/components/schemas/Event'

    def test_stream_documents_its_error_responses(self, schema):
        """ The stream documents 404 and 416 as responses without a body, next to the binary 200 and 206 """
        responses = schema['paths']['/api/v1/events/videoasset/{event_slug}/stream/']['get']['responses']

        assert sorted(responses) == ['200', '206', '401', '404', '409', '416', '426']
        assert 'content' not in responses['404']
        assert 'content' not in responses['416']
        assert 'video/*' in responses['206']['content']

    def test_recommendations_document_paginated_events(self, schema):
        """ The recommendations endpoint documents the same paginated list as the events list """
        operation = schema['paths']['/api/v1/events/recommendations/{event_slug}/']['get']
        content = operation['responses']['200']['content']['application/json']['schema']

        assert content['$ref'] == '#/components/schemas/PaginatedEventList'
        assert {'page', 'page_size'} <= {parameter['name'] for parameter in operation['parameters']}

    def test_event_card_fields_have_their_real_types(self, schema):
        """ The duration is a nullable integer, not the string default of an untyped method field """
        properties = schema['components']['schemas']['Event']['properties']

        assert properties['video_duration']['type'] == 'integer'
        assert properties['video_duration']['nullable'] is True
        assert properties['video_file']['type'] == 'string'
        assert properties['thumbnail']['type'] == 'string'
