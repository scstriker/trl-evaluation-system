from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.accounts.permissions import (
    admin_required,
    can_edit_project_info,
    can_generate_report,
    can_view_project,
    get_visible_project_or_404,
    is_admin,
    is_expert,
    is_project_owner,
    visible_projects,
)
from apps.evaluations.forms import ProjectInfoForm, save_team_formset, team_formset
from apps.evaluations.models import Assessment, EvaluationTeamMember
from apps.evaluations.services import ready_for_report
from apps.accounts.models import SystemConfig
from apps.audit.models import AuditLog
from apps.reports import docx_preview, enterprise_docs, services
from apps.reports.pdf import LABELS as PDF_LABELS
from apps.reports.pdf import detect_converter
from apps.reports.models import EnterpriseProjectFile, Report, ReportRequest


def _errors(exc):
    return "；".join(getattr(exc, "messages", [str(exc)]))


def _preview_url(project_id, report_type, *, draft=False):
    params = {"type": report_type}
    if draft:
        params["draft"] = "1"
    return f"{reverse('reports:report_preview', args=[project_id])}?{urlencode(params)}"


def _default_type(availability, enabled):
    if Report.TYPE_COMBINED in enabled and availability[Report.TYPE_COMBINED]["available"] and not availability[Report.TYPE_COMBINED]["reasons"]:
        return Report.TYPE_COMBINED
    for report_type in (Report.TYPE_TRL, Report.TYPE_MRL):
        if report_type in enabled and availability[report_type]["available"]:
            return report_type
    return Report.TYPE_TRL


@login_required
def report_preview(request, project_id):
    project = get_visible_project_or_404(request.user, project_id)
    admin = is_admin(request.user)
    owner = is_project_owner(request.user, project)
    assessments = {assessment.system: assessment for assessment in project.assessments.all()}
    enabled = services.enabled_report_types()
    availability = services.report_availability(project, assessments)
    report_type = request.GET.get("type")
    if report_type not in enabled or not availability[report_type]["available"]:
        available = [key for key in enabled if availability[key]["available"]]
        issued_type = project.reports.filter(report_type__in=available).values_list("report_type", flat=True).first()
        report_type = issued_type or _default_type(availability, enabled)
    tabs = [{"type": key, "label": label, **availability[key]} for key, label in Report.TYPE_CHOICES if key in enabled]
    reports = project.reports.filter(report_type=report_type).select_related(
        "generated_by__enterprise", "generated_by__expert_profile"
    ).order_by("-version")
    latest = reports.first()
    pending_request = services.get_pending_request(project, report_type)
    context = {
        "project": project,
        "report_type": report_type,
        "tabs": tabs,
        "latest": latest,
        "next_version": latest.version + 1 if latest else 1,
        "pending_request": pending_request,
        "last_request": services.get_last_request(project, report_type) if owner and not pending_request else None,
        "is_admin": admin,
        "is_owner": owner,
        "active_nav": "reports",
        "assessment_tabs": assessments.keys(),
        "pdf_tool": PDF_LABELS.get(detect_converter()) if admin else "",
    }
    if latest and request.GET.get("draft") != "1":
        context["history"] = reports.filter(version__lt=latest.version)
        return render(request, "reports/report_delivery.html", context)

    report = services.build_report(project, report_type)
    blockers = services.generate_blockers(project, report_type) if admin else services.request_blockers(project, report_type)
    return render(
        request,
        "reports/report_preview.html",
        {
            **context,
            "report": report,
            "report_no_preview": f"{services.base_report_no(project)}-{services.TYPE_SUFFIX[report_type]}",
            "blockers": blockers,
            "can_generate": can_generate_report(request.user) and not blockers,
            "can_request": owner and not blockers and not pending_request,
            "print_allowed": admin or bool(latest),
            "can_edit_info": can_edit_project_info(request.user, project),
            "info_form": ProjectInfoForm(instance=project, admin=admin),
            "team_self": team_formset(project, EvaluationTeamMember.GROUP_SELF),
            "team_third": team_formset(project, EvaluationTeamMember.GROUP_THIRD) if admin else None,
            "third_members": project.team_members.filter(group=EvaluationTeamMember.GROUP_THIRD),
            "assessments": assessments.values(),
            "seal_ready": bool(SystemConfig.get().seal_image),
            "package": enterprise_docs.current_enterprise_file(project, EnterpriseProjectFile.KIND_PACKAGE),
        },
    )


