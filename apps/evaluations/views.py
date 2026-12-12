from pathlib import Path

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.accounts.permissions import (
    admin_required,
    can_create_project,
    can_review,
    can_view_project,
    get_visible_project_or_404,
    is_admin,
    is_expert,
    is_project_owner,
    visible_projects,
)
from apps.audit.models import AuditLog
from apps.evaluations import services
from apps.evaluations.forms import ProjectForm
from apps.evaluations.listing import listing_context
from apps.evaluations.models import Assessment, CheckItem, EvaluationProject, LevelReview, TargetChangeRequest
from apps.reviews import services as review_services
from apps.reviews.models import ReviewRound
from apps.rules.models import LevelDefinition
from apps.rules.systems import MRL, TRL, get_system


def _errors(exc):
    return "；".join(getattr(exc, "messages", [str(exc)]))


def _assessment_url(project_id, system):
    return reverse("evaluations:assessment_detail", args=[project_id, system])


def _ensure_system_enabled(system):
    """制造成熟度细则导入前，所有制造成熟度页面按不存在处理。"""
    if not services.system_enabled(system):
        raise Http404("该评价尚未开放。")


def _get_assessment_or_404(request, project_id, system):
    _ensure_system_enabled(system)
    project = get_visible_project_or_404(request.user, project_id)
    assessment = project.assessments.filter(system=system).first()
    if assessment is None:
        raise Http404("该项目未开展此类评价。")
    return project, assessment


# ---------------------------------------------------------------------------
# TRL评价 / MRL评价 列表
# ---------------------------------------------------------------------------


@login_required
def assessment_list(request, system):
    if is_expert(request.user):
        return redirect("accounts:home")
    if not services.system_enabled(system):
        return redirect("evaluations:trl_list")
    sys = get_system(system)
    admin = is_admin(request.user)
    listing = listing_context(visible_projects(request.user), system, admin, request.GET)

    return render(
        request,
        "evaluations/assessment_list.html",
        {
            "sys": sys,
            **listing,
            "can_create": can_create_project(request.user),
            "rules_ready": services.rules_available(system),
            "recycle_count": EvaluationProject.all_objects.filter(deleted_at__isnull=False).count() if admin else 0,
            "active_nav": system,
        },
    )


# ---------------------------------------------------------------------------
# 申报项目
# ---------------------------------------------------------------------------


@login_required
def project_create(request):
    if not can_create_project(request.user):
        raise PermissionDenied("评价项目由企业用户申报。")
    profile = request.user.enterprise
    preset = request.GET.get("system", TRL)
    if not services.mrl_enabled():
        preset = TRL
    if request.method == "POST":
        form = ProjectForm(request.POST)
        if form.is_valid():
            project = form.save(commit=False)
            project.applicant = profile.company_name
            try:
                services.create_project(project, request.user, form.targets())
            except ValidationError as exc:
                form.add_error(None, _errors(exc))
            else:
                first = TRL if TRL in form.targets() else MRL
                messages.success(request, "评价申请已提交。请逐条填写自评结论并上传佐证材料，填写完成后提交审核。")
                return redirect("evaluations:assessment_detail", project_id=project.id, system=first)
    else:
        form = ProjectForm(
            initial={
                "tech_type": EvaluationProject.TECH_EQUIPMENT,
                "include_trl": preset != MRL,
                "include_mrl": preset == MRL,
                "trl_target": 4,
                "mrl_target": 4,
            }
        )
    return render(
        request,
        "evaluations/project_form.html",
        {
            "form": form,
            "applicant": profile.company_name,
            "trl_defs": LevelDefinition.objects.filter(system=TRL),
            "mrl_defs": LevelDefinition.objects.filter(system=MRL),
            "active_nav": MRL if preset == MRL else TRL,
        },
    )


@login_required
def project_home(request, project_id):
    project = get_visible_project_or_404(request.user, project_id)
    first = project.assessments.first()
    return redirect("evaluations:assessment_detail", project_id=project.id, system=first.system if first else TRL)


