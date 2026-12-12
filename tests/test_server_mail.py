from unittest.mock import patch

import pytest
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.loader import MigrationLoader

from apps.experts.services import update_expert
from apps.notifications.management.commands.run_notifications import send_pending
from apps.notifications.services import notify
from tests.test_experts import make_expert


def test_legacy_expert_migration_enables_notices_and_password_reset(client, admin_user):
    expert = make_expert(admin_user, email="legacy@example.org")
    existing = make_expert(admin_user, email="profile@example.org")
    expert.email = ""
    expert.save(update_fields=["email"])
    existing.email = "login@example.org"
    existing.save(update_fields=["email"])
    notify(expert, "review.assign", "新评审任务", email=True)

    loader = MigrationLoader(connection)
    state = loader.project_state(("experts", "0001_initial"))
    migration = loader.get_migration("experts", "0002_backfill_expert_emails")
    migration.apply(state, connection.schema_editor())

    expert.refresh_from_db()
    existing.refresh_from_db()
    assert expert.email == "legacy@example.org"
    assert existing.email == "login@example.org"
    send_pending()
    assert mail.outbox[0].to == ["legacy@example.org"]
    assert client.post("/password/reset/", {"email": expert.email}).url == "/password/sent/"
    assert len(mail.outbox) == 2
    assert mail.outbox[1].to == ["legacy@example.org"]


def test_pending_notice_waits_for_expert_email(admin_user):
    expert = make_expert(admin_user)
    notice, = notify(expert, "review.assign", "新评审任务", email=True)
    send_pending()
    notice.refresh_from_db()
    assert notice.email_pending
    assert not mail.outbox

    update_expert(expert.expert_profile, {"email": "added@example.org"}, admin_user)
    send_pending()
    send_pending()
    notice.refresh_from_db()
    assert not notice.email_pending
    assert [message.to for message in mail.outbox] == [["added@example.org"]]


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