@login_required
@require_POST
def update_report_info(request, project_id):
    project = get_visible_project_or_404(request.user, project_id)
    report_type = request.POST.get("type", Report.TYPE_TRL)
    if not can_edit_project_info(request.user, project):
        raise PermissionDenied("当前用户不能编辑报告信息。")
    admin = is_admin(request.user)
    form = ProjectInfoForm(request.POST, instance=project, admin=admin)
    formsets = [(EvaluationTeamMember.GROUP_SELF, team_formset(project, EvaluationTeamMember.GROUP_SELF, request.POST))]
    if admin:
        formsets.append(
            (EvaluationTeamMember.GROUP_THIRD, team_formset(project, EvaluationTeamMember.GROUP_THIRD, request.POST))
        )
    if not form.is_valid() or not all(formset.is_valid() for _, formset in formsets):
        messages.error(request, "报告信息保存失败：评价组成员的角色和姓名为必填项，请检查后重试。")
        return redirect(_preview_url(project.id, report_type, draft=True))
    with transaction.atomic():
        form.save()
        for group, formset in formsets:
            save_team_formset(formset, group)
        for order, member in enumerate(project.team_members.all(), start=1):
            if member.order != order:
                member.order = order
                member.save(update_fields=["order"])
        if admin:
            for assessment in project.assessments.all():
                key = f"summary_{assessment.system}"
                if key in request.POST:
                    assessment.summary_text = request.POST[key].strip()
                    assessment.save(update_fields=["summary_text", "updated_at"])
    messages.success(request, "报告编制信息已保存。")
    return redirect(_preview_url(project.id, report_type, draft=True))


@login_required
@require_POST
def generate_report(request, project_id):
    project = get_visible_project_or_404(request.user, project_id)
    report_type = request.POST.get("type", Report.TYPE_TRL)
    try:
        record = services.generate_report(project, report_type, request.user)
        messages.success(request, f"{record.get_report_type_display()} V{record.version} 已生成，企业可在“评价报告”中下载。")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
    return redirect(_preview_url(project.id, report_type))


@login_required
@require_POST
def request_export(request, project_id):
    project = get_visible_project_or_404(request.user, project_id)
    report_type = request.POST.get("type", Report.TYPE_TRL)
    try:
        if request.POST.get("confirm") != "1":
            raise ValidationError("请先勾选确认报告信息已核对无误。")
        services.request_export(project, report_type, request.user)
        messages.success(request, "报告导出申请已提交，评价机构审核通过后即可下载和打印。")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
    return redirect(_preview_url(project.id, report_type))


def _get_request_or_404(request, request_id):
    report_request = get_object_or_404(ReportRequest.objects.select_related("project"), pk=request_id)
    if not can_view_project(request.user, report_request.project):
        raise Http404("申请不存在。")
    return report_request


@login_required
@require_POST
def approve_request(request, request_id):
    report_request = _get_request_or_404(request, request_id)
    try:
        record = services.approve_request(report_request, request.user)
        messages.success(request, f"已通过导出申请并生成{record.get_report_type_display()} V{record.version}，企业现在可以下载和打印。")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
    return redirect(_preview_url(report_request.project_id, report_request.report_type))


@login_required
@require_POST
def reject_request(request, request_id):
    report_request = _get_request_or_404(request, request_id)
    try:
        services.reject_request(report_request, request.user, request.POST.get("reason"))
        messages.success(request, "已驳回导出申请，企业会看到驳回原因。")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
    return redirect(_preview_url(report_request.project_id, report_request.report_type))


def _visible_report(request, report_id):
    report = get_object_or_404(Report.objects.select_related("project"), pk=report_id)
    if not can_view_project(request.user, report.project):
        raise Http404("报告不存在。")
    return report


@login_required
def preview_version(request, report_id):
    report = _visible_report(request, report_id)
    if report.pdf_file:
        return FileResponse(report.pdf_file.open("rb"), content_type="application/pdf", filename=report.pdf_filename)
    return render(
        request,
        "reports/report_version.html",
        {
            "version": report,
            "blocks": docx_preview.extract_blocks(report.file, limit_paras=None, limit_table_rows=None),
            "active_nav": "reports",
        },
    )


@login_required
def download_report(request, report_id):
    report = _visible_report(request, report_id)
    return FileResponse(report.file.open("rb"), as_attachment=True, filename=report.filename)


@login_required
def _download_bound_enterprise_file(request, report_id, attr_name, label):
    report = get_object_or_404(Report.objects.select_related("project", attr_name), pk=report_id)
    if not can_view_project(request.user, report.project):
        raise Http404("报告不存在。")
    bound = getattr(report, attr_name)
    if not bound or not bound.file:
        raise Http404(f"该版本未归档{label}文件。")
    return FileResponse(bound.file.open("rb"), as_attachment=True, filename=bound.original_filename)


@login_required
def download_report_wbst(request, report_id):
    return _download_bound_enterprise_file(request, report_id, "wbst_file", " WBST")


@login_required
def download_report_overview(request, report_id):
    return _download_bound_enterprise_file(request, report_id, "overview_file", "项目概况")


@login_required
def download_report_support(request, report_id):
    return _download_bound_enterprise_file(request, report_id, "support_file", "评价支撑信息")


