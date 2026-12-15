import shutil

import pytest
from rest_framework.test import APIClient

from django.core.cache import cache
from django.core.files.storage import FileSystemStorage
from django.db import connection
from django.urls import reverse

from events.factories import EventFactory, UserFactory, VideoAssetFactory
from events.models import UploadSession, VideoAsset
from events.services.eligibility import change_asset
from events.tests.test_video_stream import attach_file
from users.tests.test_mobile import LOGIN, attempt, post, proof


@pytest.fixture(autouse=True)
def stub_video_conversion(monkeypatch):
    """
    Finalization converts uploads with ffmpeg, but the upload tests send placeholder bytes. They get the file moved
    into place unchanged; test_transcoding.py exercises the real conversion.
    """
    def move_into_place(source, destination):
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)

    monkeypatch.setattr('events.v1.uploads.make_web_playable', move_into_place)


@pytest.fixture(scope='session', autouse=True)
def setup_test_database(django_db_setup, django_db_blocker):  # pylint: disable=unused-argument
    """Ensure test database has trigram extension"""
    with django_db_blocker.unblock():
        with connection.cursor() as cursor:
            cursor.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")


@pytest.fixture
def staff_client():
    """ Returns an APIClient authenticated as a staff user """
    client = APIClient()
    client.force_authenticate(user=UserFactory(is_staff=True))
    return client


@pytest.fixture
def user_client():
    """ Returns an APIClient authenticated as a regular user """
    client = APIClient()
    client.force_authenticate(user=UserFactory(is_staff=False))
    return client


@pytest.fixture
def media_storage(tmp_path, monkeypatch):
    """ Redirect video and thumbnail uploads to a temporary directory """
    for field_name in ('video_file', 'thumbnail'):
        field = VideoAsset._meta.get_field(field_name)  # pylint: disable=protected-access
        monkeypatch.setattr(field, 'storage', FileSystemStorage(location=tmp_path / field_name))
    return tmp_path


@pytest.fixture(autouse=True)
def clear_throttle_cache():
    """ Throttle counters live in the process-wide cache, so reset them between tests """
    cache.clear()


@pytest.fixture
def upload_root(tmp_path, settings):
    """ Redirect resumable upload partial files to a temporary directory and drop the free-space reserve """
    settings.RESUMABLE_UPLOAD_ROOT = tmp_path / 'uploads'
    settings.RESUMABLE_UPLOAD_MIN_FREE_BYTES = 0
    return settings.RESUMABLE_UPLOAD_ROOT


@pytest.fixture
def other_staff_client():
    """ A second staff user, used to prove resources are private to their owner """
    client = APIClient()
    client.force_authenticate(user=UserFactory(is_staff=True))
    return client


@pytest.fixture
def session_for(request):
    """ Factory returning the UploadSession created through the API for a payload of ``data`` """
    client = request.getfixturevalue('staff_client')
    request.getfixturevalue('upload_root')

    def create(data, **overrides):
        payload = {'filename': 'talk.mp4', 'file_size': len(data), **overrides}
        response = client.post(reverse('video-asset-create'), payload, format='json')
        assert response.status_code == 201, response.data
        return UploadSession.objects.get(pk=response.data['id'])
    return create


@pytest.fixture
def mock_mp4_layout(monkeypatch):
    """These tests use synthetic bytes and mocked probes."""
    monkeypatch.setattr('events.media.fast_start', lambda path: True)
    monkeypatch.setattr('events.media.readable', lambda path: True)


@pytest.fixture
def catalog(request, monkeypatch):
    """Sign in a mobile user and publish one certified event."""
    request.getfixturevalue("media_storage")
    monkeypatch.setattr("users.v1.mobile.verify_google_proof", proof)
    pair = post(LOGIN, attempt()).data
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Bearer " + pair["access"], HTTP_X_DEVICE_ID=pair["device"]["device_id"])
    asset = attach_file(VideoAssetFactory(event=EventFactory(title="Talk")))
    return client, change_asset(asset.pk, playable_on_mobile=True)
