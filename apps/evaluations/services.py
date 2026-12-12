"""评价流程服务：企业逐条自评 → 提交审核（逐级或一次到目标级）→ 管理员审核通过或退回。

系统只做流程门禁与留痕，不做任何自动达标判断：是否通过由管理员人工决定。
"""

import shutil
from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.urls import reverse
from django.utils import timezone

from apps.accounts.permissions import can_review, is_project_owner
from apps.audit.models import AuditLog
from apps.evaluations.models import Assessment, CheckItem, EvaluationProject, LevelReview, TargetChangeRequest
from apps.notifications.models import CATEGORY_TODO
from apps.notifications.services import notify, notify_admins
from apps.rules.models import RuleItem
from apps.rules.systems import MRL, TRL, get_system

# 技术类型 → 适用的技术就绪度细则类别（制造成熟度细则不区分技术类型）
TECH_TYPE_TRACKS = {
    EvaluationProject.TECH_EQUIPMENT: {RuleItem.TRACK_HARDWARE, RuleItem.TRACK_SOFTWARE},
    EvaluationProject.TECH_HARDWARE: {RuleItem.TRACK_HARDWARE},
    EvaluationProject.TECH_SOFTWARE: {RuleItem.TRACK_SOFTWARE},
}

# 阶梯上每一级的状态
STATE_DRAFT = "draft"  # 填写中
STATE_READY = "ready"  # 已填完、待提交
STATE_SUBMITTED = LevelReview.STATUS_SUBMITTED
STATE_RETURNED = LevelReview.STATUS_RETURNED
STATE_PASSED = LevelReview.STATUS_PASSED
STATE_OUT_OF_SCOPE = "out_of_scope"
# 已提交的级别交给专家评审期间的状态（与 reviews.services 中的常量一致）
STATE_EXPERT_REVIEW = "expert_review"

STATE_LABELS = {
    STATE_DRAFT: "填写中",
    STATE_READY: "待提交",
    STATE_SUBMITTED: "已提交",
    STATE_RETURNED: "已退回",
    STATE_PASSED: "已通过",
    STATE_OUT_OF_SCOPE: "超出目标",
    STATE_EXPERT_REVIEW: "专家评审中",
}


def format_levels(levels):
    """[1,2,3] → “1~3”；[2,4] → “2、4”。"""
    levels = sorted(levels)
    if not levels:
        return ""
    if len(levels) > 1 and levels == list(range(levels[0], levels[-1] + 1)):
        return f"{levels[0]}~{levels[-1]}"
    return "、".join(str(level) for level in levels)


def _log(actor, action, model_name, object_id, object_repr, project, before=None, after=None):
    AuditLog.objects.create(
        actor=actor,
        action=action,
        model_name=model_name,
        object_id=str(object_id),
        object_repr=object_repr,
        project=project,
        before=before,
        after=after,
    )


def assessment_link(assessment, level=None, item=None):
    """站内私信里的跳转链接（站内相对路径）。"""
    url = reverse("evaluations:assessment_detail", args=[assessment.project_id, assessment.system])
    params = [f"level={level}"] if level else []
    if item:
        params.append(f"item={item}")
    return f"{url}?{'&'.join(params)}" if params else url


def rules_available(system):
    return RuleItem.objects.filter(system=system).exists()


def mrl_enabled():
    """制造成熟度评价是否开放：细则导入前隐藏全部制造成熟度入口，导入后自动开放。"""
    return rules_available(MRL)


def system_enabled(system):
    return system != MRL or mrl_enabled()


# ---------------------------------------------------------------------------
# 项目与评价的创建
# ---------------------------------------------------------------------------


@transaction.atomic
def create_project(project, owner, targets):
    """保存企业申报的项目，并按所选评价类别生成评价条目。targets: {system: target_level}"""
    if not targets:
        raise ValidationError("请至少选择一项评价内容（技术就绪度或制造成熟度）。")
    if owner is None or not getattr(owner, "pk", None):
        raise ValidationError("无法确定申报企业账号，请使用企业用户登录后再申报项目。")
    project.owner = owner
    project.save()
    _log(owner, "project.create", "EvaluationProject", project.id, project.name, project, after={"name": project.name})
    for system, target_level in targets.items():
        add_assessment(project, system, target_level, owner)
    return project


