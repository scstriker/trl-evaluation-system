"""按全部可见评价排序、计数，仅加载当前页的办理信息。"""

from collections import defaultdict

from django.core.paginator import Paginator
from django.db.models import Case, Count, Exists, F, OuterRef, Q, Subquery, Value, When

from apps.evaluations import services
from apps.evaluations.models import Assessment, CheckItem, LevelReview, TargetChangeRequest
from apps.reviews.models import ExpertAssignment, ReviewRound, RoundItem
from apps.reviews.services import round_step_from_state


def _classified(projects, system, admin):
    reviews = LevelReview.objects.filter(assessment_id=OuterRef("pk"))
    passed = (
        reviews.filter(status=LevelReview.STATUS_PASSED, level__lte=OuterRef("target_level"))
        .order_by().values("assessment_id").annotate(total=Count("pk")).values("total")
    )
    cases = []
    if admin:
        pending = TargetChangeRequest.objects.filter(assessment_id=OuterRef("pk"), status=TargetChangeRequest.STATUS_PENDING)
        cases.append(When(Exists(pending), then=Value("submitted")))
    return (
        Assessment.objects.filter(project__in=projects, system=system)
        .alias(passed_count=Subquery(passed))
        .annotate(bucket=Case(
            *cases,
            When(status=Assessment.STATUS_REPORTED, then=Value("reported")),
            When(passed_count=F("target_level"), then=Value("ready")),
            When(Exists(reviews.filter(status=LevelReview.STATUS_SUBMITTED)), then=Value("submitted")),
            When(Exists(reviews.filter(status=LevelReview.STATUS_RETURNED)), then=Value("returned")),
            default=Value("draft"),
        ))
    )


def _page_rows(assessments, admin):
    ids = [assessment.pk for assessment in assessments]
    counts = defaultdict(dict)
    items = CheckItem.objects.filter(assessment_id__in=ids, level__lte=F("assessment__target_level"))
    for row in services.level_totals(items):
        counts[row["assessment_id"]][row["level"]] = row
    reviews = defaultdict(dict)
    for review in LevelReview.objects.filter(assessment_id__in=ids).only("assessment_id", "level", "status").order_by():
        reviews[review.assessment_id][review.level] = review
    targets = {
        change.assessment_id: change
        for change in TargetChangeRequest.objects.filter(assessment_id__in=ids, status=TargetChangeRequest.STATUS_PENDING)
    }
    rounds = {
        current.assessment_id: current
        for current in ReviewRound.objects.filter(assessment_id__in=ids, status__in=ReviewRound.OPEN_STATUSES)
        .annotate(failures=Count("items", filter=Q(items__final_result=RoundItem.RESULT_FAIL))).order_by()
    }
    assignments = defaultdict(list)
    if admin and rounds:
        active = ExpertAssignment.objects.filter(
            round_id__in=[current.pk for current in rounds.values()], status__in=ExpertAssignment.ACTIVE_STATUSES
        )
        for assignment in active.only("round_id", "status", "due_at").order_by():
            assignments[assignment.round_id].append(assignment)

    rows = []
    for assessment in assessments:
        current = rounds.get(assessment.pk)
        step = None
        if current:
            step = round_step_from_state(current, admin, assignments[current.pk], current.failures)
        pending = targets.get(assessment.pk)
        levels = reviews[assessment.pk]
        totals = counts[assessment.pk]
        text, tone = services.next_step_from_state(assessment, admin, pending, step, levels, totals)
        rows.append({
            "project": assessment.project,
            "assessment": assessment,
            "stats": services.get_scope_stats(assessment, totals),
            "achieved": services.get_achieved_level(assessment, levels),
            "bucket": assessment.bucket,
            "step_text": text,
            "step_tone": tone,
            "pending_target": pending,
            "round": current if admin and not pending else None,
            "can_rectify": not admin and bool(services.get_returned_levels(assessment, levels)),
        })
    return rows


def listing_context(projects, system, admin, params):
    assessments = _classified(projects, system, admin)
    counters = dict.fromkeys(("submitted", "returned", "draft", "ready", "reported"), 0)
    counters.update(assessments.order_by().values("bucket").annotate(total=Count("pk")).values_list("bucket", "total"))
    status = params.get("status", "")
    if status in counters:
        assessments = assessments.filter(bucket=status)
    else:
        status = ""
    counters["total"] = sum(counters.values())
    priority = Case(
        When(bucket="submitted" if admin else "returned", then=0),
        When(bucket="reported", then=2),
        default=1,
    )
    ordered = assessments.select_related("project").defer(
        "summary_text", "project__overview_text", "project__remark"
    ).order_by(priority, "-project__updated_at", "-project__created_at", "pk")
    page = Paginator(ordered, 20).get_page(params.get("page"))
    without = None
    if not admin:
        remaining = projects.exclude(assessments__system=system).order_by("-updated_at", "-created_at", "pk")
        without = Paginator(remaining.only("name", "tech_type"), 20).get_page(params.get("other"))
    return {
        "rows": _page_rows(page.object_list, admin),
        "page": page,
        "without": without,
        "counters": counters,
        "status": status,
    }
