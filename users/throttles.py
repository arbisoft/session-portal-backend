from ipaddress import ip_address, ip_network

from rest_framework.throttling import SimpleRateThrottle

from django.conf import settings

from users.tokens import request_refresh


def client_ip(request):
    # Only trust the overwritten real IP from an explicitly configured proxy.
    """Trust the overwritten client address only from configured proxy peers."""
    peer = ip_address(request.META["REMOTE_ADDR"])
    if str(peer) in settings.TRUSTED_PROXY_IPS:
        try:
            return ip_address(request.headers.get("X-Real-IP", str(peer)))
        except ValueError:
            return peer
    return peer


class LoginThrottle(SimpleRateThrottle):
    """Apply an IP limit outside the staff VPN."""

    scope = "auth_login"

    def get_cache_key(self, request, view):
        address = client_ip(request)
        if self.scope in ("auth_login", "offline_logout") and any(
            address in ip_network(network) for network in settings.VPN_CIDRS
        ):
            return None
        return self.cache_format % {"scope": self.scope, "ident": address}


class ReviewThrottle(LoginThrottle):
    """Limit password attempts by IP in addition to prefix backoff."""

    scope = "reviewer_login"


class RevokeThrottle(LoginThrottle):
    """Bound unauthenticated offline revocation attempts."""

    scope = "offline_logout"


class RefreshThrottle(SimpleRateThrottle):
    """Authenticate the refresh before charging its family quota."""

    scope = "auth_refresh"

    def get_rate(self):
        return self.THROTTLE_RATES.get(self.scope)

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": request_refresh(request)["fam"]}


class PlaybackThrottle(SimpleRateThrottle):
    """Limit URL issuance by session or web principal."""

    scope = "playback"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": getattr(request, "family", request.user).pk}
