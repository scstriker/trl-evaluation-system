from io import BytesIO
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from docx import Document

from apps.evaluations import services
from apps.evaluations.models import Assessment, EvaluationTeamMember
from apps.reports import pdf
from apps.reports.models import Report, ReportRequest
from apps.reports.services import (
    approve_request, generate_report, make_report_pdf, reject_request, report_availability, request_export,
)
from apps.rules.systems import MRL, TRL
from tests.test_core_flow import fill, make_project
from tests.report_enterprise_fixtures import seed_enterprise_report_files


def _complete(assessment, owner, admin):
    for level in range(1, assessment.target_level + 1):
        fill(assessment, level, owner)
    services.submit_levels(assessment, owner, assessment.target_level)
    services.pass_levels(assessment, admin, assessment.target_level)


def _team(project, groups=(EvaluationTeamMember.GROUP_SELF, EvaluationTeamMember.GROUP_THIRD)):
    names = {EvaluationTeamMember.GROUP_SELF: "张工", EvaluationTeamMember.GROUP_THIRD: "杜工"}
    for order, group in enumerate(groups, start=1):
        EvaluationTeamMember.objects.create(project=project, group=group, order=order, role="组长", name=names[group])


def _docx_text(report):
    document = Document(BytesIO(report.file.read()))
    parts = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts.extend(cell.text for cell in row.cells)
    return "\n".join(parts)


def test_trl_report_blocked_then_generated(enterprise, admin_user):
    project = make_project(enterprise, targets={TRL: 2})
    assessment = project.get_assessment(TRL)
    with pytest.raises(ValidationError):
        generate_report(project, Report.TYPE_TRL, admin_user)
    _complete(assessment, enterprise, admin_user)
    with pytest.raises(ValidationError):  # 缺评价组成员
        generate_report(project, Report.TYPE_TRL, admin_user)
    _team(project)
    with pytest.raises(PermissionDenied):
        generate_report(project, Report.TYPE_TRL, enterprise)
    with pytest.raises(ValidationError):  # 缺企业材料
        generate_report(project, Report.TYPE_TRL, admin_user)
    seed_enterprise_report_files(project, enterprise)

    report1 = generate_report(project, Report.TYPE_TRL, admin_user)
    assessment.refresh_from_db()
    assert assessment.status == Assessment.STATUS_REPORTED
    assert report1.version == 1 and report1.trl_level == 2 and report1.mrl_level is None
    assert report1.report_no.endswith("-TRL")
    text = _docx_text(report1)
    assert "技术就绪度评价报告" in text and "委托单位：" in text and "企业概况独有正文XYZ" in text
    assert "4 评价准则" in text and "5 技术就绪度评价" in text
    assert "轨道" not in text and "Demo" not in text

    services.reopen_assessment(assessment, admin_user)
    report2 = generate_report(project, Report.TYPE_TRL, admin_user)
    assert report2.version == 2


def test_mrl_and_combined_reports(enterprise, admin_user, mrl_rules):
    project = make_project(enterprise, targets={TRL: 1, MRL: 2})
    _team(project)
    seed_enterprise_report_files(project, enterprise)
    availability = report_availability(project)
    assert availability[Report.TYPE_COMBINED]["available"] and availability[Report.TYPE_COMBINED]["reasons"]

    _complete(project.get_assessment(MRL), enterprise, admin_user)
    mrl_report = generate_report(project, Report.TYPE_MRL, admin_user)
    assert mrl_report.mrl_level == 2 and mrl_report.report_no.endswith("-MRL")
    assert "制造成熟度评价报告" in _docx_text(mrl_report)

    with pytest.raises(ValidationError):  # TRL 尚未完成
        generate_report(project, Report.TYPE_COMBINED, admin_user)
    _complete(project.get_assessment(TRL), enterprise, admin_user)
    combined = generate_report(project, Report.TYPE_COMBINED, admin_user)
    assert combined.trl_level == 1 and combined.mrl_level == 2
    text = _docx_text(combined)
    assert "技术就绪度与制造成熟度综合评价报告" in text
    assert "5 技术就绪度评价" in text and "6 制造成熟度评价" in text and "7 总结" in text


def test_report_type_unavailable_without_assessment(enterprise, admin_user):
    project = make_project(enterprise, targets={TRL: 1})
    assert report_availability(project)[Report.TYPE_MRL]["available"] is False


