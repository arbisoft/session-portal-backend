from ipaddress import ip_address, ip_network

from rest_framework.throttling import SimpleRateThrottle

from django.conf import settings

from users.tokens import read_refresh


def client_ip(request):
    # Only trust the overwritten real IP from an explicitly configured proxy.
    peer = ip_address(request.META["REMOTE_ADDR"])
    if str(peer) in settings.TRUSTED_PROXY_IPS:
        return ip_address(request.headers.get("X-Real-IP", str(peer)))
    return peer


class LoginThrottle(SimpleRateThrottle):
    scope = "auth_login"

    def get_cache_key(self, request, view):
        address = client_ip(request)
        if self.scope == "auth_login" and any(address in ip_network(network) for network in settings.VPN_CIDRS):
            return None
        return self.cache_format % dict(scope=self.scope, ident=address)


class ReviewThrottle(LoginThrottle):
    scope = "reviewer_login"


class RevokeThrottle(LoginThrottle):
    scope = "offline_logout"


class RefreshThrottle(SimpleRateThrottle):
    scope = "auth_refresh"

    def get_cache_key(self, request, view):
        raw = request.data.get("refresh") if isinstance(request.data, dict) else None
        request.refresh = read_refresh(raw)
        return self.cache_format % dict(scope=self.scope, ident=request.refresh["fam"])


class PlaybackThrottle(SimpleRateThrottle):
    scope = "playback"

    def get_cache_key(self, request, view):
        return self.cache_format % dict(scope=self.scope, ident=getattr(request, "family", request.user).pk)
