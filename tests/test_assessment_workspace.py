from django.core.files.uploadedfile import SimpleUploadedFile

from apps.evaluations import services
from apps.evaluations.models import Assessment, CheckItem, LevelReview
from apps.evidence.services import upload_evidence_file
from apps.reviews.services import start_expert_review
from apps.rules.systems import TRL
from tests.test_core_flow import make_project


def test_selected_item_only_and_save_next(client, enterprise):
    project = make_project(enterprise)
    assessment = project.get_assessment(TRL)
    first, second = assessment.items.filter(level=1)[:2]
    upload_evidence_file(second, enterprise, SimpleUploadedFile("second.pdf", b"%PDF-1.4"))
    client.force_login(enterprise)
    detail = f"/projects/{project.pk}/trl/?level=1"
    initial = client.get(detail).content.decode()
    assert "second.pdf" not in initial
    assert initial.count("data-eval-form") == 1

    endpoint = f"/items/{first.pk}/evaluate/"
    payload = {"action": "next", "result": "not_applicable", "statement": " ", "support_info": "自评附件"}
    invalid = client.post(endpoint, payload)
    assert invalid.context["item"] == first
    assert "必须填写不适用理由" in invalid.content.decode()
    assert "自评附件" in invalid.content.decode()
    first.refresh_from_db()
    assert first.result == CheckItem.RESULT_UNEVALUATED

    payload["statement"] = "软件产品无需该硬件"
    response = client.post(endpoint, payload, follow=True)
    assert response.context["item"] == second
    assert "second.pdf" in response.content.decode()
    assert response.context["current_state"]["completed"] == 1
    assert response.context["scope"]["completed"] == 1
    payload["action"] = "save"
    stayed = client.post(endpoint, payload, follow=True)
    assert stayed.context["item"] == first
    assert "软件产品无需该硬件" in stayed.content.decode()


def test_frozen_level_cannot_advance_or_edit(client, enterprise, admin_user):
    project = make_project(enterprise)
    assessment = project.get_assessment(TRL)
    first = assessment.items.filter(level=1).first()
    assessment.items.filter(level=1).update(result=CheckItem.RESULT_SATISFIED, statement="已完成")
    services.submit_levels(assessment, enterprise, 1)
    client.force_login(enterprise)
    response = client.post(
        f"/items/{first.pk}/evaluate/", {"action": "next", "result": "satisfied", "statement": "尝试修改"}
    )
    assert response.context["item"] == first
    assert "data-eval-form" not in response.content.decode()
    assert "data-evidence-form" not in response.content.decode()
    first.refresh_from_db()
    assert first.statement == "已完成"

    start_expert_review(assessment, admin_user)
    client.force_login(admin_user)
    response = client.post(f"/items/{first.pk}/admin-edit/", {"statement": "评审期间修改"}, follow=True)
    assert f"/items/{first.pk}/admin-edit/" not in response.content.decode()
    first.refresh_from_db()
    assert first.statement == "已完成"


def test_priority_and_counts_before_pagination(client, enterprise, other_enterprise, admin_user, django_assert_max_num_queries):
    returned = make_project(enterprise).get_assessment(TRL)
    LevelReview.objects.create(assessment=returned, level=1, status=LevelReview.STATUS_RETURNED)
    adjusting = make_project(enterprise).get_assessment(TRL)
    services.request_target_change(adjusting, enterprise, 3, "申请提高等级")
    for _ in range(20):
        make_project(enterprise)
    reported = make_project(enterprise).get_assessment(TRL)
    reported.status = Assessment.STATUS_REPORTED
    reported.save()
    make_project(other_enterprise)
    client.force_login(enterprise)
    with django_assert_max_num_queries(18):
        first = client.get("/trl/")
    assert first.context["rows"][0]["assessment"] == returned
    assert len(first.context["rows"]) == 20
    assert first.context["counters"]["total"] == 23
    assert first.context["counters"]["reported"] == 1
    assert client.get("/trl/?page=2").context["rows"][-1]["assessment"] == reported
    assert client.get("/trl/?status=reported").context["rows"][0]["assessment"] == reported

    client.force_login(admin_user)
    first = client.get("/trl/")
    assert first.context["rows"][0]["assessment"] == adjusting
    assert first.context["counters"]["submitted"] == 1
    assert first.context["counters"]["total"] == 24
