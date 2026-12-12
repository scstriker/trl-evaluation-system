import logging
from time import monotonic, sleep

from django.conf import settings
from django.core.mail import send_mail
from django.core.management.base import BaseCommand
from django.db import close_old_connections, transaction

from apps.notifications.models import Notification
from apps.reviews.deadlines import check_deadlines

logger = logging.getLogger(__name__)


def pending_mail():
    # 缺少邮箱的通知保持待发，补录后再投递。
    return Notification.objects.filter(email_pending=True).exclude(recipient__email="")


@transaction.atomic
def deliver(notification_id):
    notice = (
        pending_mail().select_for_update(skip_locked=True, of=("self",))
        .select_related("recipient")
        .filter(pk=notification_id)
        .first()
    )
    if not notice:
        return
    recipient = notice.recipient
    if recipient.is_active:
        url = settings.PUBLIC_ORIGIN + (notice.link or "/inbox/")
        subject = " ".join(notice.title.splitlines())
        sent = send_mail(subject, f"{notice.body}\n\n{url}", settings.DEFAULT_FROM_EMAIL, [recipient.email])
        if not sent:
            raise OSError("邮件服务器未接受通知")
    notice.email_pending = False
    notice.save(update_fields=["email_pending"])


def send_pending():
    pending = pending_mail().order_by("pk").values_list("pk", flat=True)
    for notification_id in pending.iterator(chunk_size=50):
        try:
            deliver(notification_id)
        except OSError as error:
            logger.error("邮件 %s 投递失败，下一轮重试（%s）", notification_id, type(error).__name__)


class Command(BaseCommand):
    help = "后台发送评价通知，定时检查评审和整改期限"

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="只检查及投递一次")

    def handle(self, *args, **options):
        next_check = 0
        while True:
            if monotonic() >= next_check:
                check_deadlines()
                next_check = monotonic() + settings.DEADLINE_CHECK_INTERVAL
            send_pending()
            if options["once"]:
                return
            sleep(30)
            close_old_connections()
