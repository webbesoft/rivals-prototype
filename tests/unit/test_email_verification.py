import pytest
from django.contrib.auth.tokens import default_token_generator
from django.core import mail

from accounts.models import User
from django.test import Client, override_settings
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from tests.mail import html_body

@pytest.mark.django_db
@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    SITE_URL="http://testserver",
)
def test_signup_sends_verification_email(monkeypatch):
    # Patch external services used during signup
    class DummyFPL:
        def fetch_team_basic_info(self, fpl_id):
            return {
                "id": int(fpl_id),
                "name": "Dummy Team",
                "player_first_name": "First",
                "player_last_name": "Last",
            }

    class DummyInit:
        def __init__(self, user):
            pass

        def save_user_info(self, basic_info=None):
            return None

    monkeypatch.setattr("accounts.forms.FplApiService", lambda: DummyFPL())
    monkeypatch.setattr(
        "accounts.tasks.InitUserService",
        lambda user: DummyInit(user),
    )

    client = Client()
    response = client.post(
        reverse("accounts:signup"),
        {
            "fpl_id": 12345,
            "email": "verifyme@example.com",
            "password1": "strongpass123",
            "password2": "strongpass123",
        },
    )

    assert response.status_code == 302
    assert User.objects.filter(email="verifyme@example.com").exists()

    # One verification email should have been sent
    assert len(mail.outbox) == 1
    sent = mail.outbox[0]
    assert "Verify your email" in sent.subject
    assert "/accounts/verify-email/" in sent.body
    link = next(line for line in sent.body.splitlines() if line.startswith("http"))
    assert f'href="{link}"' in html_body(sent)
    assert "<style>" not in sent.body and "mso-table" not in sent.body


@pytest.mark.django_db
def test_verify_email_activates_user(client):
    user = User.objects.create_user(
        email="activate@example.com",
        username="activate@example.com",
        password="pass12345",
    )
    assert user.is_verified is False

    token = default_token_generator.make_token(user)
    uid = urlsafe_base64_encode(force_bytes(user.pk))

    res = client.get(reverse("accounts:verify_email", args=[uid, token]))
    assert res.status_code == 302

    user.refresh_from_db()
    assert user.is_verified is True


@pytest.mark.django_db
def test_login_blocked_before_verification(client):
    user = User.objects.create_user(
        email="blocked@example.com",
        username="blocked@example.com",
        password="blockme123",
    )
    assert user.is_verified is False

    res = client.post(
        reverse("accounts:login"),
        {"username": "blocked@example.com", "password": "blockme123"},
        follow=True,
    )

    # Should redirect to verification pending page with message
    assert res.status_code == 200
    assert b"not verified" in res.content.lower()


@pytest.mark.django_db
def test_resend_delivers_a_working_link_and_stops_after_verification(
    client, settings, mailoutbox
):
    from urllib.parse import urlsplit
    from accounts.tasks import send_verification_email_task

    settings.PASSWORDLESS_AUTH_ENABLED = False
    settings.BACKGROUND_TASK_RUN_ASYNC = False
    settings.SITE_URL = "https://example.test/"
    user = User.objects.create_user(email="resend@example.test", username="resend")
    session = client.session
    session["pending_verification_email"] = user.email
    session.save()
    resend = reverse("accounts:resend_verification")
    assert client.post(resend).url == reverse("accounts:verification_pending")
    (message,) = mailoutbox
    assert message.to == [user.email]
    link = next(
        line for line in message.body.splitlines() if line.startswith("https://")
    )
    assert urlsplit(link).netloc == "example.test" and link in html_body(message)
    assert client.get(urlsplit(link).path).url == reverse("accounts:login")
    user.refresh_from_db()
    assert user.is_verified
    send_verification_email_task.now(user.pk)
    assert len(mailoutbox) == 1


@pytest.mark.django_db
def test_delivery_failure_signals_retry_but_a_deleted_recipient_is_finished(
    monkeypatch, mailoutbox
):
    from accounts.tasks import send_verification_email_task

    user = User.objects.create_user(email="retry@example.test", username="retry")
    uid = user.pk

    def unavailable(*args, **kwargs):
        raise OSError("mail unavailable")

    monkeypatch.setattr("accounts.emails.EmailMultiAlternatives.send", unavailable)
    with pytest.raises(Exception, match="Email sending failed"):
        send_verification_email_task.now(uid)
    user.delete()
    send_verification_email_task.now(uid)
    assert not mailoutbox


@pytest.mark.django_db
@pytest.mark.parametrize(
    "state,landing",
    [
        ("missing-session", "login"),
        ("deleted", "signup"),
        ("verified", "login"),
        ("pending", "verification_pending"),
    ],
)
def test_resend_queues_only_for_an_existing_unverified_account(
    client, settings, mailoutbox, state, landing
):
    from background_task.models import Task

    settings.PASSWORDLESS_AUTH_ENABLED = False
    settings.BACKGROUND_TASK_RUN_ASYNC = True
    email = f"{state}@example.test"
    if state in {"verified", "pending"}:
        User.objects.create_user(
            username=state, email=email, is_verified=state == "verified"
        )
    if state != "missing-session":
        session = client.session
        session["pending_verification_email"] = email
        session.save()
    else:
        assert client.get(reverse("accounts:verification_pending")).url == reverse(
            "accounts:login"
        )
    url = reverse("accounts:resend_verification")
    assert client.get(url).url == reverse("accounts:verification_pending")
    response = client.post(url)
    assert response.url == reverse(f"accounts:{landing}")
    queued = Task.objects.filter(
        task_name="accounts.tasks.send_verification_email_task"
    )
    assert queued.count() == int(state == "pending")
    assert not mailoutbox


@pytest.mark.django_db
def test_passwordless_accounts_with_legacy_verification_links_return_to_sign_in(
    client, settings
):
    settings.PASSWORDLESS_AUTH_ENABLED = False
    url = reverse("accounts:verify_email", args=["invalid", "expired"])
    assert client.get(url).url == reverse("accounts:signup")
    settings.PASSWORDLESS_AUTH_ENABLED = True
    assert client.get(url).url == reverse("accounts:login")
    assert client.get(reverse("accounts:verification_pending")).url == reverse(
        "accounts:login"
    )
    assert client.post(reverse("accounts:resend_verification")).url == reverse(
        "accounts:login"
    )


@pytest.mark.django_db
def test_authenticated_users_can_leave_the_session_from_the_legacy_flow(
    client, settings
):
    settings.PASSWORDLESS_AUTH_ENABLED = False
    user = User.objects.create_user(
        username="session", email="session@example.test", is_verified=True
    )
    client.force_login(user)
    for name in ("signup", "login"):
        assert client.get(reverse(f"accounts:{name}")).url == reverse(
            "rivals:dashboard"
        )
    assert client.post(reverse("accounts:logout")).url == reverse("core:index")
    assert "_auth_user_id" not in client.session
