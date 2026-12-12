from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import override_settings

from apps.accounts.forms import credit_code_check_char
from apps.accounts.models import EnterpriseProfile


@pytest.fixture(autouse=True)
def _sandbox_media(settings):
    # 页面访问时的期限检查默认关闭，由 test_deadlines 单独验证
    settings.DEADLINE_CHECK_ENABLED = False
    # 生成报告时默认不调用 Word 转 PDF（慢），由 test_report_template 单独验证
    settings.REPORT_PDF_CONVERTER = "none"
    with TemporaryDirectory(prefix="trl-test-", ignore_cleanup_errors=True) as directory:
        settings.MEDIA_ROOT = Path(directory) / "media"
        yield Path(directory)


@pytest.fixture
def rules(db):
    call_command("import_rules", verbosity=0)


@pytest.fixture
def specialty_other(db):
    from apps.rules.models import Specialty

    return Specialty.objects.get_or_create(code="other", defaults={"name": "其他", "order": 0})[0]


@pytest.fixture
def mrl_rules(rules, _sandbox_media):
    """仅用于测试的制造成熟度细则（正式细则由评价机构提供后导入）。"""
    seed = _sandbox_media / "data" / "seed" / "mrl_rules_seed.csv"
    seed.parent.mkdir(parents=True)
    lines = ["row_type,level,track,seq,name,evidence,desc"]
    lines.extend(
        f"item,{level},,{seq},测试条件 {level}-{seq},测试材料,"
        for level in range(1, 11) for seq in (1, 2)
    )
    seed.write_text("\n".join(lines), encoding="utf-8-sig")
    with override_settings(BASE_DIR=_sandbox_media):
        call_command("import_rules", verbosity=0)


def make_enterprise(username, company, index, status=EnterpriseProfile.STATUS_ACTIVE):
    user = User.objects.create_user(username, password="Passw0rd!", is_active=status == EnterpriseProfile.STATUS_ACTIVE)
    code17 = f"91110000MA{index:07d}"
    EnterpriseProfile.objects.create(
        user=user,
        company_name=company,
        credit_code=code17 + credit_code_check_char(code17),
        contact_name="联系人",
        phone="13800000000",
        status=status,
    )
    return user


@pytest.fixture
def admin_user(rules):
    return User.objects.create_user("boss", password="Passw0rd!", is_staff=True)


@pytest.fixture
def enterprise(rules):
    return make_enterprise("alpha", "甲企业有限公司", 1)


@pytest.fixture
def other_enterprise(rules):
    return make_enterprise("beta", "乙企业有限公司", 2)
