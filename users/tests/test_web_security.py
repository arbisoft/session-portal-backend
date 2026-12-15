"""Exercise the deployed HTTPS settings without changing the test database or broker."""

from runpy import run_path

import pytest
from rest_framework.test import APIClient

from django.test import Client

from arbisoft_sessions_portal.settings import base
from users.factories import UserFactory


@pytest.fixture
def https_settings(settings, monkeypatch):
    """Load the deployment switches with the same host input as the Ansible settings."""
    monkeypatch.setenv("DJANGO_DEBUG", "false")
    monkeypatch.setenv("DJANGO_ALLOWED_HOSTS", "testserver")
    deployed = run_path(base.__file__)
    for name in ("SECURE_HSTS_SECONDS", "SECURE_PROXY_SSL_HEADER", "SESSION_COOKIE_SECURE", "CSRF_COOKIE_SECURE"):
        setattr(settings, name, deployed[name])


@pytest.mark.django_db
@pytest.mark.usefixtures("https_settings")
def test_admin_login_behind_https_proxy():
    """Check secure cookies and a same-origin CSRF POST over the proxy's HTTP hop."""
    staff = UserFactory(is_staff=True)
    staff.set_password("admin-test-password")
    staff.save()
    client = Client(enforce_csrf_checks=True, HTTP_X_FORWARDED_PROTO="https", HTTP_HOST="testserver")
    form = client.get("/admin/login/")
    assert form["Strict-Transport-Security"] == "max-age=300"
    assert form.cookies["csrftoken"]["secure"]
    response = client.post(
        "/admin/login/",
        {
            "username": staff.username,
            "password": "admin-test-password",
            "csrfmiddlewaretoken": form.cookies["csrftoken"].value,
        },
        HTTP_ORIGIN="https://testserver",
    )
    assert response.status_code == 302 and response.cookies["sessionid"]["secure"]
    assert client.get("/admin/").status_code == 200


@pytest.mark.django_db
@pytest.mark.usefixtures("https_settings")
@pytest.mark.parametrize("cookies", [("access",), ("__Host-access",), ("access", "__Host-access")])
def test_web_jwt_remains_owned_by_frontend(cookies):
    """Login supplies the JWT in JSON and the BFF's bearer token authenticates without cookie writes."""
    staff = UserFactory(email="user@arbisoft.com")
    staff.set_password("web-test-password")
    staff.save()
    client = APIClient()
    for name in cookies:
        client.cookies[name] = "old"
    response = client.post(
        "/api/v1/users/login/email",
        {"email": staff.email, "password": "web-test-password"},
        format="json",
        secure=True,
    )
    assert response.status_code == 200 and not response.cookies
    client.credentials(HTTP_AUTHORIZATION=f'Bearer {response.data["access"]}')
    profile = client.get("/api/v1/users/me/", secure=True)
    assert profile.status_code == 200 and not profile.cookies


def test_http_development_and_test_defaults(settings, monkeypatch):
    """Running tests or developing locally must not require HTTPS."""
    assert not settings.SECURE_HSTS_SECONDS and not settings.SESSION_COOKIE_SECURE and not settings.CSRF_COOKIE_SECURE
    monkeypatch.setenv("DJANGO_DEBUG", "true")
    monkeypatch.delenv("DJANGO_ALLOWED_HOSTS", raising=False)
    local = run_path(base.__file__)
    assert not any(local.get(name) for name in ("SECURE_HSTS_SECONDS", "SESSION_COOKIE_SECURE", "CSRF_COOKIE_SECURE"))


def test_explicit_origin_for_push(monkeypatch):
    """Require a pinned staff origin before starting the delivery worker."""
    monkeypatch.setattr("dotenv.load_dotenv", lambda: None)
    monkeypatch.setenv("REVIEW_ENVIRONMENT", "0")
    monkeypatch.delenv("ORIGIN_ID", raising=False)
    monkeypatch.setenv("PUSH_DELIVERY_ENABLED", "0")
    assert run_path(base.__file__)["ORIGIN_ID"] == "staff-staging"
    monkeypatch.setenv("PUSH_DELIVERY_ENABLED", "1")
    with pytest.raises(ValueError, match="ORIGIN_ID"):
        run_path(base.__file__)
    monkeypatch.setenv("ORIGIN_ID", "staff-prod")
    assert run_path(base.__file__)["ORIGIN_ID"] == "staff-prod"
