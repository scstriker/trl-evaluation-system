from django.db.models import Count, Exists, OuterRef, Q

from apps.accounts.permissions import ISSUER_NAME, display_name, is_admin, is_expert, role_label

SYSTEM_NAME = "技术就绪度与制造成熟度评价系统"


def current_role(request):
    user = getattr(request, "user", None)
    context = {
        "system_name": SYSTEM_NAME,
        "issuer_name": ISSUER_NAME,
        "current_role_label": role_label(user),
        "current_is_admin": is_admin(user),
        "current_is_expert": is_expert(user),
        "current_display_name": display_name(user) if user and user.is_authenticated else "",
        "pending_users": 0,
        "pending_reviews": {},
        "pending_report_requests": 0,
        "mrl_enabled": False,
        "unread_notifications": 0,
    }
    if user and user.is_authenticated:
        from apps.evaluations.services import mrl_enabled
        from apps.notifications.services import unread_count

        context["mrl_enabled"] = mrl_enabled()
        context["unread_notifications"] = unread_count(user)
    if is_expert(user):
        from apps.reviews.models import ExpertAssignment

        context["expert_open_tasks"] = ExpertAssignment.objects.filter(
            expert=user,
            status__in=ExpertAssignment.PENDING_STATUSES,
            round__assessment__project__deleted_at__isnull=True,
        ).count()
    if is_admin(user):
        from apps.accounts.models import EnterpriseProfile
        from apps.evaluations.models import Assessment, LevelReview, TargetChangeRequest
        from apps.reports.models import ReportRequest

        context["pending_users"] = EnterpriseProfile.objects.filter(status=EnterpriseProfile.STATUS_PENDING).count()
        # 待办 = 有已提交级别的评价 + 有待审核目标调整申请的评价（按评价计数，不重复；回收站中的项目不计）
        submitted = LevelReview.objects.filter(assessment_id=OuterRef("pk"), status=LevelReview.STATUS_SUBMITTED)
        changes = TargetChangeRequest.objects.filter(assessment_id=OuterRef("pk"), status=TargetChangeRequest.STATUS_PENDING)
        pending = Assessment.objects.filter(Exists(submitted) | Exists(changes), project__deleted_at__isnull=True)
        context["pending_reviews"] = dict(
            pending.order_by().values("system").annotate(total=Count("pk")).values_list("system", "total")
        )
        context["pending_report_requests"] = ReportRequest.objects.filter(
            status=ReportRequest.STATUS_PENDING, project__deleted_at__isnull=True
        ).count()
        context["review_todo"] = _review_todo()
    return context


def _review_todo():
    """专家评审待办：待分配专家、待终审的轮次，以及有专家逾期的轮次（按轮次计数）。"""
    from django.utils import timezone

    from apps.reviews.models import ExpertAssignment, ReviewRound

    overdue = ExpertAssignment.objects.filter(
        round_id=OuterRef("pk"), status__in=ExpertAssignment.PENDING_STATUSES, due_at__lt=timezone.now()
    )
    return ReviewRound.objects.filter(
        Q(status__in=[ReviewRound.STATUS_ASSIGNING, ReviewRound.STATUS_RULING]) | Exists(overdue),
        assessment__project__deleted_at__isnull=True,
    ).count()
