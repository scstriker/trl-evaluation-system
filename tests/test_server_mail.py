from unittest.mock import patch

import pytest
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.experts.services import update_expert
from apps.notifications.management.commands.run_notifications import send_pending
from apps.notifications.services import notify
from tests.test_experts import make_expert


def test_expert_email_retries_without_resending_success(admin_user, settings):
    settings.PUBLIC_ORIGIN = "https://trl.example.org"
    settings.REQUIRE_ACCOUNT_EMAIL = True
    expert = make_expert(admin_user, email="former@example.org")
    send_pending()
    assert mail.outbox[0].to == ["former@example.org"]
    assert "https://trl.example.org/password/reset/" in mail.outbox[0].body
    mail.outbox.clear()
    update_expert(expert.expert_profile, {"email": "current@example.org"}, admin_user)
    notice, = notify(expert, "review.assign", "新评审任务", link="/reviews/tasks/1/", email=True)
    with patch("apps.notifications.management.commands.run_notifications.send_mail", side_effect=TimeoutError):
        send_pending()
    notice.refresh_from_db()
    assert notice.email_pending
    call_command("run_notifications", once=True)
    send_pending()
    notice.refresh_from_db()
    assert not notice.email_pending
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["current@example.org"]
    assert "https://trl.example.org/reviews/tasks/1/" in mail.outbox[0].body


def test_server_blocks_demo_account_reset(db, settings):
    settings.ALLOW_SAMPLE_DATA = False
    with pytest.raises(CommandError, match="createsuperuser"):
        call_command("seed_sample", admin_only=True)