@transaction.atomic
def add_assessment(project, system, target_level, actor):
    sys = get_system(system)
    if not system_enabled(system):
        raise ValidationError(f"{sys.name}评价尚未开放。")
    target_level = int(target_level)
    if not 1 <= target_level <= sys.max_level:
        raise ValidationError(f"目标等级必须是 {sys.abbr} 1~{sys.max_level}。")
    if project.assessments.filter(system=system).exists():
        raise ValidationError(f"该项目已包含{sys.name}评价。")
    assessment = Assessment.objects.create(project=project, system=system, target_level=target_level)
    count = generate_check_items(assessment)
    _log(
        actor,
        "assessment.create",
        "Assessment",
        assessment.id,
        f"{sys.name}评价",
        project,
        after={"system": system, "target_level": target_level, "items": count},
    )
    return assessment


def generate_check_items(assessment):
    """按评价类别（及技术类型）从细则库复制全部等级的条目。"""
    if assessment.items.exists():
        raise ValidationError("评价条目已经生成。")
    sys = assessment.sys
    rules = RuleItem.objects.filter(system=assessment.system)
    if assessment.system == TRL:
        rules = rules.filter(track__in=TECH_TYPE_TRACKS[assessment.project.tech_type])
    rules = list(rules.order_by("level", "track", "seq"))
    if not rules:
        raise ValidationError(f"{sys.name}评价细则尚未导入，暂不能开展{sys.name}评价。")
    CheckItem.objects.bulk_create(
        CheckItem(
            assessment=assessment,
            order_index=index,
            level=rule.level,
            track=rule.track,
            seq=rule.seq,
            name=rule.name,
            evidence=rule.evidence,
        )
        for index, rule in enumerate(rules, start=1)
    )
    return len(rules)


# ---------------------------------------------------------------------------
# 状态计算
# ---------------------------------------------------------------------------


def get_reviews(assessment):
    return {review.level: review for review in assessment.level_reviews.select_related("submitted_by", "reviewed_by")}


def get_achieved_level(assessment, reviews=None):
    """达成等级 = 自第 1 级起连续审核通过的最高级别。"""
    reviews = get_reviews(assessment) if reviews is None else reviews
    achieved = 0
    for level in assessment.sys.levels:
        review = reviews.get(level)
        if review and review.status == LevelReview.STATUS_PASSED:
            achieved = level
        else:
            break
    return achieved


def level_totals(items):
    return (
        items.values("assessment_id", "level")
        .annotate(
            total=Count("id"),
            unevaluated=Count("id", filter=Q(result=CheckItem.RESULT_UNEVALUATED)),
            satisfied=Count("id", filter=Q(result=CheckItem.RESULT_SATISFIED)),
            not_satisfied=Count("id", filter=Q(result=CheckItem.RESULT_NOT_SATISFIED)),
            not_applicable=Count("id", filter=Q(result=CheckItem.RESULT_NOT_APPLICABLE)),
        )
        .order_by()
    )


def _level_counts(assessment):
    return {row["level"]: row for row in level_totals(assessment.items.all())}


def _review_state(assessment, level, reviews):
    if level > assessment.target_level:
        return STATE_OUT_OF_SCOPE
    review = reviews.get(level)
    return review.status if review else None


def is_level_editable(assessment, level, reviews=None):
    """企业可编辑：评价进行中、在目标等级内、且该级未提交 / 未通过（被退回的可以改）。"""
    if assessment.status != Assessment.STATUS_IN_PROGRESS:
        return False
    reviews = get_reviews(assessment) if reviews is None else reviews
    return _review_state(assessment, level, reviews) in (None, STATE_RETURNED)


def get_level_states(assessment, reviews=None, counts=None):
    reviews = get_reviews(assessment) if reviews is None else reviews
    counts = _level_counts(assessment) if counts is None else counts
    empty = {"total": 0, "unevaluated": 0, "satisfied": 0, "not_satisfied": 0, "not_applicable": 0}
    from apps.reviews.services import level_overrides

    overrides = level_overrides(assessment)
    states = []
    for level in assessment.sys.levels:
        stats = counts.get(level, empty)
        state = overrides.get(level) or _review_state(assessment, level, reviews)
        if state is None:
            state = STATE_READY if stats["total"] and not stats["unevaluated"] else STATE_DRAFT
        completed = stats["total"] - stats["unevaluated"]
        states.append(
            {
                "level": level,
                "state": state,
                "label": STATE_LABELS[state],
                "review": reviews.get(level),
                "is_target": level == assessment.target_level,
                "total": stats["total"],
                "completed": completed,
                "unevaluated": stats["unevaluated"],
                "satisfied": stats["satisfied"],
                "not_satisfied": stats["not_satisfied"],
                "not_applicable": stats["not_applicable"],
            }
        )
    return states