@login_required
@require_POST
def add_assessment_view(request, project_id, system):
    _ensure_system_enabled(system)
    project = get_visible_project_or_404(request.user, project_id)
    if not is_project_owner(request.user, project):
        raise PermissionDenied("只有申报企业可以追加评价。")
    try:
        services.add_assessment(project, system, request.POST.get("target_level"), request.user)
        messages.success(request, f"已追加{get_system(system).name}评价，请逐条填写自评。")
    except ValidationError as exc:
        messages.error(request, _errors(exc))
    return redirect("evaluations:assessment_detail", project_id=project.id, system=system)


# ---------------------------------------------------------------------------
# 项目评价页
# ---------------------------------------------------------------------------


def _default_level(assessment, states, admin, achieved):
    if admin:
        wanted_states = (LevelReview.STATUS_SUBMITTED, services.STATE_EXPERT_REVIEW)
    else:
        wanted_states = (LevelReview.STATUS_RETURNED, services.STATE_DRAFT, services.STATE_READY)
    for wanted in wanted_states:
        for state in states:
            if state["state"] == wanted:
                return state["level"]
    return max(1, min(assessment.target_level, achieved))


def _item_workspace(assessment, state, editable, feedback, requested_id):
    items = list(
        assessment.items.filter(level=state["level"])
        .only("assessment_id", "name", "result", "track")
        .annotate(has_comment=~Q(review_comment=""))
        .order_by("order_index")
    )
    if not items:
        return {"groups": []}
    locked = set()
    if editable and state["review"] and state["review"].source == LevelReview.SOURCE_EXPERT:
        locked = review_services.expert_locked_item_ids(assessment)
    for item in items:
        item.can_edit = editable and item.pk not in locked
        item.expert_feedback = feedback.get(item.pk)
    selected = next((item for item in items if str(item.pk) == requested_id), None)
    show_detail = selected is not None
    if not selected:
        preferred = [
            item for item in items if item.can_edit and (item.expert_feedback or item.has_comment)
        ]
        preferred.extend(item for item in items if item.can_edit and item.result == CheckItem.RESULT_UNEVALUATED)
        selected = preferred[0] if preferred else items[0]
    groups = []
    for track, label in CheckItem.TRACK_CHOICES:
        group_items = [item for item in items if item.track == track]
        if group_items:
            title = "本级细则" if track == CheckItem.TRACK_GENERAL else f"{label}细则"
            groups.append({"title": title, "items": group_items})

    detail = assessment.items.select_related("evaluated_by__enterprise").get(pk=selected.pk)
    detail.expert_feedback = selected.expert_feedback
    detail.history = AuditLog.objects.filter(
        project_id=assessment.project_id, model_name="CheckItem", object_id=str(detail.pk)
    ).select_related("actor__enterprise")[:300]
    evidence = list(detail.evidence_files.filter(is_deleted=False))
    for document in evidence:
        document.extension = Path(document.original_filename).suffix[1:].upper()
    return {
        "groups": groups,
        "item": detail,
        "item_editable": selected.can_edit,
        "show_detail": show_detail,
        "has_next": any(item.can_edit for item in items[items.index(selected) + 1:]),
        "documents": evidence,
    }


@login_required
def assessment_detail(request, project_id, system):
    return _render_assessment(request, project_id, system)


