import os

from cryptography.fernet import Fernet

from .base import *

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.environ.get('DB_NAME', 'testdb'),
        'USER': os.environ.get('DB_USER', 'testuser'),
        'PASSWORD': os.environ.get('DB_PASSWORD', 'testpassword'),
        'HOST': os.environ.get('DB_HOST', 'localhost'),
        'PORT': os.environ.get('DB_PORT', '5432'),
    }
}


DEBUG = False
SECURE_PROXY_SSL_HEADER = None
SECURE_HSTS_SECONDS = 0
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False

SENTRY_DSN = None

AUTH_PASSWORD_VALIDATORS = []

CELERY_BROKER_URL = 'memory://'
# send_task() subscribes to the result backend, so a Redis one needs a reachable server (CI has none).
CELERY_RESULT_BACKEND = 'cache+memory://'

CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}


class DisableMigrations:
    def __contains__(self, item):
        return True

    def __getitem__(self, item):
        return None


if os.environ.get("TEST_USE_MIGRATIONS") != "1":
    MIGRATION_MODULES = DisableMigrations()

SECRET_KEY = 'test_secret_key_not_for_production'
MOBILE_REPLAY_KEY = Fernet.generate_key()
MEDIA_GRANT_KEYS = {'test': Fernet.generate_key().decode()}