def get_scope_stats(assessment, levels=None):
    """目标等级以内条目的填写进度（列表进度条与 KPI 使用）。"""
    if levels is None:
        levels = _level_counts(assessment)
    counts = dict.fromkeys(("total", "unevaluated", "satisfied", "not_satisfied", "not_applicable"), 0)
    for level, stats in levels.items():
        if level <= assessment.target_level:
            for key in counts:
                counts[key] += stats[key]
    counts["completed"] = counts["total"] - counts["unevaluated"]
    counts["percent"] = round(counts["completed"] * 100 / counts["total"]) if counts["total"] else 0
    return counts


def get_submit_plan(assessment, reviews=None, counts=None):
    """企业可选的提交范围：从最低的未提交级起，可提交至目标等级内任一未提交级。

    每个选项：up_to（提交至第几级）、levels（本次将提交的级别）、ready、missing[(level, 未填条数)]。
    """
    if assessment.status != Assessment.STATUS_IN_PROGRESS:
        return []
    reviews = get_reviews(assessment) if reviews is None else reviews
    counts = _level_counts(assessment) if counts is None else counts
    open_levels = [
        level
        for level in range(1, assessment.target_level + 1)
        if _review_state(assessment, level, reviews) in (None, STATE_RETURNED)
    ]
    options = []
    for up_to in open_levels:
        levels = [level for level in open_levels if level <= up_to]
        missing = [
            (level, counts.get(level, {}).get("unevaluated", 0))
            for level in levels
            if counts.get(level, {}).get("unevaluated", 0)
        ]
        options.append({"up_to": up_to, "levels": levels, "levels_text": format_levels(levels), "ready": not missing, "missing": missing})
    return options


def get_pass_plan(assessment, reviews=None):
    """管理员可审核通过的级别：必须从“已达成等级 + 1”起、连续且已提交。"""
    if assessment.status != Assessment.STATUS_IN_PROGRESS:
        return []
    reviews = get_reviews(assessment) if reviews is None else reviews
    level = get_achieved_level(assessment, reviews) + 1
    levels = []
    while level <= assessment.target_level:
        review = reviews.get(level)
        if not review or review.status != LevelReview.STATUS_SUBMITTED:
            break
        levels.append(level)
        level += 1
    return levels


def ready_for_report(assessment, reviews=None):
    """能否出具报告：须审核通过至目标等级（自行审核或专家评审终审通过均可）。"""
    return get_achieved_level(assessment, reviews) >= assessment.target_level


def get_submitted_levels(assessment, reviews=None):
    reviews = get_reviews(assessment) if reviews is None else reviews
    return sorted(level for level, review in reviews.items() if review.status == LevelReview.STATUS_SUBMITTED)


def get_returnable_levels(assessment, reviews=None):
    """管理员可退回：待审核的级别，以及（重新开放后需要复核的）已通过级别。"""
    reviews = get_reviews(assessment) if reviews is None else reviews
    return sorted(
        level
        for level, review in reviews.items()
        if review.status in (LevelReview.STATUS_SUBMITTED, LevelReview.STATUS_PASSED)
    )


def get_returned_levels(assessment, reviews=None):
    reviews = get_reviews(assessment) if reviews is None else reviews
    return sorted(level for level, review in reviews.items() if review.status == LevelReview.STATUS_RETURNED)


def get_attention_items(assessment, levels):
    """提交 / 审核前的提醒（不阻断）：自评满足但未挂佐证、自评不满足的条目。"""
    from apps.evidence.models import EvidenceFile

    active_files = EvidenceFile.objects.filter(check_item_id=OuterRef("pk"), is_deleted=False)
    candidates = assessment.items.filter(level__in=levels)
    flagged = candidates.filter(
        Q(result=CheckItem.RESULT_NOT_SATISFIED) | (Q(result=CheckItem.RESULT_SATISFIED) & ~Exists(active_files))
    ).only("id", "assessment_id", "level", "track", "seq", "result").order_by("level", "track", "seq")
    no_evidence = [item for item in flagged if item.result == CheckItem.RESULT_SATISFIED]
    not_satisfied = [item for item in flagged if item.result == CheckItem.RESULT_NOT_SATISFIED]
    return {"no_evidence": no_evidence, "not_satisfied": not_satisfied}


def next_step(assessment, for_admin):
    from apps.reviews.services import round_step

    return next_step_from_state(
        assessment, for_admin, get_pending_target_request(assessment), round_step(assessment, for_admin),
        get_reviews(assessment), _level_counts(assessment),
    )