def _render_assessment(request, project_id, system, invalid_item=None, form_error=""):
    _ensure_system_enabled(system)
    project = get_visible_project_or_404(request.user, project_id)
    sys = get_system(system)
    admin = is_admin(request.user)
    owner = is_project_owner(request.user, project)
    assessments = {entry.system: entry for entry in project.assessments.all()}
    assessment = assessments.get(system)
    tabs = set(assessments)

    base = {"project": project, "sys": sys, "tabs": tabs, "active_nav": system, "is_owner": owner}
    if assessment is None:
        return render(
            request,
            "evaluations/assessment_absent.html",
            {**base, "rules_ready": services.rules_available(system), "levels": LevelDefinition.objects.filter(system=system)},
        )

    reviews = services.get_reviews(assessment)
    counts = services._level_counts(assessment)
    states = services.get_level_states(assessment, reviews, counts)
    achieved = services.get_achieved_level(assessment, reviews)

    try:
        requested_level = invalid_item.level if invalid_item else request.GET.get("level")
        view_level = int(requested_level or _default_level(assessment, states, admin, achieved))
    except (TypeError, ValueError):
        view_level = 1
    view_level = max(1, min(assessment.target_level, view_level))
    current_state = states[view_level - 1]

    level_editable = owner and services.is_level_editable(assessment, view_level, reviews)
    expert_panel = review_services.panel_context(assessment, request.user, admin, owner)
    feedback = {entry.check_item_id: entry for entry in expert_panel["fails"]}
    requested_id = str(invalid_item.pk) if invalid_item else request.GET.get("item")
    workspace = _item_workspace(assessment, current_state, level_editable, feedback, requested_id)

    submitted_levels = services.get_submitted_levels(assessment, reviews)
    returned_groups = {}
    for level in services.get_returned_levels(assessment, reviews):
        review = reviews[level]
        key = (review.comment, review.reviewed_at)
        returned_groups.setdefault(key, {"review": review, "levels": []})["levels"].append(level)
    returned_reviews = [
        {**group, "levels_text": services.format_levels(group["levels"]), "first": group["levels"][0]}
        for group in returned_groups.values()
    ]
    submit_plan = services.get_submit_plan(assessment, reviews, counts) if owner else []
    pass_plan = services.get_pass_plan(assessment, reviews) if admin else []
    open_levels = sorted({level for option in submit_plan for level in option["levels"]})
    submit_attention = services.get_attention_items(assessment, open_levels) if submit_plan else None
    review_attention = services.get_attention_items(assessment, submitted_levels) if admin and submitted_levels else None
    ready_options = [option for option in submit_plan if option["ready"]]
    returnable = []
    if admin and assessment.status == Assessment.STATUS_IN_PROGRESS:
        returnable = [
            {"level": level, "label": services.STATE_LABELS[reviews[level].status]}
            for level in services.get_returnable_levels(assessment, reviews)
        ]

    admin_can_edit_text = admin and services.can_admin_edit_text(assessment, view_level, reviews)
    last_target = services.get_last_target_request(assessment) if owner else None
    pending_target = services.get_pending_target_request(assessment) if admin else None
    if last_target and last_target.status == TargetChangeRequest.STATUS_PENDING:
        pending_target = last_target
    open_modal = "target-modal" if owner and request.GET.get("adjust") and not pending_target else ""
    can_comment = (
        admin
        and assessment.status == Assessment.STATUS_IN_PROGRESS
        and current_state["state"] in (LevelReview.STATUS_SUBMITTED, LevelReview.STATUS_RETURNED)
    )

    review_round = expert_panel["round"]
    show_returned_alert = bool(
        owner
        and returned_reviews
        and (not review_round or review_round.status != "rectifying")
    )

    return render(
        request,
        "evaluations/assessment_detail.html",
        {
            **base,
            "assessment": assessment,
            "states": states,
            "achieved": achieved,
            "scope": services.get_scope_stats(assessment, counts),
            "view_level": view_level,
            "current_state": current_state,
            "level_def": LevelDefinition.objects.filter(system=system, level=view_level).first(),
            **workspace,
            "form_error": form_error,
            "values": request.POST if invalid_item else workspace.get("item"),
            "can_comment": can_comment,
            "is_admin": admin,
            "submitted_levels": submitted_levels,
            "submitted_text": services.format_levels(submitted_levels),
            "submitted_review": reviews.get(submitted_levels[0]) if submitted_levels else None,
            "returned_reviews": returned_reviews,
            "submit_plan": submit_plan,
            "default_submit": ready_options[-1]["up_to"] if ready_options else None,
            "submit_attention": submit_attention,
            "pass_plan": pass_plan,
            "pass_plan_text": services.format_levels(pass_plan),
            "review_attention": review_attention,
            "returnable": returnable,
            "resubmitted_reviews": [reviews[level] for level in submitted_levels if reviews[level].comment],
            "ready_for_report": services.ready_for_report(assessment, reviews),
            "expert_panel": expert_panel,
            "show_returned_alert": show_returned_alert,
            "expert_round": review_round if review_round and review_round.status in ReviewRound.LOCKED_STATUSES else None,
            "open_modal": open_modal,
            "admin_can_edit_text": admin_can_edit_text,
            "pending_target": pending_target,
            "last_target": last_target,
            "target_options": services.target_options(assessment, reviews) if owner and not pending_target else [],
        },
    )


