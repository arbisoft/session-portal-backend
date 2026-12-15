from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from users.models import GoogleIdentity, GoogleLinkReview, User

pytestmark = pytest.mark.django_db
COMMAND = "reconcile_google_identities"


def web_login(user, sub="123"):
    """Exercise the unversioned token shape consumed by the web frontend."""
    info = {"id": sub, "email": user.email, "verified_email": True, "hd": "arbisoft.com"}
    with patch("users.v1.views.GoogleUserInfoService.get_user_info", return_value=info):
        return APIClient().post("/api/v1/users/login", {"auth_token": "valid"}, format="json")


def seed(tmp_path, user, sub="123"):
    """Import a verified historical record through the operator entry point."""
    path = tmp_path / "history.csv"
    path.write_text(f"user_id,email,sub,verified\n{user.pk},{user.email},{sub},true\n")
    call_command("seed_google_identities", str(path))


@pytest.mark.parametrize("seeded", [True, False])
def test_existing_staff_login(tmp_path, seeded):
    """Old join dates and staff status do not block first sign-in or verified seeding."""
    user = User.objects.create_user(
        username="staff@arbisoft.com_123", email="staff@arbisoft.com", is_staff=True,
        date_joined=timezone.now() - timedelta(days=200),
    )
    if seeded:
        seed(tmp_path, user)
        assert GoogleIdentity.objects.get().user == user
    with CaptureQueriesContext(connection) as queries:
        response = web_login(user)
    assert not any('username"::text LIKE' in query["sql"] for query in queries)
    assert response.status_code == 200 and response.data["user_info"]["is_staff"]
    assert int(RefreshToken(response.data["refresh"])["user_id"]) == user.pk
    user.refresh_from_db()
    assert user.last_login and user.google_identity.sub == "123"
    denied = web_login(user, "456")
    assert denied.status_code == 409 and denied.json() == ["Google Authentication failed"]


def test_staff_release_and_gate(tmp_path):
    """A conflicting legacy suffix requires operator evidence and an atomic audit trail."""
    user = User.objects.create_user(username="staff@arbisoft.com_999", email="staff@arbisoft.com", is_staff=True)
    RefreshToken.for_user(user)
    seed(tmp_path, user)
    review = GoogleLinkReview.objects.get()
    output = StringIO()
    call_command(COMMAND, stdout=output)
    assert f"user={user.pk} legacy_mismatch" in output.getvalue()
    with pytest.raises(CommandError, match="Active users"):
        call_command(COMMAND, "--check")
    with pytest.raises(CommandError, match="operator"):
        call_command(COMMAND, release=review.pk)
    assert not GoogleIdentity.objects.exists()
    call_command(COMMAND, release=review.pk, operator="ops", reason="Verified provider history")
    review.refresh_from_db()
    assert review.operator == "ops" and review.reason == "Verified provider history" and review.released_at
    assert user.google_identity.sub == "123" and user.last_login is None
    call_command(COMMAND, "--check")
    assert web_login(user).status_code == 200


def test_dormant_seed_does_not_block_web_or_allow_subject_transfer(tmp_path):
    """A live provider sign-in can supersede stale evidence without letting an operator rebind it."""
    user = User.objects.create_user(
        username="legacy", email="staff@arbisoft.com", last_login=timezone.now() - timedelta(days=91)
    )
    seed(tmp_path, user)
    review = GoogleLinkReview.objects.get(cause="dormant")
    assert web_login(user, "456").status_code == 200
    with pytest.raises(CommandError, match="identity_conflict"):
        call_command(COMMAND, release=review.pk, operator="ops", reason="Old import")
    assert GoogleIdentity.objects.get().sub == "456"


def test_cutover_ignores_activity_without_google_evidence():
    """Neither a successful password login nor a token alone establishes Google history."""
    user = User.objects.create_user(username="staff", email="staff@arbisoft.com", password="local-password")
    response = APIClient().post(
        "/api/v1/users/login/email", {"email": user.email, "password": "local-password"}, format="json"
    )
    assert response.status_code == 200 and response.data["refresh"]
    user.refresh_from_db()
    assert user.last_login
    RefreshToken.for_user(User.objects.create_user(username="unclassified"))
    call_command(COMMAND, "--check")

    GoogleLinkReview.objects.create(user=user, email=user.email, sub="123", cause="unverified")
    with pytest.raises(CommandError, match=rf"\[{user.pk}\]"):
        call_command(COMMAND, "--check")


@pytest.mark.parametrize("username", ["older@arbisoft.com_123", "google_" + "a" * 32])
def test_cutover_requires_binding_for_google_username(username):
    """Generated usernames survive address changes and predate some login timestamps."""
    user = User.objects.create_user(username=username, email="current@arbisoft.com", password="local-password")
    RefreshToken.for_user(user)
    with pytest.raises(CommandError, match=rf"\[{user.pk}\]"):
        call_command(COMMAND, "--check")