def next_step_from_state(assessment, for_admin, pending_target, step, reviews, counts):
    """列表“下一步”提示：(文字, 标签色)。"""
    sys = assessment.sys
    if for_admin and pending_target:
        return f"目标等级调整待审核：{sys.abbr} {pending_target.from_level} → {sys.abbr} {pending_target.to_level}", "warning"
    if assessment.status == Assessment.STATUS_REPORTED:
        return ("报告已出具" if for_admin else "报告已出具，可下载"), "success"
    if step:
        return step
    achieved = get_achieved_level(assessment, reviews)
    if achieved >= assessment.target_level:
        return ("已全部通过，可生成报告" if for_admin else "已全部审核通过，等待出具报告"), "success"
    submitted = get_submitted_levels(assessment, reviews)
    returned = get_returned_levels(assessment, reviews)
    if for_admin:
        if submitted:
            return f"待审核：第 {format_levels(submitted)} 级", "warning"
        if returned:
            return f"已退回第 {format_levels(returned)} 级，等待企业修改", "neutral"
        return "企业填写中", "neutral"
    if returned:
        return f"第 {format_levels(returned)} 级被退回，请按审核意见修改后重新提交", "warning"
    plan = get_submit_plan(assessment, reviews, counts)
    if plan:
        first = plan[0]
        if first["missing"]:
            level, count = first["missing"][0]
            return f"请填写第 {level} 级（剩 {count} 条）", "neutral"
        return f"第 {first['levels_text']} 级已填完，可提交审核", "info"
    if submitted:
        return f"已提交第 {format_levels(submitted)} 级，等待审核", "info"
    return f"{sys.name}评价进行中", "neutral"


# ---------------------------------------------------------------------------
# 企业：逐条自评
# ---------------------------------------------------------------------------


def _evaluation_snapshot(item):
    return {"result": item.result, "statement": item.statement, "support_info": item.support_info}


def validate_evaluation_payload(data):
    result = data.get("result")
    statement = (data.get("statement") or "").strip()
    support_info = (data.get("support_info") or "").strip()

    if result not in {CheckItem.RESULT_SATISFIED, CheckItem.RESULT_NOT_SATISFIED, CheckItem.RESULT_NOT_APPLICABLE}:
        raise ValidationError("请选择自评结论：满足、不满足或不适用。")
    if result == CheckItem.RESULT_SATISFIED and not statement:
        raise ValidationError("自评为满足时，必须填写满足情况说明。")
    if result == CheckItem.RESULT_NOT_SATISFIED and not statement:
        raise ValidationError("自评为不满足时，必须填写差距与不满足情况说明。")
    if result == CheckItem.RESULT_NOT_APPLICABLE and not statement:
        raise ValidationError("自评为不适用时，必须填写不适用理由。")
    return {"result": result, "statement": statement, "support_info": support_info}


def ensure_item_editable(item, purpose="修改"):
    assessment = item.assessment
    sys = assessment.sys
    if assessment.status == Assessment.STATUS_REPORTED:
        raise ValidationError(f"{sys.name}评价已出具报告，内容已冻结，不能{purpose}。如需修改请联系评价机构。")
    if item.level > assessment.target_level:
        raise ValidationError(f"第 {item.level} 级超出目标等级 {sys.abbr} {assessment.target_level}，无需填写。")
    state = _review_state(assessment, item.level, get_reviews(assessment))
    if state == STATE_SUBMITTED:
        raise ValidationError(f"第 {item.level} 级已提交审核，等待评价机构审核期间不能{purpose}。")
    if state == STATE_PASSED:
        raise ValidationError(f"第 {item.level} 级已审核通过，内容已冻结，不能{purpose}。")
    from apps.reviews.services import item_lock_reason

    reason = item_lock_reason(item)
    if reason:
        raise ValidationError(reason)


@transaction.atomic
def evaluate_check_item(item, actor, data):
    if not is_project_owner(actor, item.assessment.project):
        raise PermissionDenied("只有申报企业可以填写自评。")
    ensure_item_editable(item)
    before = _evaluation_snapshot(item)
    payload = validate_evaluation_payload(data)

    item.result = payload["result"]
    item.statement = payload["statement"]
    item.support_info = payload["support_info"]
    item.evaluated_by = actor
    item.evaluated_at = timezone.now()
    item.save(update_fields=["result", "statement", "support_info", "evaluated_by", "evaluated_at", "updated_at"])

    _log(actor, "item.evaluate", "CheckItem", item.id, item.code, item.assessment.project, before, _evaluation_snapshot(item))
    return item


# ---------------------------------------------------------------------------
# 企业：提交审核
# ---------------------------------------------------------------------------


def _ensure_no_expert_round(assessment):
    """已提交的级别交给专家评审期间，管理员不能直接通过或退回，须在终审中处理。"""
    from apps.reviews.services import open_round

    review_round = open_round(assessment)
    if review_round:
        raise ValidationError(f"第 {review_round.number} 轮专家评审正在进行，请在“专家评审”中终审后再处理。")


