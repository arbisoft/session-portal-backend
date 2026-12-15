import logging
from ipaddress import ip_network

from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.utils import timezone

from users.errors import MobileError
from users.models import User
from users.sessions import digest
from users.throttles import client_ip
from users.tokens import reviewer_deadline


def prefix_key(request, email):
    """Limit failed attempts to one reviewer and client network prefix."""
    address = client_ip(request)
    network = ip_network((address, 24 if address.version == 4 else 64), strict=False)
    return "review:" + digest(email.lower() + str(network))


def check_backoff(key):
    """Report the remaining prefix lock duration to the caller."""
    until = cache.get(key + ":until")
    if until and until > timezone.now().timestamp():
        raise MobileError("reviewer_locked", 429, retry_after=int(until - timezone.now().timestamp()) + 1)


def failures(key):
    """Count failures atomically with a one-day retention window."""
    if cache.add(key, 1, 86400):
        return 1
    return cache.incr(key)


def authenticate_reviewer(request, email, password):
    """Validate a nonprivileged, unexpired reviewer and record failed attempts."""
    key = prefix_key(request, email)
    check_backoff(key)
    users = list(User.objects.filter(email__iexact=email)[:2])
    user = users[0] if len(users) == 1 else None
    if user is None:
        make_password(password)
    elif user.check_password(password):
        end = reviewer_deadline(user)
        if end and end > timezone.now():
            cache.delete_many([key, key + ":until"])
            return user
    if failures("review:account:" + digest(email.lower())) == 10:
        logging.getLogger("asp_api").error("Reviewer account authentication failure spike")
    count = failures(key)
    if count >= 5:
        seconds = 3600 if count >= 10 else 900
        cache.set(key + ":until", timezone.now().timestamp() + seconds, seconds)
        raise MobileError("reviewer_locked", 429, retry_after=seconds)
    raise MobileError("reviewer_only", 403)
