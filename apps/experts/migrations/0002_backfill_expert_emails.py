from django.conf import settings
from django.db import migrations
from django.db.models import OuterRef, Subquery


def backfill_expert_emails(apps, schema_editor):
    User = apps.get_model(settings.AUTH_USER_MODEL)
    ExpertProfile = apps.get_model("experts", "ExpertProfile")
    db = schema_editor.connection.alias
    profiles = ExpertProfile.objects.using(db).exclude(email="").order_by()
    User.objects.using(db).filter(email="", pk__in=profiles.values("user_id")).update(
        email=Subquery(profiles.filter(user_id=OuterRef("pk")).values("email"))
    )


class Migration(migrations.Migration):
    dependencies = [("experts", "0001_initial")]

    operations = [migrations.RunPython(backfill_expert_emails, migrations.RunPython.noop)]