@transaction.atomic
def submit_levels(assessment, actor, up_to):
    if not is_project_owner(actor, assessment.project):
        raise PermissionDenied("只有申报企业可以提交审核。")
    sys = assessment.sys
    if assessment.status != Assessment.STATUS_IN_PROGRESS:
        raise ValidationError(f"{sys.name}评价已出具报告，不能再提交。")
    try:
        up_to = int(up_to)
    except (TypeError, ValueError):
        raise ValidationError("请选择提交范围。")
    option = next((opt for opt in get_submit_plan(assessment) if opt["up_to"] == up_to), None)
    if option is None:
        raise ValidationError("提交范围无效：须从最低的未提交级别起连续提交，且不超过目标等级。")
    if not option["ready"]:
        detail = "；".join(f"第 {level} 级还有 {count} 条未填写" for level, count in option["missing"])
        raise ValidationError(f"还有条目未填写，不能提交：{detail}。")

    now = timezone.now()
    for level in option["levels"]:
        LevelReview.objects.update_or_create(
            assessment=assessment,
            level=level,
            defaults={
                "status": LevelReview.STATUS_SUBMITTED,
                "submitted_by": actor,
                "submitted_at": now,
                "reviewed_by": None,
                "reviewed_at": None,
            },
        )
    assessment.save(update_fields=["updated_at"])
    _log(
        actor,
        "level.submit",
        "Assessment",
        assessment.id,
        f"{sys.abbr} 第 {option['levels_text']} 级",
        assessment.project,
        after={"system": assessment.system, "levels": option["levels"]},
    )
    project = assessment.project
    notify_admins(
        "level.submit",
        f"{project.applicant}提交了{sys.abbr} 第 {option['levels_text']} 级，待审核",
        body=f"项目：{project.name}",
        link=assessment_link(assessment, option["levels"][0]),
        project=project,
        category=CATEGORY_TODO,
    )
    from apps.reviews.services import on_levels_submitted

    on_levels_submitted(assessment, actor)
    return option["levels"]


# ---------------------------------------------------------------------------
# 管理员：审核通过 / 退回 / 逐条意见 / 重新开放
# ---------------------------------------------------------------------------


def _ensure_reviewer(actor):
    if not can_review(actor):
        raise PermissionDenied("只有评价机构管理员可以审核。")


@transaction.atomic
def pass_levels(assessment, actor, up_to):
    _ensure_reviewer(actor)
    _ensure_no_expert_round(assessment)
    sys = assessment.sys
    try:
        up_to = int(up_to)
    except (TypeError, ValueError):
        raise ValidationError("请选择审核通过的范围。")
    plan = get_pass_plan(assessment)
    if up_to not in plan:
        raise ValidationError("只能从最低的待审核级别起，按顺序审核通过已提交的级别。")
    levels = [level for level in plan if level <= up_to]
    now = timezone.now()
    LevelReview.objects.filter(assessment=assessment, level__in=levels).update(
        status=LevelReview.STATUS_PASSED,
        source=LevelReview.SOURCE_DIRECT,
        reviewed_by=actor,
        reviewed_at=now,
        comment="",
    )
    # 逐条审核意见已处理完毕，通过后清空（历史见审计留痕）
    assessment.items.filter(level__in=levels).exclude(review_comment="").update(review_comment="")
    assessment.save(update_fields=["updated_at"])
    _log(
        actor,
        "level.pass",
        "Assessment",
        assessment.id,
        f"{sys.abbr} 第 {format_levels(levels)} 级",
        assessment.project,
        after={"system": assessment.system, "levels": levels},
    )
    notify(
        assessment.project.owner,
        "level.pass",
        f"{sys.abbr} 第 {format_levels(levels)} 级已审核通过",
        body=f"项目：{assessment.project.name}",
        link=assessment_link(assessment, levels[-1]),
        project=assessment.project,
    )
    return levels