# ---------------------------------------------------------------------------
# 条目：企业自评 / 管理员逐条意见
# ---------------------------------------------------------------------------


def _get_item_or_404(request, item_id):
    item = get_object_or_404(CheckItem.objects.select_related("assessment__project"), pk=item_id)
    _ensure_system_enabled(item.assessment.system)
    if not can_view_project(request.user, item.assessment.project):
        raise Http404("条目不存在。")
    return item


@login_required
@require_POST
def item_evaluate(request, item_id):
    item = _get_item_or_404(request, item_id)
    try:
        services.evaluate_check_item(item, request.user, request.POST)
    except ValidationError as exc:
        return _render_assessment(request, item.assessment.project_id, item.assessment.system, item, _errors(exc))
    except PermissionDenied as exc:
        messages.error(request, _errors(exc))
        return redirect(services.assessment_link(item.assessment, item.level, item.id))
    messages.success(request, "自评已保存。")
    destination = item.id
    if request.POST.get("action") == "next":
        following = item.assessment.items.filter(level=item.level, order_index__gt=item.order_index)
        locked = review_services.expert_locked_item_ids(item.assessment)
        destination = following.exclude(pk__in=locked).order_by("order_index").values_list("pk", flat=True).first() or item.id
    return redirect(services.assessment_link(item.assessment, item.level, destination))


@login_required
@require_POST
def item_review_comment(request, item_id):
    item = _get_item_or_404(request, item_id)
    try:
        services.set_review_comment(item, request.user, request.POST.get("review_comment", ""))
        messages.success(request, f"条目 {item.code} 的审核意见已保存，退回后企业可在该条目看到。")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
    return redirect(services.assessment_link(item.assessment, item.level, item.id))


# ---------------------------------------------------------------------------
# 提交审核 / 审核通过 / 退回 / 重新开放
# ---------------------------------------------------------------------------


@login_required
@require_POST
def submit_view(request, project_id, system):
    project, assessment = _get_assessment_or_404(request, project_id, system)
    try:
        if request.POST.get("confirm") != "1":
            raise ValidationError("请先勾选确认填写内容真实、准确。")
        levels = services.submit_levels(assessment, request.user, request.POST.get("up_to"))
        messages.success(
            request,
            f"第 {services.format_levels(levels)} 级已提交审核。审核期间这些级别不能修改，如被退回会在页面顶部提示。",
        )
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
    return redirect(_assessment_url(project.id, system))


@login_required
@require_POST
def pass_view(request, project_id, system):
    project, assessment = _get_assessment_or_404(request, project_id, system)
    try:
        if request.POST.get("confirm") != "1":
            raise ValidationError("请先勾选确认已核查所提交的内容。")
        levels = services.pass_levels(assessment, request.user, request.POST.get("up_to"))
        achieved = services.get_achieved_level(assessment)
        text = f"第 {services.format_levels(levels)} 级审核通过。"
        if achieved >= assessment.target_level:
            text += f"已达到目标等级 {assessment.sys.abbr} {assessment.target_level}，可以生成报告。"
        messages.success(request, text)
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
    return redirect(_assessment_url(project.id, system))


@login_required
@require_POST
def return_view(request, project_id, system):
    project, assessment = _get_assessment_or_404(request, project_id, system)
    try:
        levels = services.return_levels(assessment, request.user, request.POST.getlist("levels"), request.POST.get("comment"))
        messages.success(request, f"已退回第 {services.format_levels(levels)} 级，企业登录后可看到审核意见。")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
    return redirect(_assessment_url(project.id, system))


@login_required
@require_POST
def reopen_view(request, project_id, system):
    project, assessment = _get_assessment_or_404(request, project_id, system)
    if not can_review(request.user):
        raise PermissionDenied("只有管理员可以重新开放评价。")
    try:
        services.reopen_assessment(assessment, request.user)
        messages.success(request, "评价已重新开放。如需企业修改，请在对应级别执行退回。")
    except ValidationError as exc:
        messages.error(request, _errors(exc))
    return redirect(_assessment_url(project.id, system))


