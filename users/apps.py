from django.apps import AppConfig


class UsersConfig(AppConfig):
    """ Configuration for the users app """
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'users'

    def ready(self):
        from django.db.models.signals import post_save

        from users.sessions import handle_deactivation

        post_save.connect(handle_deactivation, sender='auth.User', dispatch_uid='mobile_deactivation')