@transaction.atomic
def return_levels(assessment, actor, levels, comment):
    _ensure_reviewer(actor)
    _ensure_no_expert_round(assessment)
    sys = assessment.sys
    comment = (comment or "").strip()
    if not comment:
        raise ValidationError("退回时必须填写审核意见，告知企业需要修改的内容。")
    try:
        levels = sorted({int(level) for level in levels})
    except (TypeError, ValueError):
        raise ValidationError("退回级别无效。")
    if not levels:
        raise ValidationError("请选择要退回的级别。")
    if assessment.status != Assessment.STATUS_IN_PROGRESS:
        raise ValidationError(f"{sys.name}评价已出具报告，如需退回请先重新开放。")
    returnable = set(get_returnable_levels(assessment))
    invalid = [level for level in levels if level not in returnable]
    if invalid:
        raise ValidationError(f"第 {format_levels(invalid)} 级不是已提交或已通过状态，不能退回。")
    now = timezone.now()
    LevelReview.objects.filter(assessment=assessment, level__in=levels).update(
        status=LevelReview.STATUS_RETURNED,
        source=LevelReview.SOURCE_DIRECT,
        reviewed_by=actor,
        reviewed_at=now,
        comment=comment,
    )
    assessment.save(update_fields=["updated_at"])
    _log(
        actor,
        "level.return",
        "Assessment",
        assessment.id,
        f"{sys.abbr} 第 {format_levels(levels)} 级",
        assessment.project,
        after={"system": assessment.system, "levels": levels, "comment": comment},
    )
    notify(
        assessment.project.owner,
        "level.return",
        f"{sys.abbr} 第 {format_levels(levels)} 级被退回，请按审核意见修改后重新提交",
        body=f"项目：{assessment.project.name}\n审核意见：{comment}",
        link=assessment_link(assessment, levels[0]),
        project=assessment.project,
        category=CATEGORY_TODO,
    )
    return levels


@transaction.atomic
def set_review_comment(item, actor, comment):
    _ensure_reviewer(actor)
    assessment = item.assessment
    _ensure_no_expert_round(assessment)
    state = _review_state(assessment, item.level, get_reviews(assessment))
    if assessment.status != Assessment.STATUS_IN_PROGRESS or state == STATE_PASSED:
        raise ValidationError("该级已审核通过或已出具报告，不能再填写审核意见。")
    before = {"review_comment": item.review_comment}
    item.review_comment = (comment or "").strip()
    item.save(update_fields=["review_comment", "updated_at"])
    _log(actor, "item.review", "CheckItem", item.id, item.code, assessment.project, before, {"review_comment": item.review_comment})
    return item


@transaction.atomic
def reopen_assessment(assessment, actor):
    _ensure_reviewer(actor)
    if assessment.status != Assessment.STATUS_REPORTED:
        raise ValidationError("该评价尚未出具报告，无需重新开放。")
    assessment.status = Assessment.STATUS_IN_PROGRESS
    assessment.save(update_fields=["status", "updated_at"])
    _log(
        actor,
        "assessment.reopen",
        "Assessment",
        assessment.id,
        f"{assessment.sys.name}评价",
        assessment.project,
        before={"status": Assessment.STATUS_REPORTED},
        after={"status": assessment.status},
    )
    return assessment


# ---------------------------------------------------------------------------
# 目标等级调整：企业申请 → 管理员审核后生效
# ---------------------------------------------------------------------------


def get_pending_target_request(assessment):
    return (
        assessment.target_requests.filter(status=TargetChangeRequest.STATUS_PENDING)
        .select_related("requested_by__enterprise")
        .first()
    )


def get_last_target_request(assessment):
    return assessment.target_requests.select_related("reviewed_by").first()


def target_level_floor(assessment, reviews=None):
    """目标等级下限：不能低于已有审核记录（已提交 / 已通过 / 已退回）的最高级。"""
    reviews = get_reviews(assessment) if reviews is None else reviews
    return max(reviews.keys(), default=1)


def target_options(assessment, reviews=None):
    """申请弹窗中的可选等级：[(level, 是否可选, 不可选原因)]。"""
    floor = target_level_floor(assessment, reviews)
    options = []
    for level in assessment.sys.levels:
        if level == assessment.target_level:
            options.append((level, False, "当前目标"))
        elif level < floor:
            options.append((level, False, f"不能低于 {assessment.sys.abbr} {floor}"))
        else:
            options.append((level, True, ""))
    return options


def _validate_new_target(assessment, to_level):
    sys = assessment.sys
    if to_level == assessment.target_level:
        raise ValidationError(f"新目标等级与当前目标 {sys.abbr} {assessment.target_level} 相同。")
    if not 1 <= to_level <= sys.max_level:
        raise ValidationError(f"目标等级必须是 {sys.abbr} 1~{sys.max_level}。")
    floor = target_level_floor(assessment)
    if to_level < floor:
        raise ValidationError(f"第 {floor} 级已提交或审核，目标等级不能低于 {sys.abbr} {floor}。")