@login_required
def report_list(request):
    if is_expert(request.user):
        return redirect("accounts:home")
    admin = is_admin(request.user)
    projects = visible_projects(request.user)
    enabled = services.enabled_report_types()
    newer = Report.objects.filter(
        project_id=OuterRef("project_id"), report_type=OuterRef("report_type"), version__gt=OuterRef("version")
    )
    reports = Report.objects.filter(
        ~Exists(newer), project__in=projects, report_type__in=enabled
    ).select_related("project").order_by("-generated_at", "-id")
    requests = ReportRequest.objects.filter(project__in=projects, report_type__in=enabled).select_related("project")
    pending_requests = list(requests.filter(status=ReportRequest.STATUS_PENDING))
    pending_keys = {(item.project_id, item.report_type) for item in pending_requests}
    waiting = []
    assessments = Assessment.objects.filter(
        project__in=projects, system__in=enabled, status=Assessment.STATUS_IN_PROGRESS
    ).select_related("project").prefetch_related("level_reviews")
    for assessment in assessments:
        if (assessment.project_id, assessment.system) in pending_keys:
            continue
        reviews = {review.level: review for review in assessment.level_reviews.all()}
        if ready_for_report(assessment, reviews):
            waiting.append(assessment)
    return render(
        request,
        "reports/report_list.html",
        {
            "reports": Paginator(reports, 20).get_page(request.GET.get("page")),
            "waiting": waiting,
            "pending_requests": pending_requests,
            "my_requests": [] if admin else requests.exclude(status=ReportRequest.STATUS_PENDING)[:20],
            "is_admin": admin,
            "active_nav": "reports",
        },
    )


# ---------------------------------------------------------------------------
# 报告前置信息（评价机构按固定模板逐节填写）与 PDF
# ---------------------------------------------------------------------------


@admin_required
def front_matter_edit(request, project_id):
    from apps.reports.forms import FrontMatterForm

    project = get_visible_project_or_404(request.user, project_id)
    front_matter = services.get_front_matter(project)
    report_type = request.GET.get("type") or request.POST.get("type") or Report.TYPE_TRL
    form = FrontMatterForm(request.POST or None, instance=front_matter)
    if request.method == "POST":
        if form.is_valid():
            with transaction.atomic():
                front_matter = form.save(commit=False)
                front_matter.updated_by = request.user
                front_matter.save()
                AuditLog.objects.create(
                    actor=request.user,
                    action="report.front_matter",
                    model_name="ReportFrontMatter",
                    object_id=str(front_matter.pk),
                    object_repr="封面与扉页",
                    project=project,
                    after={"changed": form.changed_data},
                )
            messages.success(request, "封面与扉页已保存。预览和下一次生成的报告会使用新内容。")
            return redirect(_preview_url(project.id, report_type, draft=True))
        messages.error(request, "保存失败：请检查日期格式为 年-月-日。")
    return render(
        request,
        "reports/front_matter.html",
        {
            "project": project,
            "form": form,
            "report_type": report_type,
            "active_nav": "reports",
            "tabs": {a.system for a in project.assessments.all()},
        },
    )


@login_required
def download_report_pdf(request, report_id):
    report = _visible_report(request, report_id)
    if not report.pdf_file:
        raise Http404("报告不存在。")
    return FileResponse(report.pdf_file.open("rb"), as_attachment=True, filename=report.pdf_filename)


@login_required
@require_POST
def make_pdf(request, report_id):
    report = _visible_report(request, report_id)
    try:
        services.make_report_pdf(report, request.user)
        messages.success(request, f"已为 V{report.version} 生成 PDF。")
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _errors(exc))
    return redirect(_preview_url(report.project_id, report.report_type))


@login_required
def download_enterprise_template(request, kind):
    if kind not in enterprise_docs.TEMPLATE_FILES:
        raise Http404()
    try:
        path = enterprise_docs.template_path(kind)
    except ValidationError as exc:
        raise Http404("；".join(exc.messages)) from exc
    return FileResponse(path.open("rb"), as_attachment=True, filename=path.name)


@login_required
@require_POST
def upload_enterprise_file(request, project_id):
    project = get_visible_project_or_404(request.user, project_id)
    if not is_project_owner(request.user, project):
        raise PermissionDenied("仅申报企业可上传。")
    kind = request.POST.get("kind", EnterpriseProjectFile.KIND_PACKAGE)
    uploaded = request.FILES.get("file")
    if not uploaded:
        messages.error(request, "请选择文件。")
        return redirect(_preview_url(project.id, request.POST.get("type", Report.TYPE_TRL), draft=True))
    try:
        obj = enterprise_docs.store_upload(project, kind, uploaded, request.user)
        messages.success(request, f"「{enterprise_docs.KIND_LABELS.get(kind, kind)}」已上传：{obj.original_filename}")
    except ValidationError as exc:
        messages.error(request, _errors(exc))
    return redirect(_preview_url(project.id, request.POST.get("type", Report.TYPE_TRL), draft=True))


@login_required
def download_enterprise_file(request, file_id):
    obj = get_object_or_404(EnterpriseProjectFile.objects.select_related("project"), pk=file_id)
    if not can_view_project(request.user, obj.project):
        raise Http404()
    return FileResponse(obj.file.open("rb"), as_attachment=True, filename=obj.original_filename)