def test_enterprise_can_download_own_report(client, enterprise, other_enterprise, admin_user):
    project = make_project(enterprise, targets={TRL: 1})
    _complete(project.get_assessment(TRL), enterprise, admin_user)
    _team(project)
    seed_enterprise_report_files(project, enterprise)
    report = generate_report(project, Report.TYPE_TRL, admin_user)
    client.force_login(enterprise)
    assert client.get(f"/reports/{report.id}/download/").status_code == 200
    assert project.name in client.get("/reports/").content.decode()
    client.force_login(other_enterprise)
    assert client.get(f"/reports/{report.id}/download/").status_code == 404
    assert project.name not in client.get("/reports/").content.decode()


def test_report_preview_tabs_render(client, enterprise, admin_user, mrl_rules):
    project = make_project(enterprise, targets={TRL: 1, MRL: 1})
    client.force_login(admin_user)
    for report_type in ("trl", "mrl", "combined"):
        response = client.get(f"/reports/projects/{project.id}/?type={report_type}")
        assert response.status_code == 200


def test_issued_versions_are_isolated_from_drafts(client, enterprise, admin_user, other_enterprise, mrl_rules):
    project = make_project(enterprise, targets={TRL: 1, MRL: 1})
    _team(project)
    _complete(project.get_assessment(TRL), enterprise, admin_user)
    _complete(project.get_assessment(MRL), enterprise, admin_user)
    seed_enterprise_report_files(project, enterprise, overview_extra="首次归档内容")
    first = generate_report(project, TRL, admin_user)
    seed_enterprise_report_files(project, enterprise, overview_extra="第二次归档内容")
    with patch.object(pdf, "convert", side_effect=pdf.PdfError("转换超时")):
        latest = generate_report(project, TRL, admin_user)
    mrl_report = generate_report(project, MRL, admin_user)
    seed_enterprise_report_files(project, enterprise, overview_extra="未审核的新材料")
    client.force_login(enterprise)
    url = f"/reports/projects/{project.id}/?type=trl"
    with patch("apps.reports.services.build_report", side_effect=AssertionError("首屏不应加载报告正文")):
        page = client.get(url).content.decode()
        assert page.index(f"/reports/{latest.id}/download/") < page.index(f"/reports/{first.id}/download/")
        assert "V2" in page and "历史版本" in page and "下载 PDF" not in page
        assert str(mrl_report.id) not in page
        listing = client.get("/reports/").content.decode()
        assert str(first.id) not in listing and str(latest.id) in listing and str(mrl_report.id) in listing
    assert "未审核的新材料" in client.get(f"{url}&draft=1").content.decode()
    preview = client.get(f"/reports/{first.id}/preview/").content.decode()
    assert "首次归档内容" in preview and "未审核的新材料" not in preview and "第二次归档内容" not in preview

    pdf_bytes = b"%PDF-1.7\n"
    with patch.object(pdf, "convert", return_value=(b"", pdf_bytes, pdf.LIBREOFFICE)):
        client.post(f"/reports/{latest.id}/make-pdf/")
        assert not Report.objects.get(pk=latest.pk).pdf_file
        client.force_login(admin_user)
        client.post(f"/reports/{latest.id}/make-pdf/")
        with pytest.raises(ValidationError, match="已有 PDF"):
            make_report_pdf(latest, admin_user)
    client.force_login(enterprise)
    page = client.get(url).content.decode()
    assert f"/reports/{latest.id}/download.pdf" in page and f"/reports/{first.id}/download.pdf" not in page
    assert f"/reports/{latest.id}/download.pdf" in client.get("/reports/").content.decode()
    response = client.get(f"/reports/{latest.id}/preview/")
    assert response["Content-Disposition"].startswith("inline")
    assert b"".join(response.streaming_content) == pdf_bytes
    client.force_login(other_enterprise)
    for path in (f"/reports/{first.id}/preview/", f"/reports/{latest.id}/preview/", f"/reports/{latest.id}/download.pdf"):
        assert client.get(path).status_code == 404


def test_processed_request_cannot_issue_a_second_version(enterprise, admin_user):
    project = make_project(enterprise, targets={TRL: 1})
    _team(project)
    _complete(project.get_assessment(TRL), enterprise, admin_user)
    seed_enterprise_report_files(project, enterprise)
    request = request_export(project, TRL, enterprise)
    stale = ReportRequest.objects.get(pk=request.pk)
    approve_request(request, admin_user)
    with pytest.raises(ValidationError, match="已处理"):
        approve_request(stale, admin_user)
    with pytest.raises(ValidationError, match="已处理"):
        reject_request(stale, admin_user, "重复审核")
    assert project.reports.count() == 1
    stale.refresh_from_db()
    assert stale.status == ReportRequest.STATUS_APPROVED