@transaction.atomic
def request_target_change(assessment, actor, to_level, reason):
    if not is_project_owner(actor, assessment.project):
        raise PermissionDenied("只有申报企业可以申请调整目标等级。")
    sys = assessment.sys
    try:
        to_level = int(to_level)
    except (TypeError, ValueError):
        raise ValidationError("请选择新的目标等级。")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("请填写调整理由。")
    if get_pending_target_request(assessment):
        raise ValidationError("已有一条目标等级调整申请正在审核中，请等待审核结果。")
    _validate_new_target(assessment, to_level)
    request = TargetChangeRequest.objects.create(
        assessment=assessment, from_level=assessment.target_level, to_level=to_level, reason=reason, requested_by=actor
    )
    _log(
        actor,
        "target.request",
        "TargetChangeRequest",
        request.id,
        f"{sys.abbr} {request.from_level} → {sys.abbr} {to_level}",
        assessment.project,
        after={"system": assessment.system, "from": request.from_level, "to": to_level, "reason": reason},
    )
    notify_admins(
        "target.request",
        f"{assessment.project.applicant}申请把目标等级从 {sys.abbr} {request.from_level} 调整为 {sys.abbr} {to_level}",
        body=f"项目：{assessment.project.name}\n调整理由：{reason}",
        link=assessment_link(assessment),
        project=assessment.project,
        category=CATEGORY_TODO,
    )
    return request


@transaction.atomic
def approve_target_change(request, actor):
    _ensure_reviewer(actor)
    if request.status != TargetChangeRequest.STATUS_PENDING:
        raise ValidationError("该申请已处理，不能重复审核。")
    assessment = request.assessment
    sys = assessment.sys
    _validate_new_target(assessment, request.to_level)
    before = {"target_level": assessment.target_level, "status": assessment.status}
    assessment.target_level = request.to_level
    # 已出报告的评价调高目标后回到“评价中”，已生成的报告保留
    if assessment.status == Assessment.STATUS_REPORTED and request.to_level > request.from_level:
        assessment.status = Assessment.STATUS_IN_PROGRESS
    assessment.save(update_fields=["target_level", "status", "updated_at"])
    request.status = TargetChangeRequest.STATUS_APPROVED
    request.reviewed_by = actor
    request.reviewed_at = timezone.now()
    request.save(update_fields=["status", "reviewed_by", "reviewed_at"])
    _log(
        actor,
        "target.approve",
        "TargetChangeRequest",
        request.id,
        f"{sys.abbr} {request.from_level} → {sys.abbr} {request.to_level}",
        assessment.project,
        before=before,
        after={"target_level": assessment.target_level, "status": assessment.status},
    )
    notify(
        assessment.project.owner,
        "target.approve",
        f"目标等级调整已通过：{sys.abbr} {request.from_level} → {sys.abbr} {request.to_level}",
        body=f"项目：{assessment.project.name}",
        link=assessment_link(assessment),
        project=assessment.project,
    )
    return assessment


@transaction.atomic
def reject_target_change(request, actor, reason):
    _ensure_reviewer(actor)
    if request.status != TargetChangeRequest.STATUS_PENDING:
        raise ValidationError("该申请已处理，不能重复审核。")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("驳回时必须填写原因，企业会看到该原因。")
    sys = request.assessment.sys
    request.status = TargetChangeRequest.STATUS_REJECTED
    request.reviewed_by = actor
    request.reviewed_at = timezone.now()
    request.reject_reason = reason
    request.save(update_fields=["status", "reviewed_by", "reviewed_at", "reject_reason"])
    _log(
        actor,
        "target.reject",
        "TargetChangeRequest",
        request.id,
        f"{sys.abbr} {request.from_level} → {sys.abbr} {request.to_level}",
        request.assessment.project,
        after={"reason": reason},
    )
    notify(
        request.assessment.project.owner,
        "target.reject",
        f"目标等级调整申请被驳回（{sys.abbr} {request.from_level} → {sys.abbr} {request.to_level}）",
        body=f"项目：{request.assessment.project.name}\n驳回原因：{reason}",
        link=assessment_link(request.assessment),
        project=request.assessment.project,
    )
    return request


# ---------------------------------------------------------------------------
# 管理员修改“满足情况说明 / 评价支撑信息”
# ---------------------------------------------------------------------------

ADMIN_EDITABLE_STATES = (STATE_SUBMITTED, STATE_PASSED, STATE_RETURNED)


def can_admin_edit_text(assessment, level, reviews=None):
    if assessment.status != Assessment.STATUS_IN_PROGRESS:
        return False
    reviews = get_reviews(assessment) if reviews is None else reviews
    state = _review_state(assessment, level, reviews)
    if state == STATE_SUBMITTED:
        from apps.reviews.services import level_overrides

        if level in level_overrides(assessment):
            return False
    return state in ADMIN_EDITABLE_STATES