@login_required
@require_POST
def item_admin_edit(request, item_id):
    item = _get_item_or_404(request, item_id)
    try:
        services.admin_edit_item_text(item, request.user, request.POST.get("statement"), request.POST.get("support_info"))
        messages.success(request, f"条目 {item.code} 的满足情况说明与评价支撑信息已更新，修改已留痕。")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
    return redirect(services.assessment_link(item.assessment, item.level, item.id))


# ---------------------------------------------------------------------------
# 目标等级调整申请
# ---------------------------------------------------------------------------


@login_required
@require_POST
def target_request_view(request, project_id, system):
    project, assessment = _get_assessment_or_404(request, project_id, system)
    try:
        change = services.request_target_change(assessment, request.user, request.POST.get("to_level"), request.POST.get("reason"))
        sys = assessment.sys
        messages.success(
            request, f"已提交目标等级调整申请（{sys.abbr} {change.from_level} → {sys.abbr} {change.to_level}），评价机构审核通过后生效。"
        )
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
    return redirect(_assessment_url(project.id, system))


def _get_target_request_or_404(request, request_id):
    change = get_object_or_404(TargetChangeRequest.objects.select_related("assessment__project"), pk=request_id)
    _ensure_system_enabled(change.assessment.system)
    get_visible_project_or_404(request.user, change.assessment.project_id)
    return change


@login_required
@require_POST
def target_approve_view(request, request_id):
    change = _get_target_request_or_404(request, request_id)
    try:
        assessment = services.approve_target_change(change, request.user)
        sys = assessment.sys
        messages.success(request, f"目标等级已调整为 {sys.abbr} {assessment.target_level}。")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
    return redirect(_assessment_url(change.assessment.project_id, change.assessment.system))


@login_required
@require_POST
def target_reject_view(request, request_id):
    change = _get_target_request_or_404(request, request_id)
    try:
        services.reject_target_change(change, request.user, request.POST.get("reason"))
        messages.success(request, "已驳回目标等级调整申请，企业会看到驳回原因。")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
    return redirect(_assessment_url(change.assessment.project_id, change.assessment.system))


# ---------------------------------------------------------------------------
# 项目删除与回收站
# ---------------------------------------------------------------------------


@login_required
@require_POST
def project_delete(request, project_id):
    project = get_visible_project_or_404(request.user, project_id)
    try:
        if request.POST.get("confirm") != "1":
            raise ValidationError("请先勾选确认删除。")
        services.delete_project(project, request.user, request.POST.get("reason"))
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
        return redirect("evaluations:project_home", project_id=project.id)
    if is_admin(request.user):
        messages.success(request, f"项目「{project.name}」已移入回收站，企业会收到删除通知。")
    else:
        messages.success(request, f"项目「{project.name}」已删除。")
    return redirect("evaluations:trl_list")


@admin_required
def recycle_bin(request):
    projects = (
        EvaluationProject.all_objects.filter(deleted_at__isnull=False)
        .select_related("owner__enterprise", "deleted_by__enterprise")
        .prefetch_related("assessments")
        .order_by("-deleted_at")
    )
    return render(request, "evaluations/recycle_bin.html", {"projects": projects, "active_nav": "trl"})


def _get_deleted_project_or_404(project_id):
    return get_object_or_404(EvaluationProject.all_objects.filter(deleted_at__isnull=False), pk=project_id)


@admin_required
@require_POST
def recycle_restore(request, project_id):
    project = _get_deleted_project_or_404(project_id)
    try:
        services.restore_project(project, request.user)
        messages.success(request, f"项目「{project.name}」已恢复，企业会收到恢复通知。")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
    return redirect("evaluations:recycle_bin")


@admin_required
@require_POST
def recycle_purge(request, project_id):
    project = _get_deleted_project_or_404(project_id)
    name = project.name
    try:
        if request.POST.get("confirm") != "1":
            raise ValidationError("请先勾选确认彻底删除。")
        services.purge_project(project, request.user)
        messages.success(request, f"项目「{name}」已彻底删除，审计日志仍保留其操作记录。")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
    return redirect("evaluations:recycle_bin")
