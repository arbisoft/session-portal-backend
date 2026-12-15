import os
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

MIGRATION_MODULES = DisableMigrations()
SECRET_KEY = 'test_secret_key_not_for_production'
from cryptography.fernet import Fernet
MOBILE_REPLAY_KEY = Fernet.generate_key()
MEDIA_GRANT_KEYS = {'test': Fernet.generate_key().decode()}