@transaction.atomic
def admin_edit_item_text(item, actor, statement, support_info):
    _ensure_reviewer(actor)
    if not can_admin_edit_text(item.assessment, item.level):
        raise ValidationError("只能修改已提交、已通过或已退回的条目。专家评审期间对应级别冻结，已出报告的评价需先重新开放。")
    statement = (statement or "").strip()
    support_info = (support_info or "").strip()
    if item.result != CheckItem.RESULT_UNEVALUATED and not statement:
        raise ValidationError("满足情况说明不能为空。")
    before = {"statement": item.statement, "support_info": item.support_info}
    after = {"statement": statement, "support_info": support_info}
    if before == after:
        return item
    item.statement = statement
    item.support_info = support_info
    item.save(update_fields=["statement", "support_info", "updated_at"])
    _log(actor, "item.admin_edit", "CheckItem", item.id, item.code, item.assessment.project, before, after)
    notify(
        item.assessment.project.owner,
        "item.admin_edit",
        f"评价机构修改了条目 {item.code} 的满足情况说明或评价支撑信息",
        body=f"项目：{item.assessment.project.name}。修改已留痕，可在该条目的修改记录中查看。",
        link=assessment_link(item.assessment, item.level, item.id),
        project=item.assessment.project,
    )
    return item


# ---------------------------------------------------------------------------
# 项目删除：进入回收站（软删除），管理员可恢复或彻底删除
# ---------------------------------------------------------------------------


def enterprise_delete_blockers(project):
    """企业删除项目的前提：从未提交审核。返回不能删除的原因列表。"""
    from apps.reviews.models import ReviewRound

    reasons = []
    if LevelReview.objects.filter(assessment__project=project).exists():
        reasons.append("项目已提交过审核")
    if ReviewRound.objects.filter(assessment__project=project).exists():
        reasons.append("项目已进入专家评审")
    return reasons


def can_delete_project(user, project):
    if project.is_deleted:
        return False
    if can_review(user):
        return True
    return is_project_owner(user, project) and not enterprise_delete_blockers(project)


@transaction.atomic
def delete_project(project, actor, reason=""):
    reason = (reason or "").strip()
    if project.is_deleted:
        raise ValidationError("该项目已在回收站中。")
    admin = can_review(actor)
    if admin:
        if not reason:
            raise ValidationError("管理员删除项目时必须填写理由，企业会看到该理由。")
    elif is_project_owner(actor, project):
        blockers = enterprise_delete_blockers(project)
        if blockers:
            raise ValidationError(f"{'；'.join(blockers)}，不能删除。如确需删除，请联系评价机构。")
    else:
        raise PermissionDenied("只有申报企业或评价机构管理员可以删除项目。")
    project.deleted_at = timezone.now()
    project.deleted_by = actor
    project.delete_reason = reason
    project.save(update_fields=["deleted_at", "deleted_by", "delete_reason"])
    _log(actor, "project.delete", "EvaluationProject", project.id, project.name, project, after={"reason": reason})
    from apps.reviews.services import on_project_deleted

    on_project_deleted(project, actor)
    if admin:
        notify(
            project.owner,
            "project.delete",
            f"评价项目「{project.name}」已被评价机构删除",
            body=f"删除理由：{reason}",
            project=project,
        )
    return project


def _ensure_in_recycle_bin(project, actor):
    _ensure_reviewer(actor)
    if not project.is_deleted:
        raise ValidationError("该项目不在回收站中。")


@transaction.atomic
def restore_project(project, actor):
    _ensure_in_recycle_bin(project, actor)
    before = {"deleted_at": project.deleted_at.isoformat(), "reason": project.delete_reason}
    project.deleted_at = None
    project.deleted_by = None
    project.delete_reason = ""
    project.save(update_fields=["deleted_at", "deleted_by", "delete_reason"])
    _log(actor, "project.restore", "EvaluationProject", project.id, project.name, project, before=before)
    notify(
        project.owner,
        "project.restore",
        f"评价项目「{project.name}」已恢复",
        link=reverse("evaluations:project_home", args=[project.id]),
        project=project,
    )
    return project


def project_media_dirs(project):
    root = Path(settings.MEDIA_ROOT)
    return [
        root / "evidence" / str(project.id),
        root / "reports" / str(project.id),
        root / "enterprise" / str(project.id),
    ]


@transaction.atomic
def purge_project(project, actor):
    """彻底删除：删除项目及其评价、佐证、报告记录，事务提交后清理磁盘文件。审计日志保留项目名称。"""
    _ensure_in_recycle_bin(project, actor)
    _log(
        actor,
        "project.purge",
        "EvaluationProject",
        project.id,
        project.name,
        project,
        after={"applicant": project.applicant, "deleted_at": project.deleted_at.isoformat()},
    )
    dirs = project_media_dirs(project)
    project.delete()
    transaction.on_commit(lambda: [shutil.rmtree(path, ignore_errors=True) for path in dirs])
