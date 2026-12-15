from django.apps import AppConfig
from django.conf import settings
from django.db.models.signals import post_save


class UsersConfig(AppConfig):
    """ Configuration for the users app """
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'users'

    def ready(self):
        from users.sessions import handle_deactivation  # pylint: disable=import-outside-toplevel

        post_save.connect(handle_deactivation, sender=settings.AUTH_USER_MODEL, dispatch_uid='mobile_deactivation')
